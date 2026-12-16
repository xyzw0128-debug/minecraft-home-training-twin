"""엔트리포인트: 카메라/동영상 → 자세 판정 → 이벤트 전송 (architecture.md §6.11).

    python -m device.exercise_device --config config/settings.json

노트북 단독 테스트:
    python -m device.exercise_device --direct-mobius --mobius-host 127.0.0.1
    python -m device.exercise_device --dry-run --no-sync --mode squat --video squat.mp4
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import cv2

from . import DEFAULT_CONFIG, load_settings, resolve_path
from .pose_analyzer import LANDMARKS, ExerciseEvent, PoseAnalyzer, PoseEstimator
from .stage_sync import StageSync
from .tas_client import MobiusDirectClient, TasClient

__all__ = ["main"]

log = logging.getLogger("device")

# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m device.exercise_device", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=DEFAULT_CONFIG, help="settings.json 경로")
    p.add_argument("--camera", type=int, default=None, help="카메라 번호 (기본: settings.camera.index)")
    p.add_argument("--video", default=None, help="카메라 대신 사용할 동영상 파일")
    p.add_argument("--model", default=None, help="pose 모델 (기본: settings.paths.pose_model)")
    p.add_argument("--mode", choices=("auto", "squat", "plank", "pushup"), default="auto")
    p.add_argument("--direct-mobius", action="store_true", help="&Cube 대신 Mobius HTTP로 직접 전송")
    p.add_argument("--mobius-host", default=None, help="stage_sync/direct-mobius 대상 호스트")
    p.add_argument("--no-sync", action="store_true", help="스테이지 동기화 끄기")
    p.add_argument("--headless", action="store_true", help="GUI 창 없이 실행")
    p.add_argument("--dry-run", action="store_true", help="전송하지 않고 콘솔에 출력")
    p.add_argument("--web-preview", type=int, default=0, metavar="PORT",
                   help="0보다 크면 이 포트로 MJPEG 프리뷰 제공")
    return p


# --------------------------------------------------------------------------- #
# 이벤트 전송 (카메라 루프가 네트워크 지연에 막히지 않도록 별도 스레드)
# --------------------------------------------------------------------------- #


class ConsoleClient:
    """--dry-run: 전송 대신 콘솔 출력."""

    name = "DRY-RUN"
    online = True
    pending = 0

    def send(self, payload: dict) -> bool:
        print("[DRY-RUN]", json.dumps(payload, ensure_ascii=False), flush=True)
        return True

    def flush(self, force: bool = True) -> int:
        return 0

    def close(self) -> None:
        pass


class EventSender(threading.Thread):
    RETRY_TICK_SEC = 0.5

    def __init__(self, client):
        super().__init__(name="event-sender", daemon=True)
        self.client = client
        self._q: queue.Queue[dict | None] = queue.Queue()

    def submit(self, event: ExerciseEvent) -> None:
        self._q.put(event.to_payload())

    def link_status(self) -> str:
        if self.client.online:
            return f"{self.client.name} OK"
        if self.client.pending:
            return f"{self.client.name} OFFLINE q={self.client.pending}"
        return f"{self.client.name} idle"

    def run(self) -> None:
        while True:
            try:
                payload = self._q.get(timeout=self.RETRY_TICK_SEC)
                if payload is None:
                    return
                self.client.send(payload)
            except queue.Empty:
                self.client.flush(force=False)
            except Exception:
                log.exception("[SEND] unexpected error")

    def stop(self, timeout: float = 8.0) -> None:
        """남은 이벤트를 처리한 뒤 클라이언트를 닫는다."""
        self._q.put(None)
        self.join(timeout)
        if self.is_alive():
            log.warning("[SEND] sender still busy; remaining events are lost")
        else:
            self.client.close()


def make_client(args: argparse.Namespace, settings: dict):
    if args.dry_run:
        return ConsoleClient()
    if args.direct_mobius:
        return MobiusDirectClient(settings, args.mobius_host)
    return TasClient.from_settings(settings)


# --------------------------------------------------------------------------- #
# 영상 입력
# --------------------------------------------------------------------------- #


class SourceError(RuntimeError):
    pass


class CameraSource:
    """웹캠. 일시적인 읽기 실패 시 다시 연다."""

    MAX_FAILS = 30
    MAX_REOPENS = 3

    def __init__(self, index: int, cfg: dict):
        self.index = index
        self.cfg = cfg
        self._cap = self._open()
        self._fails = 0
        self._reopens = 0

    def _try_open(self, *backend: int):
        cap = cv2.VideoCapture(self.index, *backend)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg["width"])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg["height"])
            cap.set(cv2.CAP_PROP_FPS, self.cfg["fps"])
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # 지연 누적 방지 (미지원 백엔드는 무시)
            # 열리기만 하고 프레임을 주지 않는 백엔드가 있어 실제로 읽어 본다.
            for _ in range(10):
                if cap.read()[0]:
                    return cap
                time.sleep(0.05)
        cap.release()
        return None

    def _open(self):
        cap = self._try_open()
        if cap is None and os.name == "nt":
            log.warning("[CAM] default backend failed for camera %d; trying DirectShow", self.index)
            cap = self._try_open(cv2.CAP_DSHOW)
        if cap is None:
            raise SourceError(f"cannot open camera {self.index}")
        log.info("[CAM] camera %d opened (%s)", self.index, cap.getBackendName())
        return cap

    def read(self):
        """(frame, t) 반환. 일시적 실패는 (None, t), 복구 불가는 SourceError."""
        ok, frame = self._cap.read()
        t = time.monotonic()
        if ok and frame is not None:
            self._fails = self._reopens = 0
            return frame, t
        self._fails += 1
        if self._fails >= self.MAX_FAILS:
            if self._reopens >= self.MAX_REOPENS:
                raise SourceError(f"camera {self.index} stopped delivering frames")
            self._reopens += 1
            log.warning("[CAM] no frames; reopening camera %d", self.index)
            self._cap.release()
            self._cap = self._open()
            self._fails = 0
        time.sleep(0.03)
        return None, t

    def close(self) -> None:
        self._cap.release()


class VideoSource:
    """동영상 파일. 판정 시간은 처리 속도와 무관하게 영상 시간을 기준으로 한다."""

    def __init__(self, path: str, realtime: bool):
        p = resolve_path(path)
        if not p.is_file():
            raise SourceError(f"video not found: {p}")
        self._cap = cv2.VideoCapture(str(p))
        if not self._cap.isOpened():
            raise SourceError(f"cannot open video: {p}")
        fps = self._cap.get(cv2.CAP_PROP_FPS)
        self._fps = fps if 1.0 <= fps <= 1000.0 else 30.0
        self._realtime = realtime
        self._start = time.monotonic()
        self._n = 0

    def read(self):
        ok, frame = self._cap.read()
        if not ok:
            raise EOFError
        t = self._start + self._n / self._fps
        self._n += 1
        if self._realtime:
            time.sleep(max(0.0, t - time.monotonic()))
        return frame, t

    def close(self) -> None:
        self._cap.release()


# --------------------------------------------------------------------------- #
# 헤드리스 키 입력
# --------------------------------------------------------------------------- #


class KeyReader(threading.Thread):
    """stdin에서 Enter 없이 한 글자씩 읽는다 (Linux: termios, Windows: msvcrt)."""

    def __init__(self):
        super().__init__(name="key-reader", daemon=True)
        self._keys: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._restore: Any = None
        self.enabled = bool(sys.stdin and sys.stdin.isatty())
        if not self.enabled:
            log.info("[KEY] stdin is not a terminal; keyboard input disabled")
        elif os.name != "nt":
            import termios
            import tty

            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
            self._restore = lambda: termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            tty.setcbreak(fd)  # 비정형 모드이지만 Ctrl+C는 계속 동작한다

    def get(self) -> str | None:
        try:
            return self._keys.get_nowait()
        except queue.Empty:
            return None

    def run(self) -> None:
        if not self.enabled:
            return
        if os.name == "nt":
            import msvcrt

            while not self._stop_event.wait(0.05):
                while msvcrt.kbhit():
                    self._keys.put(msvcrt.getwch())
            return

        import select

        fd = sys.stdin.fileno()
        while not self._stop_event.is_set():
            if select.select([fd], [], [], 0.2)[0]:
                data = os.read(fd, 1)
                if not data:
                    return
                self._keys.put(data.decode("latin-1"))

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(1.0)
        if self._restore is not None:
            self._restore()
            self._restore = None


# --------------------------------------------------------------------------- #
# 화면 상태와 오버레이
# --------------------------------------------------------------------------- #


@dataclass
class HudState:
    control: str  # AUTO | MANUAL
    mode: str
    expected: str
    state: str
    side: str
    knee: float | None
    elbow: float | None
    body: float | None
    count: int
    hold_sec: float
    score: int | None
    feedback_code: str
    link: str
    sync: str
    fps: float

    @property
    def cleared(self) -> bool:
        return self.mode == "none"


def _num(value: float | None) -> str:
    return "--" if value is None else f"{value:.0f}"


def status_line(h: HudState) -> str:
    if h.cleared:
        return f"[{h.control}] COURSE CLEARED | {h.link} | {h.sync} | {h.fps:.0f} fps"
    return (
        f"[{h.control}] {h.mode} (expected {h.expected}) {h.state} "
        f"count={h.count} hold={h.hold_sec:.1f}s "
        f"knee={_num(h.knee)} elbow={_num(h.elbow)} body={_num(h.body)} "
        f"score={'--' if h.score is None else h.score} {h.feedback_code} "
        f"| {h.link} | {h.sync} | {h.fps:.0f} fps"
    )


# 얼굴·손·발 세부점을 제외한 상하체 연결선
SKELETON = (
    (11, 12), (23, 24), (11, 23), (12, 24),
    (11, 13), (13, 15), (12, 14), (14, 16),
    (23, 25), (25, 27), (24, 26), (26, 28),
)
_SIDE_CHAIN = ("wrist", "elbow", "shoulder", "hip", "knee", "ankle")

_GRAY, _WHITE, _DARK = (150, 150, 150), (255, 255, 255), (30, 30, 30)
_GREEN, _RED, _YELLOW, _CYAN = (80, 220, 80), (70, 70, 240), (0, 220, 255), (255, 220, 80)
_FONT = cv2.FONT_HERSHEY_SIMPLEX


def _scale(frame) -> float:
    h, w = frame.shape[:2]
    return max(0.4, min(w / 640.0, h / 480.0))


def draw_skeleton(frame, landmarks, side: str | None, min_vis: float = 0.3) -> None:
    h, w = frame.shape[:2]
    s = _scale(frame)

    def visible(i: int) -> bool:
        return (landmarks[i].visibility or 0.0) >= min_vis

    def point(i: int) -> tuple[int, int]:
        return int(landmarks[i].x * w), int(landmarks[i].y * h)

    def draw(pairs, color, thickness: int, radius: int) -> None:
        for a, b in pairs:
            if visible(a) and visible(b):
                cv2.line(frame, point(a), point(b), color, thickness, cv2.LINE_AA)
        for i in {i for pair in pairs for i in pair}:
            if visible(i):
                cv2.circle(frame, point(i), radius, color, -1, cv2.LINE_AA)

    draw(SKELETON, _GRAY, max(1, round(2 * s)), max(2, round(3 * s)))
    if side is not None:
        ids = [LANDMARKS[side][name] for name in _SIDE_CHAIN]
        draw(list(zip(ids, ids[1:])), _YELLOW, max(2, round(4 * s)), max(3, round(6 * s)))


def draw_hud(frame, h: HudState) -> None:
    """OpenCV는 한글을 그리지 못하므로 영문/코드만 표시한다."""
    height, width = frame.shape[:2]
    s = _scale(frame)

    def text(msg: str, x: float, y: float, color=_WHITE, size: float = 0.5, bold: int = 1) -> None:
        cv2.putText(frame, msg, (int(x), int(y)), _FONT, size * s, color,
                    max(1, round(bold * s)), cv2.LINE_AA)

    top, bottom = int(74 * s), int(22 * s)
    for y0, y1 in ((0, top), (height - bottom, height)):
        frame[y0:y1] = (frame[y0:y1] * 0.4).astype(frame.dtype)

    pad = 8 * s
    text(f"{h.control}  MODE {h.mode.upper()}  EXPECT {h.expected.upper()}", pad, 18 * s, _CYAN)
    text(f"{h.fps:.0f} fps", width - 60 * s, 18 * s, _GRAY, 0.42)
    if h.cleared:
        text("COURSE CLEARED", width / 2 - 170 * s, height / 2, _GREEN, 1.3, 3)
    else:
        pose = "NO POSE" if h.knee is None else f"{h.side} {h.state}"
        text(f"KNEE {_num(h.knee)}  ELBOW {_num(h.elbow)}  BODY {_num(h.body)}  [{pose}]",
             pad, 38 * s)
        score = "--" if h.score is None else str(h.score)
        text(f"COUNT {h.count}  HOLD {h.hold_sec:.1f}s  SCORE {score}", pad, 60 * s, _WHITE, 0.6, 2)
        good = h.feedback_code in ("OK", "-")
        text(h.feedback_code, width - 190 * s, 60 * s, _GREEN if good else _RED, 0.6, 2)
    offline = "OFFLINE" in h.link or "OFFLINE" in h.sync
    text(f"{h.link} | {h.sync}", pad, height - bottom - 6 * s, _RED if offline else _GRAY, 0.42)
    text("1 squat  2 plank  3 pushup  a auto  r reset  q quit", pad, height - 7 * s, _WHITE, 0.45)


# --------------------------------------------------------------------------- #
# MJPEG 웹 프리뷰
# --------------------------------------------------------------------------- #

_PREVIEW_HTML = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Exercise Adventure Preview</title>
<style>
body{margin:0;background:#14171c;color:#e8eaed;font-family:system-ui,sans-serif}
main{max-width:960px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0 0 12px}
img{display:block;width:100%;background:#000}
pre{white-space:pre-wrap;font-size:14px;line-height:1.5;margin:12px 0 0}
</style></head><body><main>
<h1>Exercise Adventure Preview</h1>
<img src="/stream" alt="camera stream">
<pre id="s">-</pre>
</main><script>
const el=document.getElementById('s');
setInterval(async()=>{
  try{el.textContent=await(await fetch('/status',{cache:'no-store'})).text()}
  catch(e){el.textContent='연결 끊김'}
},1000);
</script></body></html>
"""


