"""/exercise_status/la 폴링 → 현재 스테이지의 기대 운동 동기화 (architecture.md §6.11)."""

from __future__ import annotations

import json
import logging
import threading
from typing import Callable

from . import http_request, make_ri
from .tas_client import resolve_mobius_host

__all__ = ["parse_con", "StageSync"]

log = logging.getLogger(__name__)

_EXERCISES = ("squat", "plank", "pushup", "none")


def parse_con(con, max_depth: int = 2) -> dict:
    """dict, JSON 문자열, 이중 직렬화 문자열, bytes를 모두 dict로 변환한다 (§5.8)."""
    for _ in range(max_depth + 1):
        if isinstance(con, dict):
            return con
        if isinstance(con, (bytes, bytearray)):
            con = con.decode("utf-8", errors="replace")
        if not isinstance(con, str) or not con.strip():
            break
        try:
            con = json.loads(con)
        except json.JSONDecodeError as e:
            raise ValueError(f"con is not valid JSON: {e}") from e
    raise ValueError(f"unsupported con: {type(con).__name__}")


class StageSync(threading.Thread):
    """상태 컨테이너를 주기적으로 읽는 데몬 스레드.

    ``on_change(expected, status)``는 **이 스레드에서** 호출된다.
    오류나 404일 때는 마지막 값을 유지한다.
    """

    def __init__(
        self,
        settings: dict,
        on_change: Callable[[str, dict], None] | None = None,
        mobius_host: str | None = None,
    ):
        super().__init__(name="stage-sync", daemon=True)
        s, m = settings["stage_sync"], settings["mobius"]
        self.url = f"http://{resolve_mobius_host(settings, mobius_host)}:{m['http_port']}{s['path']}"
        self._origin = m["origin"]
        self._ri_prefix = m["ri_prefix"]
        self._interval = float(s["poll_interval_sec"])
        self._timeout = float(s["timeout_sec"])
        self._stage_map: dict[str, str] = s["stage_to_exercise"]
        self._on_change = on_change
        self._lock = threading.Lock()
        self._expected: str = s["default_exercise"]
        self._last_status: dict | None = None
        self._online = False
        self._last_problem: str | None = None
        self._stop_event = threading.Event()

    @property
    def expected_exercise(self) -> str:
        with self._lock:
            return self._expected

    @property
    def last_status(self) -> dict | None:
        with self._lock:
            return self._last_status

    @property
    def online(self) -> bool:
        """마지막 폴링에서 Mobius가 응답했는지(404 포함)."""
        with self._lock:
            return self._online

    def run(self) -> None:
        log.info("[SYNC] polling %s every %.1fs", self.url, self._interval)
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception:  # 폴링 스레드는 어떤 응답에도 죽지 않아야 한다
                log.exception("[SYNC] unexpected error")
            self._stop_event.wait(self._interval)

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(self._timeout + 1.0)

    def poll_once(self) -> None:
        """한 번 조회해 상태를 갱신한다."""
        headers = {
            "Accept": "application/json",
            "X-M2M-RI": make_ri(self._ri_prefix),
            "X-M2M-Origin": self._origin,
        }
        try:
            code, text = http_request("GET", self.url, headers, timeout=self._timeout)
        except OSError as e:
            self._report(False, f"Mobius unreachable: {e}")
            return
        if code == 404:
            self._report(True, "no status yet (404)")
            return
        if code != 200:
            self._report(True, f"HTTP {code}")
            return
        try:
            status = parse_con(parse_con(text)["m2m:cin"]["con"])
            expected = self._expected_from(status)
        except (ValueError, KeyError, TypeError) as e:
            self._report(True, f"bad status: {e!r}")
            return
        self._report(True, None)

        with self._lock:
            changed = expected != self._expected
            self._expected = expected
            self._last_status = status
        if changed:
            log.info("[SYNC] stage=%s expected=%s", status.get("stage"), expected)
            if self._on_change is not None:
                self._on_change(expected, status)

    def _expected_from(self, status: dict) -> str:
        stage = status.get("stage")
        expected = self._stage_map.get(stage, status.get("expected_exercise"))
        if expected not in _EXERCISES:
            raise ValueError(f"unknown stage {stage!r}")
        return expected

    def _report(self, online: bool, problem: str | None) -> None:
        """같은 문제가 매초 로그에 쌓이지 않도록 종류가 바뀔 때만 기록한다."""
        kind = problem.split(":", 1)[0] if problem else None
        with self._lock:
            self._online = online
            changed = kind != self._last_problem
            self._last_problem = kind
        if changed:
            if problem:
                log.warning("[SYNC] %s; keeping '%s'", problem, self.expected_exercise)
            else:
                log.info("[SYNC] status OK")
