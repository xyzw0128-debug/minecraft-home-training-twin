"""Source RCON 클라이언트 (표준 라이브러리만 사용, architecture.md §12.1)."""

from __future__ import annotations

import logging
import os
import socket
import struct
import threading
import time
from typing import Iterable

log = logging.getLogger("twin.rcon")

TYPE_RESPONSE = 0
TYPE_COMMAND = 2          # 클라이언트 → 서버 명령
TYPE_AUTH_RESPONSE = 2    # 서버 → 클라이언트 로그인 응답 (값이 같다)
TYPE_LOGIN = 3

PASSWORD_ENV = "FIT_RCON_PASSWORD"

# 서버는 4096자 단위로 응답을 나눠 보낸다. 본문이 이보다 짧으면 마지막 패킷이다.
_FRAGMENT_SIZE = 4096
_MAX_PACKET = 1 << 20
_FOLLOWUP_TIMEOUT = 0.3


class RconError(Exception):
    """연결/프로토콜 오류."""


class RconAuthError(RconError):
    """비밀번호 불일치."""


class RconCommandError(RconError):
    """서버가 명령 오류를 응답했다. 연결은 정상이다."""

    def __init__(self, command: str, response: str):
        super().__init__(f"{response.strip()!r} <- {command[:160]}")
        self.command = command
        self.response = response


def resolve_password(settings: dict) -> str:
    """환경변수 FIT_RCON_PASSWORD 최우선, 없으면 settings.rcon.password."""
    return os.environ.get(PASSWORD_ENV) or settings["rcon"]["password"]


def encode_packet(req_id: int, ptype: int, body: str) -> bytes:
    payload = body.encode("utf-8")
    return struct.pack("<iii", len(payload) + 10, req_id, ptype) + payload + b"\x00\x00"


def decode_packet(data: bytes) -> tuple[int, int, str]:
    """length 필드를 포함한 완전한 패킷 1개 → (request_id, type, body)."""
    if len(data) < 14:
        raise RconError(f"packet too short: {len(data)} bytes")
    length, req_id, ptype = struct.unpack_from("<iii", data)
    if length < 10 or len(data) < length + 4:
        raise RconError(f"bad packet length: {length} (have {len(data) - 4})")
    return req_id, ptype, data[12:4 + length - 2].decode("utf-8", errors="replace")


def _escape_non_ascii(cmd: str) -> str:
    """snbt_hud 를 거치지 않은 비ASCII 문자도 SNBT \\u 이스케이프로 바꾼다."""
    if cmd.isascii():
        return cmd
    return "".join(
        c if ord(c) < 0x80 else (f"\\u{ord(c):04X}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08X}")
        for c in cmd
    )