class _PreviewServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows의 SO_REUSEADDR은 이미 사용 중인 포트에도 bind를 허용해 버린다.
    allow_reuse_address = os.name != "nt"


class WebPreview:
    """`/` HTML, `/stream` MJPEG, `/status` 텍스트. 시청자가 있을 때만 JPEG로 인코딩한다."""

    BOUNDARY = "frame"

    def __init__(self, port: int):
        self._cond = threading.Condition()
        self._jpeg: bytes | None = None
        self._seq = 0
        self._viewers = 0
        self._closed = False
        self._status = "-"
        self._server = _PreviewServer(("0.0.0.0", port), self._make_handler())
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, name="web-preview", daemon=True).start()
        log.info("[WEB] preview on http://<this-host>:%d/ (no authentication, LAN only)", self.port)

    def publish(self, frame, status: str) -> None:
        self._status = status
        if self._viewers == 0:
            return
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if ok:
            with self._cond:
                self._jpeg = buf.tobytes()
                self._seq += 1
                self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._server.shutdown()
        self._server.server_close()

    def _frames(self):
        with self._cond:
            self._viewers += 1
            seen = self._seq  # 접속 이전의 오래된 프레임은 보내지 않는다
        try:
            while True:
                with self._cond:
                    self._cond.wait_for(lambda: self._closed or self._seq != seen)
                    if self._closed:
                        return
                    seen, jpeg = self._seq, self._jpeg
                yield jpeg
        finally:
            with self._cond:
                self._viewers -= 1

    def _make_handler(self):
        preview = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 10  # 멈춘 시청자가 스레드를 붙잡지 않도록 한다

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                try:
                    if path == "/":
                        self._reply("text/html; charset=utf-8", _PREVIEW_HTML)
                    elif path == "/status":
                        self._reply("text/plain; charset=utf-8", preview._status)
                    elif path == "/stream":
                        self._stream()
                    else:
                        self.send_error(404)
                except OSError:
                    pass  # 시청자가 페이지를 닫음

            def _reply(self, content_type: str, body: str) -> None:
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _stream(self) -> None:
                self.send_response(200)
                self.send_header(
                    "Content-Type", f"multipart/x-mixed-replace; boundary={preview.BOUNDARY}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                frames = preview._frames()
                try:
                    for jpeg in frames:
                        self.wfile.write(
                            f"--{preview.BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                            f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii") + jpeg + b"\r\n")
                finally:
                    frames.close()

            def log_message(self, *args) -> None:
                pass

        return Handler


