"""이벤트 전송: &Cube TAS 소켓(TasClient)과 Mobius HTTP 직접 전송(MobiusDirectClient).

두 클라이언트는 같은 인터페이스(send / flush / close / online / pending)를 가지며,
전송 실패 시 메모리 큐에 보관했다가 백오프 간격으로 순서대로 다시 보낸다 (§5.3).
"""

from __future__ import annotations

import json
import logging
import select
import socket
import threading
import time
from collections import deque
from typing import Sequence

from . import http_request, make_ri

__all__ = ["TasClient", "MobiusDirectClient", "resolve_mobius_host"]

log = logging.getLogger(__name__)

DEFAULT_BACKOFF = (1, 2, 4, 8)


def resolve_mobius_host(settings: dict, override: str | None = None) -> str:
    """Mobius 호스트: override → settings.mobius[stage_sync.host_key]."""
    if override:
        return override
    return settings["mobius"][settings["stage_sync"].get("host_key", "lan_host")]


class _Rejected(Exception):
    """다시 보내도 성공할 수 없는 응답(큐에서 제거해야 함)."""


class _Item:
    __slots__ = ("payload", "delivered")

    def __init__(self, payload: dict):
        self.payload = payload
        self.delivered = False


class _QueuedClient:
    """오프라인 큐 + 백오프 공통부. 하위 클래스는 ``_deliver``만 구현한다."""

    name = "client"

    def __init__(self, queue_max: int, backoff: Sequence[float]):
        self._queue: deque[_Item] = deque()
        self._queue_max = max(1, int(queue_max))
        self._backoff = tuple(backoff) or DEFAULT_BACKOFF
        self._lock = threading.RLock()
        self._fails = 0
        self._next_try = 0.0
        self.online = False

    @property
    def pending(self) -> int:
        return len(self._queue)

    def send(self, payload: dict) -> bool:
        """전송에 성공하면 True. 실패하면 큐에 적재하고 False."""
        with self._lock:
            self._drain()  # 밀린 이벤트를 먼저 보내 순서를 지킨다
            if len(self._queue) >= self._queue_max:
                self._queue.popleft()
                log.warning("[%s] queue full (%d): oldest event dropped", self.name, self._queue_max)
            item = _Item(payload)
            self._queue.append(item)
            self._drain()
            return item.delivered

    def flush(self, force: bool = True) -> int:
        """큐를 순서대로 전송하고 성공 건수를 반환한다.

        force=False면 백오프 대기 시간이 지나지 않았을 때 아무것도 하지 않는다.
        """
        with self._lock:
            return self._drain(force)

    def close(self) -> None:
        with self._lock:
            if self._queue:
                self._drain(force=True)
            if self._queue:
                log.warning("[%s] closed with %d undelivered event(s)", self.name, len(self._queue))
            self._disconnect()
            self.online = False

    def _drain(self, force: bool = False) -> int:
        if not force and time.monotonic() < self._next_try:
            return 0
        sent = 0
        while self._queue:
            item = self._queue[0]
            try:
                self._deliver(item.payload)
            except _Rejected as e:
                log.error("[%s] event rejected and dropped: %s", self.name, e)
                self._queue.popleft()
                continue
            except OSError as e:
                self._on_failure(e)
                break
            self._queue.popleft()
            item.delivered = True
            sent += 1
            self._on_success()
        return sent

    def _on_success(self) -> None:
        if not self.online:
            log.info("[%s] online", self.name)
        self.online = True
        self._fails = 0
        self._next_try = 0.0

    def _on_failure(self, error: Exception) -> None:
        delay = self._backoff[min(self._fails, len(self._backoff) - 1)]
        self._fails += 1
        self._next_try = time.monotonic() + delay
        self.online = False
        self._disconnect()
        log.warning(
            "[%s] send failed (%s); retry in %ss, %d queued",
            self.name, error, delay, len(self._queue),
        )

    def _deliver(self, payload: dict) -> None:
        raise NotImplementedError

    def _disconnect(self) -> None:
        pass


