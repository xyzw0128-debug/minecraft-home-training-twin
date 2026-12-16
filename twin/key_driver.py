"""마인크래프트 창에 실제 키 입력을 보내는 Win32 드라이버 (표준 ctypes 만 사용).

Windows 가 아니면 포커스 확인은 항상 False, 키 전송은 항상 실패로 끝난다.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import sys
import threading
import time

log = logging.getLogger("twin.keys")

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

# 하드웨어 스캔코드라서 한/영 상태나 키보드 레이아웃의 영향을 받지 않는다.
SCAN_CODES = {"w": 0x11, "s": 0x1F, "a": 0x1E, "d": 0x20, "space": 0x39}

_ULONG_PTR = ctypes.c_size_t


# ---- Win32 INPUT (64비트에서 sizeof == 40 이 아니면 SendInput 이 거부한다) ----------
# c_long 은 OS 마다 크기가 다르므로 LONG/DWORD/WORD 를 고정 폭 타입으로 적는다.
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_int32), ("dy", ctypes.c_int32),
                ("mouseData", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32), ("dwExtraInfo", _ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16),
                ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32),
                ("dwExtraInfo", _ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_uint16),
                ("wParamH", ctypes.c_uint16)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


def _load_user32():
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # HWND 는 64비트 포인터이므로 타입을 지정하지 않으면 잘릴 수 있다.
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = ctypes.c_uint
    return user32


_user32 = _load_user32()


# ---- 창 포커스 --------------------------------------------------------------------
def get_foreground_title() -> str:
    """맨 앞 창의 제목. 창이 없거나 Windows 가 아니면 빈 문자열."""
    if _user32 is None:
        return ""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return ""
    size = _user32.GetWindowTextLengthW(hwnd) + 1
    buf = ctypes.create_unicode_buffer(size)
    _user32.GetWindowTextW(hwnd, buf, size)
    return buf.value


def title_matches(title: str, include: str = "minecraft", exclude: str = "launcher") -> bool:
    """대소문자 구분 없이 include 가 있고 exclude 는 없는 제목인지 본다."""
    text = title.lower()
    return include.lower() in text and not (exclude and exclude.lower() in text)


def is_minecraft_focused(include: str = "minecraft", exclude: str = "launcher") -> bool:
    return sys.platform == "win32" and title_matches(get_foreground_title(), include, exclude)


# ---- 키 입력 ----------------------------------------------------------------------
class KeyDriver:
    """누른 키를 기억해 두었다가 어떤 종료 경로에서도 모두 뗀다."""

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or {}
        self.include = cfg.get("window_title_include", "minecraft")
        self.exclude = cfg.get("window_title_exclude", "launcher")
        self.held_keys: set[str] = set()
        self._lock = threading.RLock()
        self._closed = False
        atexit.register(self.close)

    def is_minecraft_focused(self) -> bool:
        return is_minecraft_focused(self.include, self.exclude)

    def key_down(self, key: str) -> bool:
        """키를 누른 채로 둔다. 이미 눌려 있으면 다시 보내지 않는다."""
        self._check(key)
        with self._lock:
            if self._closed:
                return False
            if key in self.held_keys:
                return True
            # 전송 도중 예외가 나도 release_all 이 떼도록 먼저 기록한다.
            self.held_keys.add(key)
            if self._send(key, up=False):
                return True
            self.held_keys.discard(key)
            log.warning("키 누름 전송 실패: %s", key)
            return False

    def key_up(self, key: str) -> bool:
        """누르고 있던 키를 뗀다. 실패하면 held_keys 에 남겨 다음 release_all 이 재시도한다."""
        self._check(key)
        with self._lock:
            if key not in self.held_keys:
                return True
            if self._send(key, up=True):
                self.held_keys.discard(key)
                return True
            log.warning("키 해제 전송 실패: %s", key)
            return False

    def tap(self, key: str, duration: float = 0.12) -> bool:
        try:
            pressed = self.key_down(key)
            if pressed:
                time.sleep(duration)
        finally:
            released = self.key_up(key)
        return pressed and released

    def release_all(self) -> None:
        """누르고 있는 키를 모두 뗀다. finally 와 atexit 에서 쓰므로 예외를 던지지 않는다."""
        with self._lock:
            for key in list(self.held_keys):
                try:
                    self.key_up(key)
                except Exception:
                    log.exception("키 해제 실패: %s", key)

    def close(self) -> None:
        """모두 떼고 이후의 누름을 막는다 (종료 중에 데몬 스레드가 다시 누르지 못하게)."""
        with self._lock:
            self._closed = True
            self.release_all()

    def __enter__(self) -> "KeyDriver":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release_all()

    @staticmethod
    def _check(key: str) -> None:
        if key not in SCAN_CODES:
            raise ValueError(f"unsupported key: {key!r}")

    def _send(self, key: str, up: bool) -> bool:
        if _user32 is None:
            return False
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
        event = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wScan=SCAN_CODES[key], dwFlags=flags))
        return _user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) == 1


class MockKeyDriver:
    """테스트용 드라이버. OS 에 아무것도 보내지 않고 events 에 (동작, 키) 만 쌓는다."""

    def __init__(self, focused: bool = True):
        self.focused = focused
        self.held_keys: set[str] = set()
        self.events: list[tuple[str, str | None]] = []

    def is_minecraft_focused(self) -> bool:
        return self.focused

    def key_down(self, key: str) -> bool:
        if key not in self.held_keys:
            self.held_keys.add(key)
            self.events.append(("down", key))
        return True

    def key_up(self, key: str) -> bool:
        if key in self.held_keys:
            self.held_keys.discard(key)
            self.events.append(("up", key))
        return True

    def tap(self, key: str, duration: float = 0.12) -> bool:
        self.events.append(("tap", key))
        return True

    def release_all(self) -> None:
        self.held_keys.clear()
        self.events.append(("release_all", None))

    def __enter__(self) -> "MockKeyDriver":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release_all()