# --------------------------------------------------------------------------- #
# 메인 루프
# --------------------------------------------------------------------------- #


class ModeController:
    """AUTO(스테이지 동기화) / MANUAL 전환과 단축키 처리."""

    def __init__(self, analyzer: PoseAnalyzer, sync: StageSync | None, settings: dict, mode: str):
        self.analyzer = analyzer
        self.sync = sync
        self._default = settings["stage_sync"]["default_exercise"]
        self._keys = {str(v).lower(): k for k, v in settings["keyboard"].items()}
        self.auto = mode == "auto"
        analyzer.set_mode(self.expected if self.auto else mode)

    @property
    def expected(self) -> str:
        return self.sync.expected_exercise if self.sync else self._default

    def apply_sync(self) -> None:
        """분석기는 메인 스레드 전용이므로 콜백 대신 매 프레임 기대 운동과 허용 각도를 확인한다.

        StageSync 콜백은 운동이 바뀔 때만 불려 같은 스테이지에서 난이도만 바뀐 경우를 놓친다.
        """
        if not self.auto:
            return
        expected = self.expected
        if expected != self.analyzer.mode:
            log.info("[MODE] AUTO -> %s", expected)
            self.analyzer.set_mode(expected)
        self._apply_tolerance((self.sync.last_status or {}) if self.sync else {})

    def _apply_tolerance(self, status: dict) -> None:
        try:
            tolerance = max(0.0, float(status["tolerance_deg"]))
        except (KeyError, TypeError, ValueError):
            return                          # 난이도를 모르는 이전 버전 트윈이면 설정값을 유지한다
        if math.isfinite(tolerance) and tolerance != self.analyzer.tolerance_deg:
            self.analyzer.set_tolerance(tolerance)
            log.info("[MODE] difficulty=%s tolerance=%g deg", status.get("difficulty"), tolerance)

    def handle_key(self, key: str) -> bool:
        """종료 키이면 False."""
        action = self._keys.get(key.lower())
        if action == "quit":
            return False
        if action in ("squat", "plank", "pushup"):
            self.auto = False
            self.analyzer.set_mode(action)
            log.info("[MODE] MANUAL %s", action)
        elif action == "auto_sync":
            self.auto = True
            log.info("[MODE] AUTO (expected %s)", self.expected)
            self.apply_sync()
        elif action == "reset":
            self.analyzer.reset()
            log.info("[MODE] reset %s", self.analyzer.mode)
        return True