class TasClient(_QueuedClient):
    """&Cube thyme TAS(TCP 3105)로 ``JSON + "<EOF>"`` 프레임을 보낸다."""

    name = "TAS"
    EOF = "<EOF>"

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 3105,
        ctname: str = "exercise",
        con_mode: str = "dict",
        ensure_ascii: bool = True,
        queue_max: int = 100,
        backoff: Sequence[float] = DEFAULT_BACKOFF,
        connect_timeout: float = 3.0,
    ):
        super().__init__(queue_max, backoff)
        if con_mode not in ("dict", "string"):
            raise ValueError(f"con_mode must be 'dict' or 'string': {con_mode!r}")
        self.host = host
        self.port = int(port)
        self.ctname = ctname
        self.con_mode = con_mode
        self.ensure_ascii = ensure_ascii
        self.connect_timeout = float(connect_timeout)
        self._sock: socket.socket | None = None

    @classmethod
    def from_settings(cls, settings: dict) -> "TasClient":
        c = settings["tas"]
        return cls(
            host=c["host"],
            port=c["port"],
            ctname=c["ctname"],
            con_mode=c["con_mode"],
            ensure_ascii=c["ensure_ascii"],
            queue_max=c["queue_max"],
            backoff=c["reconnect_backoff_sec"],
            connect_timeout=c["connect_timeout_sec"],
        )

    @staticmethod
    def encode_frame(
        ctname: str, payload: dict, con_mode: str = "dict", ensure_ascii: bool = True
    ) -> bytes:
        con = json.dumps(payload, ensure_ascii=ensure_ascii) if con_mode == "string" else payload
        text = json.dumps({"ctname": ctname, "con": con}, ensure_ascii=ensure_ascii)
        return (text + TasClient.EOF).encode("utf-8")

    def _deliver(self, payload: dict) -> None:
        frame = self.encode_frame(self.ctname, payload, self.con_mode, self.ensure_ascii)
        if self._sock is not None and not self._drain_incoming(self._sock):
            self._disconnect()
        if self._sock is None:
            self._sock = socket.create_connection((self.host, self.port), self.connect_timeout)
        self._sock.sendall(frame)

    @staticmethod
    def _drain_incoming(sock: socket.socket) -> bool:
        """서버가 보낸 응답을 비운다. 연결이 끊겨 있으면 False.

        끊긴 소켓에 대한 첫 sendall은 성공한 것처럼 보여 이벤트가 유실되므로,
        보내기 전에 상대의 종료 여부를 확인한다.
        """
        try:
            while select.select([sock], [], [], 0)[0]:
                if not sock.recv(4096):
                    return False
        except (OSError, ValueError):
            return False
        return True

    def _disconnect(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None


class MobiusDirectClient(_QueuedClient):
    """&Cube 없이 Mobius HTTP로 CIN을 직접 생성한다 (노트북/단독 테스트용)."""

    name = "MOBIUS"

    def __init__(self, settings: dict, mobius_host: str | None = None):
        tas = settings["tas"]
        super().__init__(tas["queue_max"], tas["reconnect_backoff_sec"])
        m = settings["mobius"]
        self.base_url = f"http://{resolve_mobius_host(settings, mobius_host)}:{m['http_port']}"
        self.url = self.base_url + m["paths"]["exercise"]
        self._m = m

    def _post(self, path: str, content_type: str, body: dict) -> tuple[int, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": content_type,
            "X-M2M-RI": make_ri(self._m["ri_prefix"]),
            "X-M2M-Origin": self._m["origin"],
        }
        timeout = self._m["request_timeout_sec"]
        return http_request("POST", self.base_url + path, headers, json.dumps(body), timeout)

    def _create_cin(self, payload: dict) -> tuple[int, str]:
        m = self._m
        return self._post(m["paths"]["exercise"], m["content_types"]["cin"], {"m2m:cin": {"con": payload}})

    def _deliver(self, payload: dict) -> None:
        status, text = self._create_cin(payload)
        if status == 404:
            self._ensure_container()
            status, text = self._create_cin(payload)
        if status in (200, 201):
            return
        detail = f"HTTP {status} {text[:200]}"
        if 400 <= status < 500 and status not in (404, 408, 429):
            raise _Rejected(detail)
        raise ConnectionError(detail)

    def _ensure_container(self) -> None:
        """exercise 컨테이너를 만든다(409=이미 존재). AE가 없으면 AE부터 만든다."""
        m = self._m
        cnt = {"m2m:cnt": {"rn": m["containers"]["exercise"]}}
        status, text = self._post(m["paths"]["ae"], m["content_types"]["container"], cnt)
        if status == 404:
            # 평소에는 &Cube가 AE를 등록하지만, 단독 테스트에서는 없을 수 있다.
            ae = {"m2m:ae": {"rn": m["ae_name"], "api": "exercise_twin", "rr": True}}
            ae_type = "application/vnd.onem2m-res+json; ty=2"
            status, text = self._post(f"/{m['cse_base']}", ae_type, ae)
            if status in (200, 201, 409):
                log.info("[MOBIUS] AE %s ready", m["ae_name"])
                status, text = self._post(m["paths"]["ae"], m["content_types"]["container"], cnt)
        if status in (200, 201, 409):
            log.info("[MOBIUS] container %s ready", m["paths"]["exercise"])
        else:
            raise ConnectionError(f"cannot create container: HTTP {status} {text[:200]}")
