"""인라인 SNBT 텍스트 컴포넌트와 HUD 명령 문자열 생성 (순수 함수, §11).

Spigot 26.3(1.21.5+) 문법: ``{text:"...",color:"gold",bold:true}``.
JSON 문법 ``{"text":"..."}`` 은 절대 만들지 않는다.

텍스트 인자(title, subtitle, name_comp, comp)는 ``component()`` 결과 또는
평문을 받는다. ``{`` 나 ``[`` 로 시작하지 않으면 평문으로 보고 컴포넌트로 감싼다.
"""

from __future__ import annotations

from typing import Iterable, Sequence

# rcon.escape_non_ascii 설정값. component() 계열의 기본 동작을 정한다.
_escape_default = True


def configure(escape_non_ascii: bool) -> None:
    """component() 가 비ASCII 문자를 \\u 로 이스케이프할지 정한다 (기본 True)."""
    global _escape_default
    _escape_default = bool(escape_non_ascii)


def _num(v: float) -> str:
    """지수 표기 없는 짧은 실수 표기 (184.5, 0.15, 64)."""
    s = f"{float(v):.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _pos(pos) -> str:
    return pos if isinstance(pos, str) else " ".join(_num(v) for v in pos)


# ---- SNBT ------------------------------------------------------------------
def snbt_escape(s: str, non_ascii: bool = True) -> str:
    out = []
    for ch in str(s).replace("\r\n", "\n"):
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF:
            out.append(f"\\u{code:04X}")
        elif code < 0x80 or not non_ascii:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04X}")
        else:
            out.append(f"\\U{code:08X}")
    return "".join(out)


def snbt_str(s: str, non_ascii: bool = True) -> str:
    return f'"{snbt_escape(s, non_ascii)}"'


def snbt_single_quoted(s: str) -> str:
    """큰따옴표가 많은 명령을 NBT 문자열로 넣을 때 쓰는 작은따옴표 SNBT 문자열."""
    body = snbt_escape(s).replace('\\"', '"').replace("'", "\\'")
    return f"'{body}'"


def component(text, color=None, bold=None, italic=None, extra=None) -> str:
    """키 순서 고정: text, color, bold, italic, extra. None 키는 생략한다."""
    parts = [f"text:{snbt_str(text, _escape_default)}"]
    if color is not None:
        parts.append(f"color:{snbt_str(color)}")
    if bold is not None:
        parts.append(f"bold:{'true' if bold else 'false'}")
    if italic is not None:
        parts.append(f"italic:{'true' if italic else 'false'}")
    if extra:
        parts.append(f"extra:{component_list(extra)}")
    return "{" + ",".join(parts) + "}"


def component_list(parts: Iterable[str]) -> str:
    return "[" + ",".join(parts) + "]"


def _comp(value) -> str:
    if not isinstance(value, str):
        return component_list(value)
    return value if value[:1] in ("{", "[") else component(value)


# ---- title / actionbar / chat ---------------------------------------------
def title_cmds(player, title, subtitle=None, times=(10, 50, 15)) -> list[str]:
    """반드시 times → subtitle → title 순서 (title 이 표시를 시작시킨다)."""
    cmds = [f"title {player} times {int(times[0])} {int(times[1])} {int(times[2])}"]
    if subtitle is not None:
        cmds.append(f"title {player} subtitle {_comp(subtitle)}")
    cmds.append(f"title {player} title {_comp(title)}")
    return cmds


def actionbar_cmd(player, comp) -> str:
    return f"title {player} actionbar {_comp(comp)}"


def tellraw_cmd(player, comp_or_list) -> str:
    return f"tellraw {player} {_comp(comp_or_list)}"


# ---- bossbar ---------------------------------------------------------------
def bossbar_create_cmds(bar_id, name_comp, color, style, max_v, value, player) -> list[str]:
    return [
        bossbar_remove_cmd(bar_id),
        f"bossbar add {bar_id} {_comp(name_comp)}",
        f"bossbar set {bar_id} color {color}",
        f"bossbar set {bar_id} style {style}",
        f"bossbar set {bar_id} max {max(1, round(max_v))}",
        f"bossbar set {bar_id} value {max(0, round(value))}",
        f"bossbar set {bar_id} players {player}",
        f"bossbar set {bar_id} visible true",
    ]


def bossbar_update_cmds(bar_id, name_comp=None, value=None, max_v=None, color=None) -> list[str]:
    cmds = []
    if name_comp is not None:
        cmds.append(f"bossbar set {bar_id} name {_comp(name_comp)}")
    if color is not None:
        cmds.append(f"bossbar set {bar_id} color {color}")
    if max_v is not None:
        cmds.append(f"bossbar set {bar_id} max {max(1, round(max_v))}")
    if value is not None:
        cmds.append(f"bossbar set {bar_id} value {max(0, round(value))}")
    return cmds


def bossbar_remove_cmd(bar_id) -> str:
    return f"bossbar remove {bar_id}"


# ---- 사운드 / 파티클 --------------------------------------------------------
def playsound_cmd(player, sound, source="master", volume=1.0, pitch=1.0) -> str:
    return (f"execute at {player} run playsound {sound} {source} {player} "
            f"~ ~ ~ {_num(volume)} {_num(pitch)}")


def particle_cmd(player, particle, pos="~ ~ ~", delta: Sequence[float] = (0, 0, 0),
                 speed=0.0, count=1, mode="normal") -> str:
    return (f"execute at {player} run particle {particle} {_pos(pos)} {_pos(delta)} "
            f"{_num(speed)} {int(count)} {mode}")


# ---- text_display ----------------------------------------------------------
def text_display_summon_cmd(pos, tags, comp, scale=1.0, billboard="center",
                            background=1342177280) -> str:
    tag_list = ",".join(snbt_str(t) for t in tags)
    s = f"{_num(scale)}f"
    return (
        f"summon minecraft:text_display {_pos(pos)} "
        f'{{Tags:[{tag_list}],billboard:"{billboard}",alignment:"center",line_width:240,'
        f"shadow:1b,background:{int(background)},"
        "transformation:{left_rotation:[0f,0f,0f,1f],right_rotation:[0f,0f,0f,1f],"
        f"translation:[0f,0f,0f],scale:[{s},{s},{s}]}},text:{_comp(comp)}}}"
    )


def text_display_update_cmd(tag, comp) -> str:
    return (f"data modify entity @e[type=text_display,tag={tag},limit=1] "
            f"text set value {_comp(comp)}")


# ---- 좌표 ------------------------------------------------------------------
def block_center(x, y, z) -> tuple[float, float, float]:
    """블록 좌표 → 텔레포트 좌표. y 는 그대로 둔다 (슬래브 위 84.5 등)."""
    return (x + 0.5, y, z + 0.5)
