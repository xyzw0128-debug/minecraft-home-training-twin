"""PC 트윈 엔트리포인트: Mobius/MQTT 이벤트 → GameEngine → RCON 연출 (§5, §12.2, §13.3).

    python -m twin.mobius_twin --config config/settings.json [--rebuild] [--no-build]
        [--dry-rcon] [--reset-only] [--skip-player-wait]
        [--motion-mode key_hybrid|tp_interp]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable

from . import load_settings, now_iso
from . import snbt_hud as hud
from .course_builder import EXERCISE_KO, CourseBuilder
from .game_engine import CLEARED, Effect, GameEngine
from .motion_controller import MOTION_MODES, MotionController, Waypoint
from .rcon_client import RconAuthError, RconClient, RconError

log = logging.getLogger("twin.app")

REWARD_KO = {"coal": "석탄", "iron": "철", "diamond": "다이아"}
EVENT_TYPES = ("rep", "plank_tick", "invalid")
REQUIRED_KEYS = ("exercise", "event_type", "valid", "count")
# 외부에서 온 문구가 RCON 1400바이트 제한을 넘지 않게 자른다 (한글 1자 = \uXXXX 6바이트).
MAX_FEEDBACK_CHARS = 100
# 플레이어가 이 설계 x 좌표보다 앞에 있으면 아직 광장이므로 게이트부터 걸어서 들어간다.
CLIFF_ENTRY_X = 118.0

EXIT_OK, EXIT_BUILD_ERRORS, EXIT_RCON = 0, 1, 2


# ==========================================================================
# con 파싱 (§5.8)
# ==========================================================================
def _to_float(value, default: float = 0.0) -> float:
    if value is None:
        return default
    number = float(value)
    return number if math.isfinite(number) else default


def _to_bool(value) -> bool:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no", ""):
            return False
        raise ValueError(f"invalid bool: {value!r}")
    return bool(value)


def _decode_con(con, max_depth: int = 2) -> dict:
    """dict, JSON 문자열, 이중 직렬화 문자열, bytes 를 모두 dict 로 변환."""
    for _ in range(max_depth + 1):
        if isinstance(con, dict):
            return con
        if isinstance(con, (bytes, bytearray)):
            con = con.decode("utf-8", errors="replace")
        if not isinstance(con, str) or not con.strip():
            break
        try:
            con = json.loads(con)
        except json.JSONDecodeError as exc:
            raise ValueError(f"con is not valid JSON: {exc}") from exc
    if isinstance(con, dict):
        return con
    raise ValueError(f"unsupported con: {type(con).__name__}")


def parse_con(con) -> dict:
    """/exercise CIN 의 con → 타입이 정리된 이벤트 dict. 문제가 있으면 ValueError."""
    data = dict(_decode_con(con))
    missing = [k for k in REQUIRED_KEYS if data.get(k) is None]
    if missing:
        raise ValueError(f"missing keys: {', '.join(missing)}")
    if data["exercise"] not in EXERCISE_KO:
        raise ValueError(f"unknown exercise: {data['exercise']!r}")
    if data["event_type"] not in EVENT_TYPES:
        raise ValueError(f"unknown event_type: {data['event_type']!r}")
    try:
        data["count"] = int(_to_float(data["count"]))
        data["valid"] = _to_bool(data["valid"])
        data["hold_sec"] = _to_float(data.get("hold_sec"))
        data["rep_duration_sec"] = _to_float(data.get("rep_duration_sec"))
        data["score"] = max(0, min(100, int(_to_float(data.get("score")))))
        angles = data.get("angles")
        data["angles"] = ({str(k): _to_float(v) for k, v in angles.items()}
                          if isinstance(angles, dict) else {})
    except TypeError as exc:
        raise ValueError(f"invalid field type: {exc}") from exc
    data["feedback_code"] = str(data.get("feedback_code") or "")
    data["feedback_ko"] = str(data.get("feedback_ko") or "")
    data["timestamp"] = str(data.get("timestamp") or "")
    return data


def parse_notification(msg: dict) -> tuple[str, str | None, object]:
    """oneM2M MQTT 알림 → ("verify"|"cin"|"other", ri, con) (§5.7)."""
    msg = msg.get("m2m:rqp", msg)
    sgn = msg["pc"]["m2m:sgn"]
    if sgn.get("vrq"):
        return "verify", None, None
    cin = ((sgn.get("nev") or {}).get("rep") or {}).get("m2m:cin")
    if not cin or "con" not in cin:
        return "other", None, None
    return "cin", cin.get("ri"), cin["con"]


# ==========================================================================
# Mobius HTTP (§5.6)
# ==========================================================================
class MobiusHttp:
    def __init__(self, settings: dict, session=None):
        self.cfg = settings["mobius"]
        self.sub = settings["subscription"]
        self.base_url = f"http://{self.cfg['pc_host']}:{self.cfg['http_port']}"
        self._session = session
        self._lock = threading.Lock()      # 워커와 메인 루프가 같은 세션을 쓴다

    def _request(self, method: str, path: str, ctype: str | None = None, body: dict | None = None):
        import requests                    # 순수 함수만 쓰는 테스트에서는 필요 없다

        headers = {"Accept": "application/json",
                   "X-M2M-RI": f"{self.cfg['ri_prefix']}-{uuid.uuid4().hex[:12]}",
                   "X-M2M-Origin": self.cfg["origin"]}
        if ctype:
            headers["Content-Type"] = self.cfg["content_types"][ctype]
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        with self._lock:
            if self._session is None:
                self._session = requests.Session()
            try:
                return self._session.request(method, self.base_url + path, headers=headers,
                                             data=data, timeout=self.cfg["request_timeout_sec"])
            except requests.RequestException as exc:
                log.warning("[HTTP] %s %s 실패: %s", method, path, exc)
                return None

    @staticmethod
    def _created(resp) -> bool:
        """201 또는 '이미 존재'(409 / rsc 4105)를 성공으로 본다."""
        return resp is not None and (resp.status_code in (200, 201, 409)
                                     or resp.headers.get("X-M2M-RSC") == "4105")

    def ensure_container(self, rn: str) -> bool:
        resp = self._request("POST", self.cfg["paths"]["ae"], "container", {"m2m:cnt": {"rn": rn}})
        if self._created(resp):
            return True
        if resp is not None:
            hint = (" (AE 가 없습니다. Pi 의 &Cube thyme.js 를 먼저 한 번 실행해 등록하세요)"
                    if resp.status_code == 404 else "")
            log.warning("[CNT] %s 생성 실패: HTTP %s%s", rn, resp.status_code, hint)
        return False

    def recreate_subscription(self) -> bool:
        if self.sub["recreate_on_start"]:
            if self._request("DELETE", self.sub["path"]) is None:
                return False
        resp = self._request("POST", self.sub["parent_path"], "sub", {"m2m:sub": {
            "rn": self.sub["rn"], "enc": {"net": self.sub["enc_net"]},
            "nu": self.sub["nu"], "exc": self.sub["exc"]}})
        if self._created(resp):
            log.info("[SUB] created: %s -> %s", self.sub["path"], self.sub["nu"])
            return True
        if resp is not None:
            log.warning("[SUB] 생성 실패: HTTP %s %s", resp.status_code, resp.text[:200])
        return False

    def post_status(self, status: dict) -> bool:
        resp = self._request("POST", self.cfg["paths"]["status"], "cin",
                             {"m2m:cin": {"con": status}})
        if resp is not None and resp.status_code in (200, 201):
            log.info("[STATUS] %s/%s %g/%g", status["stage"], status["expected_exercise"],
                     status["stage_progress"], status["stage_goal"])
            return True
        if resp is not None:
            log.warning("[STATUS] 기록 실패: HTTP %s", resp.status_code)
        return False

    def fetch_latest(self, path: str) -> tuple[bool, dict | None]:
        """(조회 성공 여부, 최신 m2m:cin). 404 는 '아직 없음' 이므로 성공이다."""
        resp = self._request("GET", path)
        if resp is None:
            return False, None
        if resp.status_code == 404:
            return True, None
        if resp.status_code != 200:
            return False, None
        try:
            return True, resp.json().get("m2m:cin")
        except (ValueError, AttributeError):
            log.warning("[HTTP] GET %s 응답이 JSON 객체가 아닙니다", path)
            return False, None

    def get_latest(self, path: str) -> dict | None:
        """최신 m2m:cin (ri, con 포함). 없거나 실패하면 None."""
        return self.fetch_latest(path)[1]


# ==========================================================================
# 커맨드 블록 제어판
# ==========================================================================
class CommandPanelPoller:
    """제어판 버튼이 storage 에 쓴 값을 읽어 on_action(값) 을 부르는 데몬 스레드."""

    _RETRY_SEC = 2.0
    _VALUE_RE = re.compile(r'has the following contents:\s*"([^"\\]*)"\s*$')

    def __init__(self, rcon, settings: dict, on_action: Callable[[str], None]):
        cfg = settings["course"]["control_panel"]
        self.rcon = rcon
        self.interval = float(cfg["poll_interval_sec"])
        self.on_action = on_action
        self._path = f"{cfg['storage']} {cfg['key']}"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if getattr(self.rcon, "dry_run", False):
            return
        self._thread = threading.Thread(target=self._run, name="panel-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3.0)

    def poll_once(self) -> str | None:
        """눌린 버튼이 있으면 값을 지우고 콜백을 부른 뒤 그 값을 돌려준다."""
        if getattr(self.rcon, "dry_run", False):
            return None
        resp = re.sub("§.", "", self.rcon.command(f"data get storage {self._path}"))
        m = self._VALUE_RE.search(resp)
        if not m:
            return None
        self._clear()                      # 콜백보다 먼저 지워야 같은 클릭을 두 번 처리하지 않는다
        self.on_action(m.group(1))
        return m.group(1)

    def _clear(self) -> None:
        self.rcon.command(f"data remove storage {self._path}")

    def _run(self) -> None:
        stale = True                       # 트윈이 꺼져 있을 때 눌린 버튼은 실행하지 않는다
        wait = 0.0
        while not self._stop.wait(wait):
            wait = self.interval
            try:
                if stale:
                    self._clear()
                    stale = False
                self.poll_once()
            except RconError as exc:
                log.warning("[PANEL] 조회 실패: %s", exc)
                wait = self._RETRY_SEC
            except Exception:
                log.exception("[PANEL] 버튼 처리 실패")


class DemoRunner(threading.Thread):
    """시연 이벤트를 하나씩 워커에 넘기고 처리가 끝나면 다음 것을 보내는 데몬 스레드.

    엔진과 이동은 워커만 만지므로 실제 운동 이벤트·초기화와 겹치지 않는다.
    """

    def __init__(self, name: str, payloads: list[dict],
                 submit: Callable[["DemoRunner", dict, threading.Event], None], interval: float):
        super().__init__(name=f"demo-{name}", daemon=True)
        self.payloads = payloads
        self.submit = submit
        self.interval = interval
        self.cancelled = threading.Event()

    def run(self) -> None:
        for payload in self.payloads:
            if self.cancelled.wait(self.interval):
                return
            done = threading.Event()
            self.submit(self, {**payload, "timestamp": now_iso()}, done)
            while not done.wait(0.05):
                if self.cancelled.is_set():
                    return

    def cancel(self) -> None:
        self.cancelled.set()
        if self.is_alive() and self is not threading.current_thread():
            self.join(timeout=3.0)


def demo_payloads(name: str, settings: dict, goals: dict) -> list[dict]:
    """제어판 시연 이벤트 (§5.4 스키마). goals 는 현재 난이도의 스테이지별 목표다."""
    exercise_cfg, stages = settings["exercise"], settings["game"]["stages"]

    def make(exercise: str, count: int, code: str = "OK", hold: float = 0.0) -> dict:
        valid = code == "OK"
        template = exercise_cfg["feedback"][code]
        if isinstance(template, dict):
            template = template[exercise]
        tick = "plank_tick" if exercise == "plank" else "rep"
        return parse_con({
            "exercise": exercise, "event_type": tick if valid else "invalid", "count": count,
            "hold_sec": hold, "valid": valid, "score": 94 if valid else 30,
            "rep_duration_sec": 2.0, "feedback_code": code,
            "feedback_ko": template.format(
                hold_sec=hold, squat_down_deg=exercise_cfg["squat"]["down_deg"]),
            "angles": {"knee": 88.0 if valid else 120.0, "elbow": 90.0, "body_line": 171.0}})

    payloads = []
    for stage, cfg in stages.items():
        step = float(cfg.get("tick_sec", 1.0))
        payloads += [make(cfg["exercise"], i, hold=step * i if cfg["unit"] == "sec" else 0.0)
                     for i in range(1, math.ceil(goals[stage] / step - 1e-9) + 1)]
    return payloads


# ==========================================================================
# Effect 실행기
# ==========================================================================
class EffectExecutor:
    def __init__(self, settings: dict, rcon: RconClient, builder: CourseBuilder,
                 motion: MotionController, publish_status: Callable[[dict], object],
                 backlog: Callable[[], int] = lambda: 0):
        self.settings = settings
        self.rcon = rcon
        self.builder = builder
        self.motion = motion
        self.publish_status = publish_status
        self.backlog = backlog
        self.player = settings["player"]["name"]
        self.stages = settings["game"]["stages"]
        self.hud_cfg = settings["hud"]
        self.bars = self.hud_cfg["bossbar"]
        self.sounds = settings["sounds"]
        self.particles = settings["particles"]
        t = self.hud_cfg["title_times"]
        self.title_times = (t["fade_in"], t["stay"], t["fade_out"])

    def execute(self, effects: Iterable[Effect]) -> None:
        for effect in effects:
            getattr(self, f"_do_{effect.kind}")(effect.data)

    # ---- 공통 도우미 ----------------------------------------------------------
    def _send(self, cmds: Iterable[str]) -> None:
        """HUD·보상 명령. 오프라인 등으로 실패해도 진행은 계속하고 로그만 남긴다."""
        for cmd in cmds:
            resp = self.rcon.command(cmd)
            if self.rcon.find_error(resp):
                log.warning("명령 실패: %s <- %s", resp.strip(), cmd[:120])

    def _sound(self, key: str, volume: float = 1.0, pitch: float = 1.0) -> str:
        return hud.playsound_cmd(self.player, self.sounds[key], "master", volume, pitch)

    def _chat(self, text: str, color: str) -> str:
        return hud.tellraw_cmd(self.player, hud.component(text, color))

    def _interval(self) -> float | None:
        cfg = self.settings["motion"]
        if self.backlog() >= cfg["backlog_speedup_threshold"]:
            return cfg["backlog_step_interval_sec"]
        return None

    def _is_sec(self, stage: str) -> bool:
        return self.stages[stage]["unit"] == "sec"

    def _progress_text(self, stage: str, progress: float, goal: float) -> str:
        unit = "초" if self._is_sec(stage) else ""
        return f"{EXERCISE_KO[self.stages[stage]['exercise']]} {progress:g}/{goal:g}{unit}"

    def _bar_values(self, stage: str, progress: float, goal: float) -> tuple[float, float]:
        """보스바 (value, max). 플랭크는 tick 수로 환산한다."""
        unit = self.stages[stage]["tick_sec"] if self._is_sec(stage) else 1.0
        return progress / unit, goal / unit

    def _bar_name(self, stage: str, progress: float, goal: float) -> str:
        return hud.component(
            f"{self.stages[stage]['label_ko']} · {self._progress_text(stage, progress, goal)}",
            "gold", True)

    def create_progress_bar(self, stage: str, progress: float, goal: float,
                            rewards: dict | None = None) -> None:
        if stage == CLEARED:
            name = hud.component(f"코스 클리어! {self._rewards_text(rewards or {})}", "gold", True)
            value, max_v = 1, 1
        else:
            name = self._bar_name(stage, progress, goal)
            value, max_v = self._bar_values(stage, progress, goal)
        self._send(hud.bossbar_create_cmds(
            self.bars["progress_id"], name, self.bars["stage_colors"][stage],
            self.bars["stage_styles"][stage], max_v, value, self.player))

    def _update_progress_bar(self, d: dict, goal: float) -> None:
        value, max_v = self._bar_values(d["stage"], d["progress"], goal)
        self._send(hud.bossbar_update_cmds(
            self.bars["progress_id"], self._bar_name(d["stage"], d["progress"], goal),
            value=value, max_v=max_v))

    @staticmethod
    def _rewards_text(rewards: dict) -> str:
        return " · ".join(f"{REWARD_KO[k]} {rewards.get(k, 0)}" for k in ("coal", "iron", "diamond"))

    def reapply_player_hud(self) -> None:
        """재접속한 플레이어를 보스바 대상에 다시 넣는다."""
        self._send([f"bossbar set {self.bars['progress_id']} players {self.player}"])

    def show_difficulty(self, difficulty_cfg: dict) -> None:
        self._send([self.builder.difficulty_display_cmd(difficulty_cfg)])

    def announce(self, title: str, subtitle: str, color: str, sound: str) -> None:
        self._send(hud.title_cmds(self.player, hud.component(title, color, True),
                                  hud.component(subtitle, "white"), self.title_times)
                   + [self._sound(sound)])

    def clear_inventory(self) -> None:
        self._send([f"clear {self.player}"])

    def cleanup(self) -> None:
        self.rcon.command(hud.bossbar_remove_cmd(self.bars["progress_id"]))

    # ---- 세그먼트 --------------------------------------------------------------
    def _build(self, stage: str, index: int) -> None:
        b = self.builder
        if stage == "cliff":
            self._send(b.cliff_segment_cmds(index - 1) + b.cliff_segment_fx_cmds(index - 1))
        elif stage == "valley":
            self._send(b.bridge_segment_cmds(index) + b.bridge_segment_fx_cmds(index))
        else:
            self._send(b.wall_rep_cmds(index))

    def player_pos(self) -> tuple[float, float, float]:
        """실제 좌표. 오프라인이거나 조회할 수 없으면 checkpoint."""
        pos = self.motion.get_player_pos() if self.motion.online else None
        return pos or self.motion.position

    def _plaza_exit_path(self) -> list[Waypoint]:
        """플레이어가 아직 시작 광장에 있으면 아치 게이트를 지나 절벽 앞까지 가는 경로."""
        pos = self.player_pos()
        if pos[0] >= CLIFF_ENTRY_X + self.builder.shift[0]:
            return []
        if self.builder.in_plaza(pos):
            self.motion.position = pos     # tp 보간도 실제로 서 있던 자리에서 출발한다
        else:                              # 코스 밖에서 벽을 뚫고 오래 걸어오지 않게 한다
            self.motion.teleport(self.builder.waypoint_path("spawn")[0])
        x, _, z = self.motion.position
        gate, *_ = intro = self.builder.waypoint_path("intro")
        path = [wp for wp in intro if wp.x + 0.5 > x]        # 이미 게이트를 지났으면 돌아가지 않는다
        if x < gate.x and abs(z - (gate.z + 0.5)) > 1.0:
            # 제어판 앞에서 비스듬히 가면 게이트 기둥에 걸리므로 중앙 통로에 먼저 선다.
            path.insert(0, Waypoint(gate.x - 2, gate.y, gate.z))
        return path

    def _move(self, stage: str, index: int, interval: float | None) -> None:
        b = self.builder
        if stage == "cliff":
            entry = self._plaza_exit_path() if index == 1 else []
            self.motion.move_path(entry + b.cliff_segment_path(index - 1), interval)
        elif stage == "valley":
            self.motion.move_path([b.bridge_segment_target(index)], interval, sound="wood")
        else:
            self.motion.move_path([b.wall_rep_target(index)], interval)

    def _do_build_segment(self, d: dict) -> None:
        self._build(d["stage"], d["index"])

    def _do_move_segment(self, d: dict) -> None:
        self._move(d["stage"], d["index"], self._interval())

    # ---- 보상 -----------------------------------------------------------------
    def _do_give(self, d: dict) -> None:
        self._send([
            f"give {self.player} {d['item']} {d['amount']}",
            self._sound("reward", 0.8, 1.0),
            hud.particle_cmd(self.player, self.particles["reward"], "~ ~1 ~",
                             (0.4, 0.6, 0.4), 0.2, 20)])

    def _do_vault_add(self, d: dict) -> None:
        self._send(self.builder.vault_add_cmds(d["kind"], d["index"], d["total"])
                   + [self.builder.treasure_counter_cmd(d["rewards"])])

    # ---- HUD ------------------------------------------------------------------
    def _do_hud_valid(self, d: dict) -> None:
        self._update_progress_bar(d, d["goal"])
        cmds = []
        if self.hud_cfg["actionbar_on_rep"]:
            gained = "".join(f" · {REWARD_KO[k]} +{n}" for k, n in d["gained"].items())
            text = (f"✔ {self._progress_text(d['stage'], d['progress'], d['goal'])}"
                    f" · 점수 {d['score']}{gained}")
            cmds.append(hud.actionbar_cmd(self.player, hud.component(text, "green")))
        self._send(cmds + [self._sound("valid", 0.8, 1.2)])

    def _do_hud_invalid(self, d: dict) -> None:
        message = d["feedback_ko"][:MAX_FEEDBACK_CHARS] or "자세를 다시 확인해주세요"
        angle_key = {"SQUAT_DEPTH": "knee", "INCOMPLETE_REP": "elbow", "BODY_LINE": "body_line",
                     "PLANK_SAG": "body_line"}.get(d["feedback_code"])
        cmds = []
        if self.hud_cfg["chat_on_invalid"]:
            parts = [hud.component("[자세 교정] ", "red", True), hud.component(message, "yellow")]
            if angle_key in d["angles"]:
                parts.append(hud.component(f" (최저 {d['angles'][angle_key]:.0f}°)", "gray"))
            cmds.append(hud.tellraw_cmd(self.player, parts))
        cmds.append(hud.actionbar_cmd(self.player, hud.component(f"✖ 불인정 · {message}", "red")))
        self._send(cmds + [self._sound("invalid", 1.0, 0.6)])

    def _do_hud_hint(self, d: dict) -> None:
        text = f"현재 스테이지는 {EXERCISE_KO[d['expected_exercise']]}입니다"
        self._send([hud.actionbar_cmd(self.player, hud.component(text, "yellow"))])

    # ---- 전환 (§7.4) ------------------------------------------------------------
    def _stage_word(self, stage: str) -> str:
        return self.stages[stage]["label_ko"].split()[0]

    def _do_stage_clear(self, d: dict) -> None:
        nxt = d["next_stage"]
        if nxt == CLEARED:
            subtitle = "다음: 보물 창고"
        else:
            cfg = self.stages[nxt]
            amount = f"{d['next_goal']:g}{'초' if self._is_sec(nxt) else '회'}"
            subtitle = f"다음: {cfg['label_ko']} · {EXERCISE_KO[cfg['exercise']]} {amount}"
        self._send(hud.title_cmds(
            self.player, hud.component(f"{self._stage_word(d['stage'])} 클리어!", "gold", True),
            hud.component(subtitle, "aqua"), self.title_times) + [self._sound("stage_clear")])

    def _do_transition(self, d: dict) -> None:
        src, dst = d["from"], d["to"]
        if src is None:
            # 시작 광장에서 제어판을 쓸 수 있게 머문다. 첫 세그먼트가 열릴 때 걸어서 들어간다.
            self.motion.teleport(self.builder.waypoint_path("spawn")[0])
            self.create_progress_bar(dst, d["progress"], d["goal"])
            return
        path = f"{src}_to_{'vault' if dst == CLEARED else dst}"
        # 창고 도착 후의 보스바는 보상 합계가 필요하므로 course_clear 에서 만든다.
        if dst != CLEARED:
            self.create_progress_bar(dst, d["progress"], d["goal"])
        self.motion.move_path(self.builder.waypoint_path(path), self._interval())

    def _do_course_clear(self, d: dict) -> None:
        self.create_progress_bar(CLEARED, 1, 1, d["rewards"])
        self._send(
            self.builder.fireworks_cmds()
            + [self._sound("firework"), self._sound("course_clear")]
            + hud.title_cmds(self.player, hud.component("코스 클리어!", "gold", True),
                             hud.component(self._rewards_text(d["rewards"]), "aqua"),
                             self.title_times))

    def _do_status(self, d: dict) -> None:
        self.publish_status(d)


# ==========================================================================
# MQTT (paho-mqtt 1.x / 2.x 공용)
# ==========================================================================
def create_mqtt_client(client_id: str):
    import paho.mqtt.client as mqtt

    if hasattr(mqtt, "CallbackAPIVersion"):        # paho-mqtt 2.x
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                           clean_session=True)
    return mqtt.Client(client_id=client_id, clean_session=True)


def _mqtt_ok(reason) -> bool:
    """1.x 는 int rc, 2.x 는 ReasonCode 를 준다."""
    failed = getattr(reason, "is_failure", None)
    return not failed if failed is not None else reason == 0


class MqttListener:
    def __init__(self, settings: dict, on_event: Callable[[object, str | None], None], client=None):
        self.cfg = settings["mqtt"]
        self.origin = settings["mobius"]["origin"]
        self.on_event = on_event
        self.down_since: float | None = time.monotonic()    # None = 연결됨
        self.client = client or create_mqtt_client(self.cfg["client_id"])
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(self.cfg["reconnect_min_sec"],
                                        self.cfg["reconnect_max_sec"])

    def start(self) -> None:
        # connect_async + loop_start 조합은 브로커가 늦게 떠도 계속 재시도한다.
        self.client.connect_async(self.cfg["host"], self.cfg["port"], self.cfg["keepalive"])
        self.client.loop_start()

    def stop(self) -> None:
        self.client.disconnect()
        self.client.loop_stop()

    # 1.x: (client, userdata, flags, rc) / 2.x: (client, userdata, flags, reason_code, properties)
    def _on_connect(self, client, userdata, flags, reason, properties=None) -> None:
        if not _mqtt_ok(reason):
            log.warning("[MQTT] 연결 거부: %s", reason)
            return
        client.subscribe(self.cfg["req_topic"], qos=self.cfg["qos"])
        self.down_since = None
        log.info("[MQTT] connected, subscribed %s", self.cfg["req_topic"])

    # 1.x: (client, userdata, rc) / 2.x: (client, userdata, flags, reason_code, properties)
    def _on_disconnect(self, client, userdata, *args) -> None:
        if self.down_since is None:
            self.down_since = time.monotonic()
        log.warning("[MQTT] disconnected: %s", args[1] if len(args) > 1 else args[0])

    def _on_message(self, client, userdata, message) -> None:
        """네트워크 스레드에서 호출된다. 예외는 삼키지 않고 원문과 함께 기록한다."""
        try:
            msg = json.loads(message.payload)
            kind, ri, con = parse_notification(msg)
            if self.cfg["send_notify_response"]:
                client.publish(self.cfg["resp_topic"], json.dumps({"m2m:rsp": {
                    "rsc": 2000, "rqi": msg.get("rqi"), "to": msg.get("fr"),
                    "fr": self.origin, "pc": ""}}), qos=self.cfg["qos"])
            if kind == "cin":
                self.on_event(con, ri)
        except Exception:
            log.exception("[MQTT] 알림 처리 실패: %r", message.payload[:500])


# ==========================================================================
# 애플리케이션
# ==========================================================================
class TwinApp:
    # 제어판 액션 → (Title, 색, 사운드). 난이도 변경의 Title 은 현재 난이도를 넣어 만든다.
    ACTIONS = {
        "demo_full": ("▶ 시연 시작", "green", "valid"),
        "reset": ("초기화 완료", "gold", "valid"),
        "cycle_difficulty": ("난이도: {label}", "aqua", "difficulty"),
        "retry": ("다시 도전!", "green", "stage_clear"),
    }
    _SETUP_RETRY_SEC = 5.0
    _RCON_RETRY_SEC = 5.0

    def __init__(self, settings: dict, rebuild: bool = False, no_build: bool = False,
                 dry_rcon: bool = False, reset_only: bool = False, skip_player_wait: bool = False):
        self.settings = settings
        self.rebuild = rebuild
        self.no_build = no_build
        self.dry = dry_rcon
        self.reset_only = reset_only
        self.skip_player_wait = skip_player_wait
        self.player = settings["player"]["name"]

        hud.configure(settings["rcon"]["escape_non_ascii"])
        self.rcon = RconClient.from_settings(settings, dry_run=dry_rcon)
        self.builder = CourseBuilder(self.rcon, settings)
        self.motion = MotionController(self.rcon, settings)
        self.engine = GameEngine(settings)
        self.http = MobiusHttp(settings)
        self.events: queue.Queue = queue.Queue()
        self.executor = EffectExecutor(settings, self.rcon, self.builder, self.motion,
                                       self.publish_status, self.events.qsize)
        self.stop_event = threading.Event()
        self.exit_code = EXIT_OK
        self.mqtt: MqttListener | None = None
        self.panel = CommandPanelPoller(self.rcon, settings, self.submit_action)
        self._demo: DemoRunner | None = None
        self._action_lock = threading.Lock()
        self._pending_actions = 0
        self._status_lock = threading.Lock()
        self._unsent_status: dict | None = None
        self._mobius_ready = False
        self._primed = False
        self._last_polled_ri: str | None = None

    # ---- 시작 절차 --------------------------------------------------------------
    def run(self) -> int:
        try:
            self.rcon.connect()
        except RconError as exc:
            log.error("%s", exc)
            return EXIT_RCON
        log.info("[RCON] %s", "dry-run" if self.dry else "connected")
        try:
            if not self.dry and not self.reset_only:
                self._raspberryjuice_healthcheck()
            # reset-only 는 즉시 끝나야 하므로 접속을 기다리지 않는다.
            online = self._player_online() if self.reset_only else self._wait_for_player()
            self._prepare_world()
            self.executor.show_difficulty(self.engine.difficulty_cfg)
            if self.reset_only:
                return self._finish_reset(online)
            self._serve(online)
            return self.exit_code
        except RconError as exc:
            log.error("RCON 오류로 종료합니다: %s", exc)
            return EXIT_RCON
        finally:
            self.rcon.close()

    def _prepare_world(self) -> None:
        self.builder.init_world()
        spawn = self.builder.waypoint_path("spawn")[0]
        if self.no_build and not self.reset_only:
            log.info("[BUILD] 생략 (--no-build)")
            return
        # 재건설 중 벽 속에 갇히지 않게 먼저 광장으로 옮긴다.
        self.motion.teleport(spawn)
        if self.rebuild or self.reset_only or not self.builder.is_built():
            self.builder.build_all(reset=True)
        else:
            log.info("[BUILD] 기존 코스 발견: 진행 영역만 초기화 (전체 재건설은 --rebuild)")
            self.builder.reset_progress()
        self.motion.teleport(spawn)

    def _finish_reset(self, online: bool) -> int:
        self.executor.create_progress_bar(self.engine.stage, self.engine.progress, self.engine.goal)
        if not online:
            log.warning("%s 가 접속해 있지 않아 스폰 이동·보스바 표시는 적용되지 않았습니다",
                        self.player)
        failed = len(self.builder.errors)
        if failed:
            log.error("[RESET] 완료했지만 건설 명령 %d개가 실패했습니다", failed)
            return EXIT_BUILD_ERRORS
        log.info("[RESET] done")
        return EXIT_OK

    def _raspberryjuice_healthcheck(self) -> None:
        """보조 연결 확인 (§12.2). 플러그인이 응답하지 않아도 시작을 막지 않는다."""
        cfg = self.settings["raspberryjuice"]
        if not cfg["enabled"]:
            return

        def check():
            try:
                from mcpi.minecraft import Minecraft
                mc = Minecraft.create(cfg["host"], cfg["port"])
                mc.postToChat("[twin] connected")
                log.info("[RJ] connected, players=%s", mc.getPlayerEntityIds())
            except Exception as exc:
                level = logging.INFO if cfg["fail_silently"] else logging.ERROR
                log.log(level, "[RJ] 헬스체크 실패 (무시): %s", exc)

        thread = threading.Thread(target=check, name="rj-health", daemon=True)
        thread.start()
        thread.join(timeout=3.0)

    def _player_online(self) -> bool:
        if self.dry:
            return True
        resp = re.sub("§.", "", self.rcon.command("list"))
        names = resp.split(":", 1)[-1]
        return re.search(rf"(?<!\w){re.escape(self.player)}(?!\w)", names) is not None

    def _wait_for_player(self) -> bool:
        if self._player_online():
            return True
        if self.skip_player_wait:
            log.info("플레이어 미접속 상태로 진행합니다 (--skip-player-wait)")
            return False
        mc = self.settings["minecraft"]
        log.info("%s 접속 대기 (최대 %d초)", self.player, mc["player_wait_timeout_sec"])
        deadline = time.monotonic() + mc["player_wait_timeout_sec"]
        while time.monotonic() < deadline:
            time.sleep(mc["player_poll_sec"])
            if self._player_online():
                return True
        log.warning("플레이어가 접속하지 않았지만 계속합니다. 접속하면 자동으로 합류시킵니다")
        return False

    # ---- 서비스 루프 -------------------------------------------------------------
    def _serve(self, online: bool) -> None:
        self._setup_mobius()
        self._prime()
        for effect in self.engine.start():
            if effect.kind == "status" and not self.settings["mobius"]["post_initial_status_on_start"]:
                continue
            self.events.put(("effect", effect))
        worker = threading.Thread(target=self._worker, name="worker", daemon=True)
        worker.start()
        self.mqtt = MqttListener(self.settings, self.submit)
        self.mqtt.start()
        self.panel.start()
        try:
            self._maintain(online)
        except KeyboardInterrupt:
            log.info("종료합니다")
        finally:
            self.stop_event.set()
            self.motion.cancel.set()
            self.panel.stop()
            self.mqtt.stop()
            self._stop_demo()
            worker.join(timeout=5.0)
            try:
                self.executor.cleanup()
            except RconError as exc:
                log.warning("보스바 정리 실패: %s", exc)

    def _maintain(self, online: bool) -> None:
        """연결 유지·재시도·폴링 대체·플레이어 재접속 감지."""
        mc, mob = self.settings["minecraft"], self.settings["mobius"]
        poll_every = mob["fallback_poll_interval_sec"]
        next_setup = next_player = next_poll = 0.0
        while not self.stop_event.wait(0.2):
            now = time.monotonic()
            if not self._mobius_ready and now >= next_setup:
                self._setup_mobius()
                next_setup = time.monotonic() + self._SETUP_RETRY_SEC
            if now >= next_poll:
                next_poll = now + poll_every
                self._retry_status()
                down = self.mqtt.down_since
                if not self._primed:
                    self._prime()
                elif down is not None and now - down >= poll_every:
                    self._poll_latest()
            if not self.dry and now >= next_player:
                next_player = now + mc["player_poll_sec"]
                try:
                    was, online = online, self._player_online()
                    if online and not was:
                        self.events.put(("rejoin", None))
                except RconAuthError as exc:
                    self._fatal(exc)
                except RconError as exc:
                    log.warning("플레이어 확인 실패: %s", exc)

    def _setup_mobius(self) -> None:
        """컨테이너와 구독 준비. Pi(&Cube)가 AE 를 아직 등록하지 않았으면 나중에 다시 시도한다."""
        names = self.settings["mobius"]["containers"].values()
        if self.settings["mobius"]["ensure_containers_on_start"]:
            for rn in names:
                if not self.http.ensure_container(rn):
                    return
        self._mobius_ready = self.http.recreate_subscription()

    def _prime(self) -> None:
        """시작 전에 이미 있던 최신 CIN 을 이번 세션의 운동으로 세지 않게 표시한다."""
        ok, cin = self.http.fetch_latest(self.settings["mobius"]["paths"]["exercise_la"])
        if not ok:
            return
        self._primed = True
        if cin and cin.get("ri"):
            self._last_polled_ri = cin["ri"]
            self.events.put(("seen", cin["ri"]))

    def _poll_latest(self) -> None:
        cin = self.http.get_latest(self.settings["mobius"]["paths"]["exercise_la"])
        if cin and "con" in cin and cin.get("ri") != self._last_polled_ri:
            self._last_polled_ri = cin.get("ri")
            self.submit(cin["con"], cin.get("ri"))

    def submit(self, con, ri: str | None) -> None:
        """수신 스레드 → 워커 큐. 형식이 틀린 이벤트는 원문을 남기고 버린다."""
        try:
            payload = parse_con(con)
        except ValueError as exc:
            log.warning("이벤트 폐기 (%s): %r", exc, con)
            return
        log.info("[EVENT] %s/%s valid=%s count=%d score=%d", payload["exercise"],
                 payload["event_type"], payload["valid"], payload["count"], payload["score"])
        self.events.put(("event", (payload, ri)))

    # ---- 상태 기록 ---------------------------------------------------------------
    def publish_status(self, status: dict) -> bool:
        """실패하면 보관했다가 메인 루프가 다시 보낸다.

        스테이지 전환 status 가 유실되면 Pi 가 이전 운동에 머물러 게임이 멈추기 때문이다.
        """
        with self._status_lock:
            ok = self.http.post_status(status)
            self._unsent_status = None if ok else status
            return ok

    def _retry_status(self) -> None:
        with self._status_lock:
            if self._unsent_status is not None and self.http.post_status(self._unsent_status):
                self._unsent_status = None

    # ---- 커맨드 블록 제어판 ----------------------------------------------------------
    def submit_action(self, action: str) -> None:
        """폴러 스레드 → 워커 큐. 진행 중인 이동은 바로 멈춰 초기화가 오래 밀리지 않게 한다."""
        if action not in self.ACTIONS:
            log.warning("[PANEL] 알 수 없는 액션: %r", action)
            return
        log.info("[PANEL] %s", action)
        with self._action_lock:
            self._pending_actions += 1
            self.motion.cancel.set()
        self.events.put(("action", action))

    @property
    def demo_active(self) -> bool:
        return self._demo is not None and self._demo.is_alive()

    def _stop_demo(self) -> None:
        if self._demo is not None:
            self._demo.cancel()
            self._demo = None
        self.motion.key_driver.release_all()

    def _start_demo(self, name: str) -> None:
        goals = {s: self.engine.current_stage_goal(s) for s in self.engine.stages}
        interval = 0.0 if self.dry else float(
            self.settings["course"]["control_panel"]["demo_interval_sec"])
        self._demo = DemoRunner(
            name, demo_payloads(name, self.settings, goals),
            lambda *item: self.events.put(("demo", item)), interval)
        self._demo.start()

    def _handle_action(self, action: str) -> None:
        """모든 액션은 시연을 멈추고 코스와 엔진을 처음 상태로 되돌리는 것부터 시작한다."""
        with self._action_lock:
            self._pending_actions -= 1
            if not self._pending_actions:
                self.motion.cancel.clear()
        self._stop_demo()
        self._run_effect(lambda: self._reset_course(action), "reset_course")
        # 엔진 상태는 RCON 재시도와 무관하게 한 번만 바꾼다 (난이도가 두 칸 넘어가지 않게).
        effects = (self.engine.cycle_difficulty()[1] if action == "cycle_difficulty"
                   else self.engine.start())
        difficulty = self.engine.difficulty_cfg
        self._run_effect(lambda: self.executor.show_difficulty(difficulty), "show_difficulty")
        for effect in effects:
            if effect.kind == "transition":      # 광장 복귀는 _reset_course 가 이미 했다
                d = effect.data
                self._run_effect(lambda: self.executor.create_progress_bar(
                    d["to"], d["progress"], d["goal"]), "create_progress_bar")
            else:
                self._run_effect(lambda e=effect: self.executor.execute([e]), effect.kind)
        title, color, sound = self.ACTIONS[action]
        self._run_effect(lambda: self.executor.announce(
            title.format(label=difficulty["label_ko"]), self.builder.goals_text(difficulty),
            color, sound), "announce")
        if action.startswith("demo_"):
            self._start_demo(action)

    def _reset_course(self, action: str) -> None:
        if action == "retry":
            self.executor.clear_inventory()
        pos = self.executor.player_pos()
        if action == "cycle_difficulty" and self.builder.in_plaza(pos):
            self.motion.position = pos           # 제어판 앞에서 계속 누를 수 있게 옮기지 않는다
        else:
            self.motion.teleport(self.builder.waypoint_path("spawn")[0])
        self.builder.reset_progress()

    # ---- 워커 --------------------------------------------------------------------
    def _worker(self) -> None:
        while not self.stop_event.is_set():
            try:
                kind, data = self.events.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                self._process(kind, data)
            except Exception:
                log.exception("이벤트 처리 실패: %s", kind)

    def _process(self, kind: str, data) -> None:
        if kind == "event":
            payload, ri = data
            if self.demo_active:
                log.info("시연 중이므로 운동 이벤트를 무시합니다")
                self.engine.mark_seen(ri)
            else:
                self._play(payload, ri)
        elif kind == "demo":
            runner, payload, done = data
            try:
                if not runner.cancelled.is_set():
                    self._play(payload, f"demo-{uuid.uuid4().hex}")
            finally:
                done.set()
        elif kind == "action":
            self._handle_action(data)
        elif kind == "effect":
            self._run_effect(lambda: self.executor.execute([data]), data.kind)
        elif kind == "seen":
            self.engine.mark_seen(data)
        elif kind == "rejoin":
            self._run_effect(self._rejoin, kind)

    def _play(self, payload: dict, ri: str | None) -> None:
        """이벤트 1개를 처리한다. 초기화가 예약되어 있으면 어차피 지워질 진행이므로 건너뛴다."""
        if self.motion.cancel.is_set():
            self.engine.mark_seen(ri)
            return
        for effect in self.engine.handle_event(payload, ri):
            if self.motion.cancel.is_set():
                return
            self._run_effect(lambda e=effect: self.executor.execute([e]), effect.kind)

    def _run_effect(self, action: Callable[[], None], name: str) -> None:
        """RCON 이 끊기면 복구될 때까지 같은 Effect 에서 기다린다 (큐와 순서 보존)."""
        while not self.stop_event.is_set():
            try:
                return action()
            except RconAuthError as exc:
                return self._fatal(exc)
            except RconError as exc:
                log.error("RCON 불통, %s 처리 보류: %s", name, exc)
                self.stop_event.wait(self._RCON_RETRY_SEC)
            except Exception:
                log.exception("Effect 실행 실패: %s", name)
                return

    def _rejoin(self) -> None:
        log.info("플레이어 접속 감지: 마지막 위치로 복귀")
        self.builder.init_player()
        self.executor.reapply_player_hud()
        self.motion.resume()

    def _fatal(self, exc: Exception) -> None:
        log.error("%s", exc)
        self.exit_code = EXIT_RCON
        self.stop_event.set()


# ==========================================================================
# CLI
# ==========================================================================
def _setup_logging(settings: dict, root: Path) -> Path:
    cfg = settings["logging"]
    path = Path(cfg["file"])
    path = path if path.is_absolute() else root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=cfg["level"], format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(path, encoding="utf-8")],
        force=True)
    return path.parent


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="twin.mobius_twin", description="마인크래프트 디지털 트윈 컨트롤러")
    ap.add_argument("--config", default="config/settings.json")
    build = ap.add_mutually_exclusive_group()
    build.add_argument("--rebuild", action="store_true", help="코스를 처음부터 전부 다시 짓는다")
    build.add_argument("--no-build", action="store_true", help="코스 건설·초기화를 생략한다")
    ap.add_argument("--dry-rcon", action="store_true", help="RCON 전송 대신 명령을 파일로 기록한다")
    ap.add_argument("--reset-only", action="store_true",
                    help="월드·코스만 초기화하고 종료한다 (Mobius 불필요)")
    ap.add_argument("--skip-player-wait", action="store_true", help="플레이어 접속을 기다리지 않는다")
    ap.add_argument("--motion-mode", choices=MOTION_MODES, default=None,
                    help="이동 방식 (기본 settings 의 motion.mode)")
    args = ap.parse_args(argv)
    if args.reset_only and args.no_build:
        ap.error("--reset-only 와 --no-build 는 함께 쓸 수 없습니다")

    root = Path(__file__).resolve().parent.parent
    settings = load_settings(args.config)
    if args.motion_mode:
        settings["motion"]["mode"] = args.motion_mode
    log_dir = _setup_logging(settings, root)
    app = TwinApp(settings, args.rebuild, args.no_build, args.dry_rcon, args.reset_only,
                  args.skip_player_wait)
    try:
        return app.run()
    except KeyboardInterrupt:
        log.info("종료합니다")
        return EXIT_OK
    finally:
        if args.dry_rcon:
            out = log_dir / "dry_rcon_commands.log"
            out.write_text("\n".join(app.rcon.sent) + "\n", encoding="utf-8")
            log.info("[DRY] 명령 %d개 기록: %s", len(app.rcon.sent), out)


if __name__ == "__main__":
    raise SystemExit(main())
