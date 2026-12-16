"""이동 연출 (§10).

key_hybrid  마인크래프트 창이 앞에 있으면 실제 키 입력으로 걷고, 안 되면 tp 로 마무리한다.
tp_interp   항상 마이크로 스텝 텔레포트로 이동한다.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from dataclasses import dataclass

from .key_driver import KeyDriver
from .snbt_hud import block_center, playsound_cmd

log = logging.getLogger("twin.motion")

_OFFLINE_MARKERS = ("No entity was found", "No player was found")
_LADDER_SOUND_EVERY = 0.5
_START_SNAP_DISTANCE = 3.0

MOTION_MODES = ("key_hybrid", "tp_interp")
_FAST_INTERVAL = 0.035          # 이보다 촘촘한 이동(--fast, 자동 완성)은 걷는 속도로 못 따라간다
_KEY_START_SNAP = 3.5
_CLIMB_PITCH = -25.0
_CLIMB_TOP_MARGIN = 0.12
_LANDING_MARGIN = 0.2
_FALL_DROP = 1.0                # 출발·목표보다 이만큼 낮아지면 길에서 떨어진 것으로 본다
_AIM_REPEAT_SEC = 0.25
_SETTLE_SEC = 0.2               # 키를 뗀 뒤 관성으로 미끄러지는 시간
_SETTLE_RADIUS = 0.75           # 블록 중앙에서 0.8 을 넘으면 발판 밖으로 떨어진다

_NUM = r"(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)d?"
_POS_RE = re.compile(rf"\[\s*{_NUM}\s*,\s*{_NUM}\s*,\s*{_NUM}\s*\]")


@dataclass
class Waypoint:
    """월드 블록 좌표 웨이포인트. 이동 시 (x+0.5, y, z+0.5) 로 중앙 보정한다.

    kind: start | walk | climb | hop | bridge
    """
    x: float
    y: float
    z: float
    kind: str = "walk"
    pitch: float = 0.0
    hop_height: float = 0.0


class _KeyAbort(Exception):
    """키 이동을 계속할 수 없다. 남은 경로는 tp 로 마무리한다."""


class _MoveCancelled(Exception):
    """cancel 이 켜져 이동을 그 자리에서 멈춘다 (tp 로 마무리하지 않는다)."""


@dataclass
class _KeyRun:
    """키 이동 한 번의 진행 상태. index 는 아직 끝나지 않은 첫 웨이포인트다."""
    pos: tuple[float, float, float]
    index: int = 0
    deadline: float = 0.0
    floor_y: float = -math.inf
    anchor: tuple[float, float, float] = (0.0, 0.0, 0.0)
    anchor_at: float = 0.0
    next_poll: float = 0.0
    aim: tuple[float, float] | None = None
    aim_at: float = 0.0


class MotionController:
    def __init__(self, rcon, settings: dict, key_driver=None):
        self.rcon = rcon
        self.player = settings["player"]["name"]
        self.cfg = settings["motion"]
        self.sounds = settings["sounds"]
        self.particles = settings["particles"]
        course = settings["course"]
        self.yaw = float(course["yaw_east"])
        shift = [o - d for o, d in zip(course["origin"], course["origin_design"])]
        spawn = [v + s for v, s in zip(course["waypoints"]["spawn"], shift)]
        # 마지막 목표 tp 좌표. 플레이어가 오프라인이어도 갱신되어 checkpoint 로 쓰인다.
        self.position: tuple[float, float, float] = block_center(*spawn)
        self.pitch = float(self.cfg["default_pitch"])
        self.online = True
        # 켜져 있는 동안 진행 중인 이동을 멈추고 새 이동도 시작하지 않는다. 다른 스레드가 켠다.
        self.cancel = threading.Event()
        if self._mode() not in MOTION_MODES:
            raise ValueError(f"motion.mode must be one of {MOTION_MODES}: {self._mode()!r}")
        self.key_driver = KeyDriver(self.cfg) if key_driver is None else key_driver

    def _mode(self) -> str:
        return self.cfg.get("mode", "key_hybrid")

    # ---- 순수 계산 ----------------------------------------------------------
    @staticmethod
    def interpolate(a: Waypoint, b: Waypoint, step_len: float, hop_steps: int) -> list[tuple]:
        """a → b 의 tp 좌표 [(x, y, z, pitch), ...].

        블록 중앙 보정이 적용된 값이며 시작점은 빼고 끝점은 포함한다 (u = 1/n .. 1).
        """
        pa, pb = block_center(a.x, a.y, a.z), block_center(b.x, b.y, b.z)
        hop = b.kind == "hop"
        if hop:
            n = max(1, int(hop_steps))
        else:
            # 부동소수 오차로 한 스텝이 더 생기지 않게 아주 작은 값을 뺀다.
            n = max(1, math.ceil(math.dist(pa, pb) / step_len - 1e-9))
        points = []
        for j in range(1, n + 1):
            u = j / n
            x, y, z = (p + (q - p) * u for p, q in zip(pa, pb))
            if hop:
                y += 4.0 * b.hop_height * u * (1.0 - u)
            points.append((x, y, z, a.pitch + (b.pitch - a.pitch) * u))
        return points

    @staticmethod
    def yaw_towards(px: float, pz: float, tx: float, tz: float) -> float:
        """(px, pz) 에서 (tx, tz) 를 바라보는 yaw (남 0, 서 90, 북 ±180, 동 -90)."""
        return math.degrees(math.atan2(-(tx - px), (tz - pz)))

    # ---- 실행 ---------------------------------------------------------------
    def teleport(self, wp: Waypoint) -> bool:
        self.position = block_center(wp.x, wp.y, wp.z)
        self.pitch = wp.pitch
        return self._tp(*self.position, wp.pitch)

    def resume(self) -> bool:
        """재접속한 플레이어를 checkpoint 로 되돌린다."""
        return self._tp(*self.position, self.pitch)

    def move_path(self, path: list[Waypoint], step_interval: float | None = None,
                  sound: str = "stone") -> None:
        """현재 위치에서 path 를 차례로 따라간다. 오프라인이면 checkpoint 만 갱신한다."""
        if not path or self.cancel.is_set():
            return
        if self._can_use_keys(step_interval):
            self._move_path_keys(path, step_interval, sound)
        else:
            self._move_path_tp(path, step_interval, sound)

    # ---- tp 보간 이동 ----------------------------------------------------------
    def _move_path_tp(self, path: list[Waypoint], step_interval: float | None,
                      sound: str) -> None:
        interval = float(self.cfg["step_interval_sec"] if step_interval is None
                         else step_interval)
        walked = climbed = 0.0
        next_at = time.monotonic()
        for wp in path:
            x, y, z = self.position
            cur = Waypoint(x - 0.5, y, z - 0.5, pitch=self.pitch)
            if wp.kind == "start":
                gap = math.dist(self.position, block_center(wp.x, wp.y, wp.z))
                if gap < 1e-6:
                    continue
                if gap > _START_SNAP_DISTANCE:
                    if not self.teleport(wp):
                        return self._skip_to(path[-1])
                    continue
            if wp.kind == "hop" and wp.hop_height <= 0:
                wp = Waypoint(wp.x, wp.y, wp.z, wp.kind, wp.pitch, float(self.cfg["hop_height"]))
            prev = self.position
            for x, y, z, pitch in self.interpolate(cur, wp, self._step_len(wp.kind),
                                                   self.cfg["hop_steps"]):
                if not self._tp(x, y, z, pitch):
                    return self._skip_to(path[-1])
                self.position, self.pitch = (x, y, z), pitch
                step = math.dist(prev, self.position)
                prev = self.position
                if wp.kind == "climb":
                    climbed += step
                    if climbed >= _LADDER_SOUND_EVERY - 1e-9:
                        climbed = 0.0
                        self.rcon.command(playsound_cmd(
                            self.player, self.sounds["step_ladder"], "player", 0.6, 1.0))
                elif wp.kind != "hop":
                    walked += step
                    if walked >= float(self.cfg["footstep_every_blocks"]) - 1e-9:
                        walked = 0.0
                        self._footstep(sound)
                # RCON 왕복 시간을 빼고 쉬어야 실제 간격이 step_interval 에 맞는다.
                next_at = max(next_at + interval, time.monotonic())
                self._sleep_until(next_at)
                if self.cancel.is_set():
                    return
            if wp.kind == "hop":
                self._landing_fx()

    def _skip_to(self, wp: Waypoint) -> None:
        log.info("플레이어 오프라인: 이동을 건너뛰고 checkpoint 만 갱신")
        self.position = block_center(wp.x, wp.y, wp.z)
        self.pitch = wp.pitch

    def _step_len(self, kind: str) -> float:
        key = {"climb": "climb_step_blocks", "bridge": "bridge_step_blocks"}.get(
            kind, "walk_step_blocks")
        return float(self.cfg[key])

    def _tp(self, x: float, y: float, z: float, pitch: float) -> bool:
        d = int(self.cfg["coord_decimals"])
        pitch = round(pitch, 1) + 0.0      # -0.0 제거
        resp = self.rcon.command(
            f"tp {self.player} {x:.{d}f} {y:.{d}f} {z:.{d}f} {self.yaw:.1f} {pitch:.1f}")
        self.online = not any(m in resp for m in _OFFLINE_MARKERS)
        return self.online

    # ---- 실제 키 입력 이동 -------------------------------------------------------
    def _can_use_keys(self, step_interval: float | None) -> bool:
        if self._mode() != "key_hybrid" or getattr(self.rcon, "dry_run", False):
            return False
        # --fast 는 인자가 아니라 설정의 step_interval_sec 를 줄이므로 실제 간격으로 판단한다.
        interval = self.cfg["step_interval_sec"] if step_interval is None else step_interval
        return float(interval) > _FAST_INTERVAL and self.key_driver.is_minecraft_focused()

    def _num(self, key: str, default: float) -> float:
        return float(self.cfg.get(key, default))

    def get_player_pos(self) -> tuple[float, float, float] | None:
        """서버가 아는 실제 좌표. 오프라인이거나 응답을 해석할 수 없으면 None."""
        resp = self.rcon.command(f"data get entity {self.player} Pos")
        self.online = not any(m in resp for m in _OFFLINE_MARKERS)
        m = _POS_RE.search(resp)
        return tuple(float(v) for v in m.groups()) if m else None

    def _rotate(self, yaw: float, pitch: float) -> bool:
        """위치는 그대로 두고 시선만 돌린다."""
        view = f"{yaw:.1f} {round(pitch, 1) + 0.0:.1f}"
        resp = self.rcon.command(f"rotate {self.player} {view}")
        if "Unknown" in resp:              # /rotate 가 없는 구버전 서버
            resp = self.rcon.command(
                f"execute as {self.player} at @s run tp @s ~ ~ ~ {view}")
        self.online = not any(m in resp for m in _OFFLINE_MARKERS)
        return self.online

    def _move_path_keys(self, path: list[Waypoint], step_interval: float | None,
                        sound: str) -> None:
        run = _KeyRun(self.position)
        try:
            try:
                self._follow_with_keys(run, path, sound)
            finally:
                self.key_driver.release_all()
        except _MoveCancelled:
            log.info("이동 취소")
            return
        except _KeyAbort as exc:
            log.info("키 이동 중단 (%s): 남은 웨이포인트 %d개는 tp 로 이동", exc,
                     len(path) - run.index)
            self._move_path_tp(path[run.index:], step_interval, sound)
            return
        self._settle(run, path[-1])

    def _follow_with_keys(self, run: _KeyRun, path: list[Waypoint], sound: str) -> None:
        pos = self.get_player_pos()
        if pos is None:
            raise _KeyAbort("위치 조회 실패")
        run.pos = self.position = pos
        while run.index < len(path):
            wp = path[run.index]
            if wp.kind == "start":
                if math.dist(run.pos, block_center(wp.x, wp.y, wp.z)) > _KEY_START_SNAP:
                    if not self.teleport(wp):
                        raise _KeyAbort("플레이어 오프라인")
                    run.pos = self.position
                run.index += 1
            elif wp.kind == "climb":
                self._key_climb(run, path)
            elif wp.kind == "hop":
                self._key_hop(run, wp)
            else:
                self._key_walk(run, path, sound)

    def _key_walk(self, run: _KeyRun, path: list[Waypoint], sound: str) -> None:
        """이어지는 walk/bridge 웨이포인트를 W 를 떼지 않고 지나간다."""
        origin = run.pos
        while run.index < len(path) and path[run.index].kind not in ("start", "climb", "hop"):
            wp = path[run.index]
            target = block_center(wp.x, wp.y, wp.z)
            self._begin_leg(run, target)
            self._walk_leg(run, origin, target, wp.pitch)
            origin = target
            run.index += 1
        # 사다리로 이어질 때 W 를 뗐다 바로 누르면 두 번 탭으로 인식되어 달리기가 켜진다.
        if run.index == len(path) or path[run.index].kind != "climb":
            self.key_driver.key_up("w")
        self._footstep(sound)

    def _walk_leg(self, run: _KeyRun, origin: tuple, target: tuple, pitch: float) -> None:
        tolerance = self._num("steer_lateral_tolerance", 0.25)
        if self._arrived(run.pos, origin, target):
            return
        off_line = abs(self._offsets(run.pos, origin, target)[1]) > tolerance
        self._aim(run, self._yaw_to(run.pos if off_line else origin, target), pitch)
        self._press("w")
        best = math.inf
        while True:
            self._observe(run)
            if self._arrived(run.pos, origin, target):
                return
            remain = math.hypot(target[0] - run.pos[0], target[2] - run.pos[2])
            best = min(best, remain)
            lateral = abs(self._offsets(run.pos, origin, target)[1])
            # 사용자가 마우스로 돌려 멀어지는 경우도 되돌린다.
            if lateral > tolerance or remain > best + tolerance:
                self._aim(run, self._yaw_to(run.pos, target), pitch)

    def _key_climb(self, run: _KeyRun, path: list[Waypoint]) -> None:
        """사다리·덩굴을 오르고, 바로 뒤가 hop 이면 W 를 유지한 채 층계참에 올라선다."""
        wp = path[run.index]
        top = block_center(wp.x, wp.y, wp.z)
        self._begin_leg(run, top)
        self._aim(run, self.yaw, _CLIMB_PITCH)
        self._press("w")
        self._press("space")
        while run.pos[1] < top[1] - _CLIMB_TOP_MARGIN:
            self._observe(run)
        self.key_driver.key_up("space")
        self._aim(run, self.yaw, 0.0)
        run.index += 1

        landing = path[run.index] if run.index < len(path) else None
        if landing is not None and landing.kind == "hop":
            target = block_center(landing.x, landing.y, landing.z)
            self._begin_leg(run, target)
            length = math.hypot(target[0] - top[0], target[2] - top[2])
            while self._offsets(run.pos, top, target)[0] < length - _LANDING_MARGIN:
                self._observe(run)
            self.key_driver.key_up("w")
            self._landing_fx()
            run.index += 1
        elif landing is None or landing.kind in ("start", "climb"):
            self.key_driver.key_up("w")
        self.rcon.command(playsound_cmd(
            self.player, self.sounds["step_ladder"], "player", 0.6, 1.0))

    def _key_hop(self, run: _KeyRun, wp: Waypoint) -> None:
        """W 를 누른 채 Space 를 한 번 쳐서 실제로 점프한다."""
        origin, target = run.pos, block_center(wp.x, wp.y, wp.z)
        self._begin_leg(run, target)
        self._aim(run, self._yaw_to(origin, target), wp.pitch)
        self._press("w")
        if self.key_driver.tap("space", self._num("jump_pulse_sec", 0.12)) is False:
            raise _KeyAbort("키 입력 실패")
        while not self._arrived(run.pos, origin, target):
            self._observe(run)
        self.key_driver.key_up("w")
        while run.pos[1] > target[1] + 0.3:         # 착지할 때까지
            self._observe(run)
        self._landing_fx()
        run.index += 1

    def _settle(self, run: _KeyRun, last: Waypoint) -> None:
        """멈춘 자리를 확인한다. 관성으로 발판을 벗어났을 때만 tp 로 바로잡는다.

        절벽 위에서 마지막 점프가 남아 잠시 떠 있는 것은 정상이므로 낮아진 경우만 본다.
        """
        if last.kind == "start":
            return
        time.sleep(_SETTLE_SEC)
        pos = self.get_player_pos()
        if pos is None:
            return self._skip_to(last)
        target = block_center(last.x, last.y, last.z)
        off = math.hypot(pos[0] - target[0], pos[2] - target[2])
        if off > _SETTLE_RADIUS or pos[1] < target[1] - _FALL_DROP:
            log.info("도착 위치 보정: 수평 %.2f, 높이 %.2f 블록", off, pos[1] - target[1])
            self.teleport(last)
            return
        self.position, self.pitch = target, last.pitch       # checkpoint 는 정확한 블록 중앙

    # ---- 키 이동 도우미 ----------------------------------------------------------
    def _begin_leg(self, run: _KeyRun, target: tuple) -> None:
        now = time.monotonic()
        run.deadline = now + max(3.5, math.dist(run.pos, target) * 1.2)
        run.floor_y = min(run.pos[1], target[1]) - _FALL_DROP
        run.anchor, run.anchor_at = run.pos, now

    def _observe(self, run: _KeyRun) -> None:
        """다음 주기까지 기다렸다가 실제 위치를 읽는다. 계속할 수 없으면 _KeyAbort."""
        wait = run.next_poll - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        run.next_poll = time.monotonic() + self._num("key_poll_sec", 0.04)
        if self.cancel.is_set():
            raise _MoveCancelled
        self._require_focus()
        pos = self.get_player_pos()
        if pos is None:
            raise _KeyAbort("위치 조회 실패")
        run.pos = self.position = pos
        now = time.monotonic()
        if math.dist(pos, run.anchor) >= self._num("stuck_min_move", 0.04):
            run.anchor, run.anchor_at = pos, now
        elif now - run.anchor_at >= self._num("stuck_timeout_sec", 0.7):
            raise _KeyAbort("끼임")
        if pos[1] < run.floor_y:
            raise _KeyAbort("추락")
        if now >= run.deadline:
            raise _KeyAbort("시간 초과")

    def _require_focus(self) -> None:
        if not self.key_driver.is_minecraft_focused():
            raise _KeyAbort("창 포커스 상실")

    def _press(self, key: str) -> None:
        self._require_focus()              # 다른 창에 글자가 입력되지 않게 직전에 확인한다
        if self.key_driver.key_down(key) is False:
            raise _KeyAbort("키 입력 실패")

    def _aim(self, run: _KeyRun, yaw: float, pitch: float) -> None:
        """시선을 맞춘다. 같은 방향을 매 주기 다시 보내지는 않는다."""
        now = time.monotonic()
        if run.aim is not None and now - run.aim_at < _AIM_REPEAT_SEC:
            turn = (yaw - run.aim[0] + 180.0) % 360.0 - 180.0
            if abs(turn) < 2.0 and abs(pitch - run.aim[1]) < 0.1:
                return
        if not self._rotate(yaw, pitch):
            raise _KeyAbort("플레이어 오프라인")
        run.aim, run.aim_at = (yaw, pitch), now
        self.pitch = pitch

    def _yaw_to(self, origin: tuple, target: tuple) -> float:
        return self.yaw_towards(origin[0], origin[2], target[0], target[2])

    @staticmethod
    def _offsets(pos: tuple, origin: tuple, target: tuple) -> tuple[float, float]:
        """origin → target 수평선을 기준으로 한 (진행 거리, 횡방향 이탈)."""
        dx, dz = target[0] - origin[0], target[2] - origin[2]
        length = math.hypot(dx, dz)
        if length < 1e-9:
            return 0.0, 0.0
        px, pz = pos[0] - origin[0], pos[2] - origin[2]
        return (px * dx + pz * dz) / length, (px * dz - pz * dx) / length

    def _arrived(self, pos: tuple, origin: tuple, target: tuple) -> bool:
        """목표 반경 안이거나 목표를 지나는 진행 수직 평면을 넘었는가."""
        if math.hypot(target[0] - pos[0], target[2] - pos[2]) <= self._num(
                "arrival_tolerance", 0.35):
            return True
        length = math.hypot(target[0] - origin[0], target[2] - origin[2])
        return length > 1e-9 and self._offsets(pos, origin, target)[0] >= length

    # ---- 효과 -----------------------------------------------------------------
    def _landing_fx(self) -> None:
        self.rcon.command(f"execute at {self.player} run particle {self.particles['landing']}")

    def _footstep(self, sound: str) -> None:
        particle = self.particles["footstep"]
        if sound == "wood":
            # 설정 문자열의 "블록 파티클 + 뒤쪽 인자" 에서 블록만 바꾼다.
            particle = self.particles["bridge_build"] + particle[particle.rfind("}") + 1:]
        key = "step_wood" if sound == "wood" else "step_stone"
        self.rcon.command(playsound_cmd(self.player, self.sounds[key], "player", 0.6, 1.0))
        self.rcon.command(f"execute at {self.player} run particle {particle}")

    def _sleep_until(self, deadline: float) -> None:
        if getattr(self.rcon, "dry_run", False):
            return
        remain = deadline - time.monotonic()
        if remain > 0:
            time.sleep(remain)
