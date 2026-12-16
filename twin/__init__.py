"""PC 측 마인크래프트 디지털 트윈 컨트롤러 패키지."""

from __future__ import annotations

import json
from datetime import datetime

__all__ = ["load_settings", "now_iso"]


def load_settings(path: str) -> dict:
    """UTF-8(BOM 허용) settings.json 을 읽는다."""
    with open(path, "r", encoding="utf-8-sig") as fp:
        return json.load(fp)


def now_iso() -> str:
    """로컬 타임존이 포함된 ISO-8601 시각 (밀리초)."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")