def make_hud(ctl: ModeController, sender: EventSender, fps: float) -> HudState:
    an = ctl.analyzer
    angles, event = an.last_angles, an.last_event
    if ctl.sync is None:
        sync = "SYNC off"
    else:
        sync = "SYNC OK" if ctl.sync.online else "SYNC OFFLINE"
    return HudState(
        control="AUTO" if ctl.auto else "MANUAL",
        mode=an.mode,
        expected=ctl.expected,
        state=an.state,
        side=angles.side if angles else "-",
        knee=angles.knee if angles else None,
        elbow=angles.elbow if angles else None,
        body=angles.body_line if angles else None,
        count=an.count,
        hold_sec=an.hold_sec,
        score=event.score if event else None,
        feedback_code=event.feedback_code if event else "-",
        link=sender.link_status(),
        sync=sync,
        fps=fps,
    )


def _wants_window(args: argparse.Namespace, settings: dict) -> bool:
    if args.headless or not settings["camera"].get("show_window", True):
        return False
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        log.warning("[GUI] no display found; running headless")
        return False
    return True


def run(args: argparse.Namespace, settings: dict) -> int:
    cam = settings["camera"]
    window = cam["window_name"] if _wants_window(args, settings) else None
    sync = None
    if not args.no_sync and settings["stage_sync"].get("enabled", True):
        sync = StageSync(settings, mobius_host=args.mobius_host)

    cleanup = []  # 생성 역순으로 정리
    try:
        model = resolve_path(args.model or settings["paths"]["pose_model"])
        estimator = PoseEstimator(str(model), settings["pose"])
        cleanup.append(estimator.close)

        if args.video:
            # 화면도 전송도 없는 dry-run은 기다릴 이유가 없으므로 최대 속도로 처리한다.
            realtime = bool(window or args.web_preview > 0 or not args.dry_run)
            source: Any = VideoSource(args.video, realtime)
        else:
            source = CameraSource(cam["index"] if args.camera is None else args.camera, cam)
        cleanup.append(source.close)

        preview = None
        if args.web_preview > 0:
            preview = WebPreview(args.web_preview)
            cleanup.append(preview.close)

        sender = EventSender(make_client(args, settings))
        cleanup.append(sender.stop)
        sender.start()

        keys = None
        if window is None:
            keys = KeyReader()
            cleanup.append(keys.stop)
            keys.start()
        else:
            cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)
            cleanup.append(cv2.destroyAllWindows)

        ctl = ModeController(PoseAnalyzer(settings), sync, settings, args.mode)
        if sync is not None:
            cleanup.append(sync.stop)
            sync.start()

        return _loop(args, cam, ctl, estimator, source, sender, preview, window, keys)
    finally:
        for fn in reversed(cleanup):
            try:
                fn()
            except Exception:
                log.exception("[EXIT] cleanup failed")