class RconClient:
    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0,
                 error_markers: Iterable[str] = (), benign_markers: Iterable[str] = (),
                 escape_non_ascii: bool = True, max_command_bytes: int = 1400,
                 dry_run: bool = False, reconnect_attempts: int = 5,
                 reconnect_backoff: float = 1.0, log_commands: bool = False):
        self.host = host
        self.port = int(port)
        self.password = password
        self.timeout = float(timeout)
        self.error_markers = tuple(error_markers)
        self.benign_markers = tuple(benign_markers)
        self.escape_non_ascii = escape_non_ascii
        self.max_command_bytes = int(max_command_bytes)
        self.dry_run = dry_run
        self.reconnect_attempts = max(1, int(reconnect_attempts))
        self.reconnect_backoff = float(reconnect_backoff)
        self.log_commands = log_commands
        self.sent: list[str] = []          # dry_run 에서만 기록한다
        self._sock: socket.socket | None = None
        self._req_id = 0
        self._lock = threading.RLock()     # 워커·보스바 타이머·메인 루프가 공유

    @classmethod
    def from_settings(cls, settings: dict, dry_run: bool = False) -> "RconClient":
        rc, mc = settings["rcon"], settings["minecraft"]
        return cls(
            rc["host"], rc["port"], resolve_password(settings), rc["timeout_sec"],
            # Brigadier 구문 오류는 항상 이 꼬리표를 남기므로 설정의 마커에 더해 잡는다.
            error_markers=[*mc["error_markers"], "<--[HERE]"],
            benign_markers=mc["benign_markers"],
            escape_non_ascii=rc["escape_non_ascii"],
            max_command_bytes=rc["max_command_bytes"], dry_run=dry_run,
            reconnect_attempts=rc["reconnect_attempts"],
            reconnect_backoff=rc["reconnect_backoff_sec"],
            log_commands=settings.get("logging", {}).get("log_rcon_commands", False),
        )

    # ---- 연결 -------------------------------------------------------------
    def connect(self) -> None:
        """접속 + 로그인 1회 시도."""
        if self.dry_run:
            return
        with self._lock:
            self.close()
            try:
                self._sock = socket.create_connection((self.host, self.port), self.timeout)
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._login()
            except RconError:
                self.close()
                raise
            except OSError as exc:
                self.close()
                raise RconError(f"RCON {self.host}:{self.port} 접속 실패: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            sock, self._sock = self._sock, None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def _login(self) -> None:
        req_id = self._next_id()
        self._sock.sendall(encode_packet(req_id, TYPE_LOGIN, self.password))
        rid, ptype, _ = self._read_packet()
        if rid == req_id and ptype == TYPE_RESPONSE:
            # Source 계열 서버는 로그인 응답 전에 빈 RESPONSE_VALUE 를 먼저 보낼 수 있다.
            follow = self._read_followup()
            if follow is not None:
                rid, ptype, _ = follow
        if rid == -1:
            raise RconAuthError(
                f"RCON 인증 실패: 환경변수 {PASSWORD_ENV} 와 server.properties 의 "
                "rcon.password 가 같은지 확인하세요")
        if rid != req_id:
            raise RconError(f"unexpected login response id {rid} (expected {req_id})")

    def _reconnect(self) -> None:
        for attempt in range(1, self.reconnect_attempts + 1):
            try:
                self.connect()
                log.info("RCON 재연결 성공 (%d회차)", attempt)
                return
            except RconAuthError:
                raise
            except RconError as exc:
                log.warning("RCON 재연결 실패 %d/%d: %s", attempt, self.reconnect_attempts, exc)
                if attempt < self.reconnect_attempts:
                    time.sleep(self.reconnect_backoff)
        raise RconError(f"RCON 재연결 {self.reconnect_attempts}회 실패")

    # ---- 패킷 I/O ----------------------------------------------------------
    def _next_id(self) -> int:
        self._req_id = self._req_id % 0x7FFFFFFE + 1
        return self._req_id

    def _recv_exact(self, size: int) -> bytes:
        """TCP 는 패킷 경계를 보장하지 않으므로 size 바이트가 찰 때까지 읽는다."""
        buf = bytearray()
        while len(buf) < size:
            chunk = self._sock.recv(size - len(buf))
            if not chunk:
                raise ConnectionError("RCON 서버가 연결을 닫았습니다")
            buf += chunk
        return bytes(buf)

    def _read_packet(self) -> tuple[int, int, str]:
        head = self._recv_exact(4)
        (length,) = struct.unpack("<i", head)
        if not 10 <= length <= _MAX_PACKET:
            raise ConnectionError(f"잘못된 RCON 패킷 길이: {length}")
        return decode_packet(head + self._recv_exact(length))

    def _read_followup(self) -> tuple[int, int, str] | None:
        """뒤따르는 패킷이 짧은 시간 안에 시작되면 읽고, 없으면 None."""
        self._sock.settimeout(min(_FOLLOWUP_TIMEOUT, self.timeout))
        try:
            first = self._sock.recv(1)
        except socket.timeout:
            return None
        finally:
            self._sock.settimeout(self.timeout)
        if not first:
            raise ConnectionError("RCON 서버가 연결을 닫았습니다")
        head = first + self._recv_exact(3)
        (length,) = struct.unpack("<i", head)
        if not 10 <= length <= _MAX_PACKET:
            raise ConnectionError(f"잘못된 RCON 패킷 길이: {length}")
        return decode_packet(head + self._recv_exact(length))

    def _exchange(self, cmd: str) -> str:
        if self._sock is None:
            raise ConnectionError("RCON 미연결")
        req_id = self._next_id()
        # 마인크래프트 서버는 read() 1회 = 패킷 1개로 가정한다. 응답을 받기 전에
        # 다음 패킷을 이어 보내면(파이프라이닝) 서버가 연결을 끊으므로 하지 않는다.
        self._sock.sendall(encode_packet(req_id, TYPE_COMMAND, cmd))
        while True:
            rid, _, body = self._read_packet()
            if rid == req_id:
                break
            if rid == -1:
                raise RconAuthError("RCON 세션이 인증되지 않았습니다")
        parts = [body]
        while len(parts[-1]) >= _FRAGMENT_SIZE:
            more = self._read_followup()
            if more is None:
                break
            if more[0] == req_id:
                parts.append(more[2])
        return "".join(parts)

    # ---- 명령 --------------------------------------------------------------
    def command(self, cmd: str) -> str:
        """명령 1개를 보내고 응답 문자열을 돌려준다 (오류 응답 검사는 check)."""
        if self.escape_non_ascii:
            cmd = _escape_non_ascii(cmd)
        size = len(cmd.encode("utf-8"))
        if size > self.max_command_bytes:
            raise ValueError(f"RCON 명령이 너무 깁니다: {size} > {self.max_command_bytes} "
                             f"bytes: {cmd[:120]}...")
        with self._lock:
            if self.dry_run:
                self.sent.append(cmd)
                if self.log_commands:
                    log.info("[DRY] %s", cmd)
                return ""
            try:
                resp = self._exchange(cmd)
            except OSError as exc:        # ConnectionError, socket.timeout 포함
                log.warning("RCON 통신 오류, 재연결 시도: %s", exc)
                self._reconnect()
                try:
                    resp = self._exchange(cmd)
                except OSError as exc2:
                    self.close()
                    raise RconError(f"RCON 재전송 실패: {exc2}") from exc2
        if self.log_commands:
            log.info("[RCON] %s -> %s", cmd, resp.strip())
        return resp

    def find_error(self, response: str) -> bool:
        if any(m in response for m in self.benign_markers):
            return False
        return any(m in response for m in self.error_markers)

    def check(self, cmd: str) -> str:
        resp = self.command(cmd)
        if self.find_error(resp):
            raise RconCommandError(cmd, resp)
        return resp

    def run_many(self, cmds: Iterable[str], delay: float = 0.0) -> list[str]:
        out = []
        for cmd in cmds:
            out.append(self.command(cmd))
            if delay > 0 and not self.dry_run:
                time.sleep(delay)
        return out
