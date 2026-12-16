"""카메라 없이 운동 이벤트를 만들어 보내는 모의 시뮬레이터 (architecture.md §13.4).

    python tools/mock_exercise_sender.py --mode direct-twin --scenario full
    python tools/mock_exercise_sender.py --mode http --scenario plank_sag
    python tools/mock_exercise_sender.py --mode tas --scenario string_con     (Pi에서)

mode
  http         Mobius /exercise 에 CIN 직접 POST (트윈이 따로 실행 중이어야 화면에 반영)
  tas          &Cube TAS(TCP 3105)로 송신
  direct-twin  Mobius/MQTT 없이 이 프로세스가 GameEngine 과 RCON 연출을 직접 실행
scenario
  full             스쿼트 5 → 플랭크 tick 12 → 푸시업 5 (코스 완주)
  plank_sag        스쿼트 5 (계곡 진입) → 플랭크 tick 3 → PLANK_SAG 3회
  mismatch         절벽 단계에서 푸시업 3회 (무시 확인)
  string_con       con 을 JSON 문자열로 보낸 스쿼트 3회
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))       # `python tools/mock_exercise_sender.py` 로 실행할 때 필요하다

from device import DEFAULT_CONFIG, load_settings, make_ri, now_iso  # noqa: E402
from device.pose_analyzer import ExerciseEvent  # noqa: E402
from device.tas_client import MobiusDirectClient, TasClient  # noqa: E402

log = logging.getLogger("mock")

SCENARIOS = ("full", "plank_sag", "mismatch", "string_con")
# twin 패키지가 없는 Pi 에서도 실행되므로 twin.motion_controller.MOTION_MODES 를 import 하지 않는다.
MOTION_MODES = ("key_hybrid", "tp_interp")
DEFAULT_INTERVAL = 0.8
FAST_INTERVAL = 0.05
FAST_STEP_INTERVAL = 0.01
FINALE_SEC = 5.0                    # 마지막 연출을 볼 수 있게 보스바를 잠시 남긴다

# 코드별 대표 측정값: (score, knee, elbow, body_line)
_SAMPLES = {
    ("squat", "OK"): (94, 88.0, 162.0, 171.0),
    ("squat", "SQUAT_DEPTH"): (30, 120.0, 158.0, 169.0),
    ("pushup", "OK"): (84, 172.0, 88.0, 170.0),
    ("plank", "OK"): (88, 172.0, 91.0, 168.0),
    ("plank", "PLANK_SAG"): (34, 168.0, 91.0, 150.0),
}


# --------------------------------------------------------------------------- #
# 시나리오
# --------------------------------------------------------------------------- #


def make_event(settings: dict, exercise: str, count: int, code: str = "OK",
               duration: float = 2.0, hold_sec: float = 0.0) -> dict:
    """device 가 보내는 것과 같은 스키마(§5.4)의 이벤트."""
    ex = settings["exercise"]
    template = ex["feedback"][code]
    if isinstance(template, dict):
        template = template[exercise]
    feedback = template.format(
        hold_sec=hold_sec, squat_down_deg=ex["squat"]["down_deg"],
        pushup_down_deg=ex["pushup"]["down_deg"],
        body_line_min_deg=ex["plank"]["body_line_min_deg"])
    valid = code == "OK"
    event_type = ("plank_tick" if exercise == "plank" else "rep") if valid else "invalid"
    score, knee, elbow, body = _SAMPLES[exercise, code]
    return ExerciseEvent(
        exercise=exercise, event_type=event_type, count=count, hold_sec=hold_sec, valid=valid,
        score=score, rep_duration_sec=duration, feedback_code=code, feedback_ko=feedback,
        angles={"knee": knee, "elbow": elbow, "body_line": body}, timestamp=now_iso(),
    ).to_payload()


def build_scenario(name: str, settings: dict) -> list[dict]:
    tick = float(settings["exercise"]["plank"]["tick_sec"])

    def reps(exercise: str, n: int) -> list[dict]:
        return [make_event(settings, exercise, i) for i in range(1, n + 1)]

    def ticks(n: int) -> list[dict]:
        return [make_event(settings, "plank", i, duration=tick, hold_sec=tick * i)
                for i in range(1, n + 1)]

    if name == "full":
        return reps("squat", 5) + ticks(12) + reps("pushup", 5)
    if name == "plank_sag":
        # 트윈은 절벽에서 시작하므로 먼저 계곡까지 진행시킨다.
        return reps("squat", 5) + ticks(3) + [
            make_event(settings, "plank", 3, "PLANK_SAG", sec, tick * 3) for sec in (1.5, 4.5, 7.5)]
    if name == "mismatch":
        return reps("pushup", 3)
    if name == "string_con":
        return reps("squat", 3)
    raise ValueError(f"unknown scenario: {name!r}")


def paced(events: list[dict], interval: float):
    """interval 간격으로 (순번, 이벤트)를 내보낸다. timestamp 는 내보내는 시각이다."""
    for n, payload in enumerate(events, 1):
        if n > 1:
            time.sleep(interval)
        payload["timestamp"] = now_iso()
        log.info("[%d/%d] %s/%s count=%d %.1fs %s", n, len(events), payload["exercise"],
                 payload["event_type"], payload["count"], payload["rep_duration_sec"],
                 payload["feedback_code"])
        yield n, payload


# --------------------------------------------------------------------------- #
# http / tas
# --------------------------------------------------------------------------- #


def run_remote(args: argparse.Namespace, settings: dict, events: list[dict]) -> int:
    as_string = args.scenario == "string_con"
    if args.mode == "http":
        client = MobiusDirectClient(settings, args.mobius_host or settings["mobius"]["pc_host"])
        target = client.url
    else:
        client = TasClient.from_settings(settings)
        target = f"{client.host}:{client.port}"
        if as_string:
            client.con_mode = "string"
    log.info("%s → %s", args.scenario, target)
    try:
        for n, payload in paced(events, args.interval):
            con = json.dumps(payload) if as_string and args.mode == "http" else payload
            if not client.send(con):
                log.error("전송 실패로 중단합니다 (%d/%d). %s 가 실행 중인지 확인하세요", n, len(events),
                          "Mobius" if args.mode == "http" else "&Cube(thyme.js)")
                return 1
        time.sleep(0.2)             # &Cube 가 마지막 프레임을 읽기 전에 연결이 닫히지 않게 한다
    finally:
        client.close()
    log.info("완료: %d건 전송", len(events))
    return 0


# --------------------------------------------------------------------------- #
# direct-twin
# --------------------------------------------------------------------------- #


def run_direct_twin(args: argparse.Namespace, settings: dict, events: list[dict]) -> int:
    # http/tas 모드는 twin 패키지가 없는 Pi 에서도 실행되어야 하므로 여기서 import 한다.
    from twin.mobius_twin import TwinApp, parse_con

    settings = copy.deepcopy(settings)
    if args.motion_mode:
        settings["motion"]["mode"] = args.motion_mode
    if args.fast:
        settings["motion"]["step_interval_sec"] = FAST_STEP_INTERVAL
        settings["motion"]["backlog_step_interval_sec"] = FAST_STEP_INTERVAL
    as_string = args.scenario == "string_con"

    class DirectTwin(TwinApp):
        """접속·플레이어 대기·코스 준비는 트윈과 같고, 이벤트만 시나리오에서 받는다."""

        def publish_status(self, status: dict) -> bool:
            log.info("[STATUS] %s/%s %g/%g 보상=%s", status["stage"],
                     status["expected_exercise"], status["stage_progress"], status["stage_goal"],
                     status["rewards"])
            return True

        def _serve(self, online: bool) -> None:
            try:
                self.executor.execute(self.engine.start())
                for _, payload in paced(events, args.interval):
                    con = parse_con(json.dumps(payload) if as_string else payload)
                    self.executor.execute(self.engine.handle_event(con, make_ri("mock")))
                if not (self.dry or args.fast):
                    time.sleep(FINALE_SEC)
            finally:
                self.executor.cleanup()
            log.info("완료: 단계=%s 진행=%g/%g 보상=%s", self.engine.stage, self.engine.progress,
                     self.engine.goal, self.engine.rewards)

    app = DirectTwin(settings, dry_rcon=args.dry_rcon, skip_player_wait=args.skip_player_wait)
    code = app.run()
    if args.dry_rcon:
        out = ROOT / settings["paths"]["log_dir"] / "mock_dry_rcon_commands.log"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(app.rcon.sent) + "\n", encoding="utf-8")
        log.info("[DRY] 명령 %d개 기록: %s", len(app.rcon.sent), out)
    return code


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mode", choices=("http", "tas", "direct-twin"), required=True)
    p.add_argument("--scenario", choices=SCENARIOS, default="full")
    p.add_argument("--config", default=DEFAULT_CONFIG, help="settings.json 경로")
    p.add_argument("--interval", type=float, default=None,
                   help=f"이벤트 간격(초). 기본 {DEFAULT_INTERVAL}, --fast 면 {FAST_INTERVAL}")
    p.add_argument("--fast", action="store_true", help="간격과 이동 연출을 짧게 줄인다 (항상 tp 로 이동)")
    p.add_argument("--dry-rcon", action="store_true",
                   help="direct-twin: RCON 전송 대신 logs/mock_dry_rcon_commands.log 에 기록")
    p.add_argument("--skip-player-wait", action="store_true",
                   help="direct-twin: 플레이어 접속을 기다리지 않는다")
    p.add_argument("--motion-mode", choices=MOTION_MODES, default=None,
                   help="direct-twin: 이동 방식 (기본 settings 의 motion.mode)")
    p.add_argument("--mobius-host", default=None, help="http: Mobius 주소 (기본 mobius.pc_host)")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode != "direct-twin" and (args.dry_rcon or args.skip_player_wait or args.motion_mode):
        parser.error("--dry-rcon, --skip-player-wait, --motion-mode 는 "
                     "--mode direct-twin 에서만 쓸 수 있습니다")
    if args.mobius_host and args.mode != "http":
        parser.error("--mobius-host 는 --mode http 에서만 쓸 수 있습니다")
    if args.interval is None:
        args.interval = FAST_INTERVAL if args.fast else DEFAULT_INTERVAL
    elif args.interval < 0:
        parser.error("--interval 은 0 이상이어야 합니다")

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    events = build_scenario(args.scenario, settings)
    try:
        return (run_direct_twin if args.mode == "direct-twin" else run_remote)(
            args, settings, events)
    except KeyboardInterrupt:
        log.info("중단합니다")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