def _loop(args, cam, ctl, estimator, source, sender, preview, window, keys) -> int:
    analyzer = ctl.analyzer
    start: float | None = None
    last_ts_ms = -1
    last_wall: float | None = None
    last_print = 0.0
    fps = 0.0

    while True:
        # --- 키 입력 ---
        if window is not None:
            code = cv2.waitKey(1) & 0xFF
            key = chr(code) if code != 0xFF else None
            if last_wall is not None and cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                return 0  # 창의 X 버튼
        else:
            key = keys.get()
        if key is not None and not ctl.handle_key(key):
            return 0
        ctl.apply_sync()

        # --- 프레임 ---
        try:
            frame, t = source.read()
        except EOFError:
            log.info("[VIDEO] end of file")
            print(status_line(make_hud(ctl, sender, fps)), flush=True)
            return 0
        if frame is None:
            continue

        # --- 추정·판정 (VIDEO 모드 timestamp는 반드시 이전보다 커야 한다) ---
        if start is None:
            start = t
        last_ts_ms = max(int((t - start) * 1000), last_ts_ms + 1)
        landmarks = estimator.detect(frame, last_ts_ms)
        h, w = frame.shape[:2]
        event = analyzer.process_landmarks(landmarks, w, h, t)
        if event is not None:
            sender.submit(event)
            log.info("[EVENT] %s %s count=%d score=%d %s", event.exercise, event.event_type,
                     event.count, event.score, event.feedback_code)

        # --- 표시 ---
        wall = time.monotonic()
        if last_wall is not None and wall > last_wall:
            inst = 1.0 / (wall - last_wall)
            fps = inst if fps == 0.0 else 0.9 * fps + 0.1 * inst
        last_wall = wall

        hud = make_hud(ctl, sender, fps)
        if window is not None or preview is not None:
            if landmarks:
                side = analyzer.last_angles.side if analyzer.last_angles else None
                draw_skeleton(frame, landmarks, side)
            if cam.get("mirror"):
                frame = cv2.flip(frame, 1)  # 글자가 뒤집히지 않도록 HUD보다 먼저
            draw_hud(frame, hud)
            if preview is not None:
                preview.publish(frame, status_line(hud))
            if window is not None:
                cv2.imshow(window, frame)
        if window is None and wall - last_print >= 1.0:
            last_print = wall
            print(status_line(hud), flush=True)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        # 콘솔 코드페이지가 표현하지 못하는 글자 때문에 중단되지 않게 한다.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        settings = load_settings(args.config)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=settings.get("logging", {}).get("level", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        return run(args, settings)
    except KeyboardInterrupt:
        return 0
    except (SourceError, OSError) as e:
        log.error("%s", e)
        if isinstance(e, FileNotFoundError):
            log.error("pose model download: %s", settings["paths"].get("pose_model_url"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
