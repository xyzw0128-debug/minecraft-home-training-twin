"""exercise_adventure_twin.device — Raspberry Pi 5 / PC 공용 자세 추정·전송 모듈.

공통 유틸리티 (architecture.md §13.1):
    load_settings(path) -> dict
    now_iso() -> str

device/와 twin/은 독립 배포를 위해 같은 유틸을 각자 구현한다(중복 허용).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Mapping

__all__ = [
    "PACKAGE_DIR",
    "PROJECT_ROOT",
    "DEFAULT_CONFIG",
    "resolve_path",
    "load_settings",
    "now_iso",
    "make_ri",
    "http_request",
]

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
DEFAULT_CONFIG = "config/settings.json"


def resolve_path(path: str | Path) -> Path:
    """상대 경로를 ① 현재 작업 디렉터리 ② 프로젝트 루트 순으로 찾는다.

    어느 쪽에도 없으면 프로젝트 루트 기준 경로를 돌려준다(오류 메시지용).
    """
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    if p.exists():
        return p.resolve()
    return PROJECT_ROOT / p


def load_settings(path: str = DEFAULT_CONFIG) -> dict:
    """settings.json(UTF-8, BOM 허용)을 읽어 dict로 반환한다."""
    p = resolve_path(path)
    if not p.is_file():
        raise FileNotFoundError(f"settings file not found: {p}")
    with open(p, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"settings root must be a JSON object: {p}")
    return data


def now_iso() -> str:
    """로컬 타임존 포함 ISO-8601 (밀리초). 예: 2026-12-16T12:15:59.123+09:00"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def make_ri(prefix: str = "eat") -> str:
    """X-M2M-RI 헤더 값: ``<prefix>-<uuid4 hex 12자리>`` (§5.6)."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def http_request(
    method: str,
    url: str,
    headers: Mapping[str, str] | None = None,
    body: str | bytes | None = None,
    timeout: float = 3.0,
) -> tuple[int, str]:
    """최소 HTTP 헬퍼. (status_code, text) 반환.

    ``requests``가 있으면 사용하고, 없으면 표준 라이브러리 urllib로 대체한다.
    연결 실패/타임아웃은 ``OSError``(ConnectionError 등)로 올린다.
    HTTP 오류 코드(4xx/5xx)는 예외가 아니라 status로 반환한다.
    """
    data = body.encode("utf-8") if isinstance(body, str) else body
    hdrs = dict(headers or {})
    try:
        import requests  # type: ignore
    except ImportError:  # pragma: no cover - requests 미설치 환경
        requests = None  # type: ignore

    if requests is not None:
        try:
            r = requests.request(method, url, headers=hdrs, data=data, timeout=timeout)
        except requests.RequestException as e:  # type: ignore[attr-defined]
            raise ConnectionError(f"{method} {url}: {e}") from e
        return r.status_code, r.content.decode("utf-8", errors="replace")

    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
