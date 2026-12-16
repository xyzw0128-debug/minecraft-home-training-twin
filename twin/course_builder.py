"""코스 건설·세그먼트·보물 창고 명령 생성과 실행 (§9, settings.course).

내부에서는 설계 좌표(origin_design 기준)의 연산 ``(from, to, block)`` 목록을 만들고,
명령 문자열로 바꿀 때만 ``origin - origin_design`` 을 더한다. 팔레트 해시와 안개
규칙도 설계 좌표로 계산하므로 코스를 옮겨도 모양이 같다.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from itertools import product
from typing import Callable, Iterable

from . import snbt_hud as hud
from .motion_controller import Waypoint
from .rcon_client import RconCommandError

log = logging.getLogger("twin.course")

AIR = "minecraft:air"
NOT_LOADED = "That position is not loaded"
_CHUNK_WAIT_SEC = 60.0
_STACK = 64
_CHEST_SLOTS = 27
_PLAZA_HEADROOM = 8              # 이 높이 안이면 광장에 서 있는 것으로 본다

EXERCISE_KO = {"squat": "스쿼트", "plank": "플랭크", "pushup": "푸시업"}

Pos = tuple[int, int, int]
Box = tuple[Pos, Pos]
Op = tuple[Pos, Pos, str]


def _box(region: dict) -> Box:
    return tuple(region["from"]), tuple(region["to"])


def _parse_rule(rule: str) -> Callable[[int, int, int], bool]:
    """설정의 "(3*x+z)%7==0" 형태 규칙을 eval 없이 해석한다."""
    m = re.fullmatch(r"\(?([^()%]+)\)?%(\d+)==(\d+)", rule.replace(" ", ""))
    if not m:
        raise ValueError(f"unsupported rule: {rule!r}")
    coef = {"x": 0, "y": 0, "z": 0}
    for term in m.group(1).split("+"):
        t = re.fullmatch(r"(?:(\d+)\*)?([xyz])", term)
        if not t:
            raise ValueError(f"unsupported rule term: {term!r} in {rule!r}")
        coef[t.group(2)] += int(t.group(1) or 1)
    mod, rem = int(m.group(2)), int(m.group(3))
    return lambda x, y, z: (coef["x"] * x + coef["y"] * y + coef["z"] * z) % mod == rem


class CourseBuilder:
    def __init__(self, rcon, settings: dict):
        self.rcon = rcon
        self.player = settings["player"]["name"]
        self.mc = settings["minecraft"]
        self.course = settings["course"]
        self.game = settings["game"]
        self.sounds = settings["sounds"]
        self.particles = settings["particles"]
        self.shift = tuple(
            o - d for o, d in zip(self.course["origin"], self.course["origin_design"]))
        self.max_blocks = int(self.course["fill_max_blocks"])
        self.root_tag = self.course["entity_tag_root"]
        self.errors: list[str] = []      # 마지막 빌드에서 실패한 명령

    # ======================================================================
    # 순수 도우미
    # ======================================================================
    @staticmethod
    def palette_pick(x, y, z, palette: list) -> str:
        """같은 좌표는 항상 같은 블록을 돌려준다 (§9.5)."""
        h = (((x * 73856093) ^ (y * 19349663) ^ (z * 83492791)) & 0x7FFFFFFF) % 100
        acc = 0
        for block, weight in palette:
            acc += weight
            if h < acc:
                return block
        return palette[-1][0]

    @staticmethod
    def split_fill(frm, to, max_blocks=32768) -> list[tuple]:
        """부피가 max_blocks 이하가 될 때까지 가장 긴 축을 반으로 나눈다."""
        lo = tuple(min(a, b) for a, b in zip(frm, to))
        hi = tuple(max(a, b) for a, b in zip(frm, to))
        size = [h - l + 1 for l, h in zip(lo, hi)]
        if size[0] * size[1] * size[2] <= max(1, max_blocks):
            return [(lo, hi)]
        axis = size.index(max(size))
        mid = lo[axis] + size[axis] // 2
        left_hi = tuple(mid - 1 if i == axis else v for i, v in enumerate(hi))
        right_lo = tuple(mid if i == axis else v for i, v in enumerate(lo))
        split = CourseBuilder.split_fill
        return split(lo, left_hi, max_blocks) + split(right_lo, hi, max_blocks)

    def _shifted(self, pos) -> tuple:
        return tuple(v + s for v, s in zip(pos, self.shift))

    def _xyz(self, pos) -> str:
        return " ".join(str(v) for v in self._shifted(pos))

    def _set(self, pos, block: str) -> str:
        return f"setblock {self._xyz(pos)} {block}"

    def _op_cmds(self, ops: Iterable[Op]) -> list[str]:
        cmds = []
        for frm, to, block in ops:
            for lo, hi in self.split_fill(frm, to, self.max_blocks):
                cmds.append(self._set(lo, block) if lo == hi
                            else f"fill {self._xyz(lo)} {self._xyz(hi)} {block}")
        return cmds

    @staticmethod
    def _single(pos, block: str) -> Op:
        return tuple(pos), tuple(pos), block

    def _post_ops(self, pos, block: str, height: int, lantern: str) -> list[Op]:
        x, y, z = pos
        return [((x, y, z), (x, y + height - 1, z), block),
                self._single((x, y + height, z), lantern)]

    @staticmethod
    def _texture_ops(frm, to, pick: Callable[[int, int, int], str]) -> list[Op]:
        """좌표별 블록을 적은 명령으로 칠한다.

        가장 많은 블록으로 전체를 채우고 나머지만 긴 축 방향 연속 구간으로 덮는다.
        칸마다 setblock 한 결과와 같다.
        """
        ranges = [range(a, b + 1) for a, b in zip(frm, to)]
        cells = {p: pick(*p) for p in product(*ranges)}
        base = Counter(cells.values()).most_common(1)[0][0]
        ops: list[Op] = [(tuple(frm), tuple(to), base)]
        axis = max(range(3), key=lambda i: len(ranges[i]))
        others = [i for i in range(3) if i != axis]

        def at(v, fixed) -> Pos:
            pos = [0, 0, 0]
            pos[axis], pos[others[0]], pos[others[1]] = v, *fixed
            return tuple(pos)

        for fixed in product(*(ranges[i] for i in others)):
            start = ranges[axis][0]
            for v in ranges[axis]:
                block = cells[at(v, fixed)]
                if cells.get(at(v + 1, fixed)) == block:
                    continue                      # 구간이 이어진다
                if block != base:
                    ops.append((at(start, fixed), at(v, fixed), block))
                start = v + 1
        return ops

    def _palette_ops(self, region: dict) -> list[Op]:
        palettes = self.course["palettes"]
        main, band = palettes[region["palette"]], region.get("base_band")

        def pick(x, y, z):
            pal = palettes[band["palette"]] if band and y <= band["y_max"] else main
            return self.palette_pick(x, y, z, pal)

        return self._texture_ops(*_box(region), pick)

    @staticmethod
    def _clip_ops(ops: Iterable[Op], box: Box) -> list[Op]:
        out = []
        for frm, to, block in ops:
            lo = tuple(max(a, b) for a, b in zip(frm, box[0]))
            hi = tuple(min(a, b) for a, b in zip(to, box[1]))
            if all(l <= h for l, h in zip(lo, hi)):
                out.append((lo, hi, block))
        return out

    def _display_cmd(self, d: dict) -> str:
        comp = hud.component(d["text"], d.get("color"), True if d.get("bold") else None)
        return hud.text_display_summon_cmd(
            self._shifted(d["pos"]), [self.root_tag, d["tag"]], comp, d.get("scale", 1.0))

    def _refresh_displays(self, displays: Iterable[dict]) -> None:
        """표지판을 지우고 다시 소환한다. 대상이 없을 때의 오류 응답은 정상이다."""
        displays = list(displays)
        for tag in dict.fromkeys(d["tag"] for d in displays):
            self.rcon.command(f"kill @e[tag={tag}]")
        self._run([self._display_cmd(d) for d in displays])

    # ======================================================================
    # 구역별 정적 연산 (건설 순서 그대로)
    # ======================================================================
    def _terrain_ops(self) -> list[Op]:
        t = self.course["terrain"]
        return [(*_box(t[k]), t[k]["block"]) for k in ("clear", "foundation", "surface")]

    def _net_ops(self) -> list[Op]:
        return [(*_box(n), n["block"]) for n in self.course["safety_nets"]]

    def _plaza_ops(self) -> list[Op]:
        p = self.course["plaza"]
        ops = self._palette_ops(p["floor"])
        ops.append((*_box(p["walkway"]), p["walkway"]["block"]))
        ops.append(self._single(p["center_block"]["pos"], p["center_block"]["block"]))

        moss = p["moss_carpet"]
        (x0, _, z0), (x1, _, z1) = _box(p["floor"])
        hashed = [["moss", moss["chance_pct"]], ["", 100]]
        for x, z in product(range(x0, x1 + 1), range(z0, z1 + 1)):
            if moss["exclude_z"][0] <= z <= moss["exclude_z"][1]:
                continue
            if self.palette_pick(x, moss["y"], z, hashed) == "moss":
                ops.append(self._single((x, moss["y"], z), moss["block"]))

        for post in p["corner_lantern_posts"]:
            ops += self._post_ops(post, p["post_block"], p["post_height"], p["post_lantern"])
        gate = p["gate"]
        for region in [*gate["pillars"], gate["lintel"]]:
            ops.append((*_box(region), gate["block"]))
        for part in [*gate["arch_stairs"], gate["keystone"]]:
            ops.append(self._single(part["pos"], part["block"]))
        ops += [self._single(pos, p["post_lantern"]) for pos in gate["top_lanterns"]]
        return ops

    def _cliff_ops(self) -> list[Op]:
        hl, c = self.course["highland"], self.course["cliff"]
        ops: list[Op] = [(*_box(hl), hl["base_block"])]
        for face in c["texture_faces"]:
            ops += self._palette_ops(face)
        for v in c["vine_curtains"]:
            ops.append(((v["x"], v["top_y"] - v["length"] + 1, v["z"]),
                        (v["x"], v["top_y"], v["z"]), c["blocks"]["vine_side"]))
        for h in c["hanging_lanterns"]:
            ops.append(self._single(h["slab"], c["overhang_slab"]))
            ops.append(self._single(h["lantern"], c["hanging_lantern_block"]))
        return ops

    def _valley_ops(self) -> list[Op]:
        v = self.course["valley"]
        gorge = _box(v["gorge"])
        ops: list[Op] = [(*gorge, AIR)]
        ops += self._palette_ops(v["floor"])
        for face in v["wall_faces"]:
            ops += self._palette_ops(face)
        # 굴착이 낙하 방지망을 지웠으므로 협곡 안의 망을 다시 깐다.
        ops += self._clip_ops(self._net_ops(), gorge)
        (x0, _, z0), (x1, _, z1) = gorge
        for mist in v["mist"]:
            rule, y = _parse_rule(mist["rule"]), mist["y"]
            ops += [self._single((x, y, z), mist["block"])
                    for x, z in product(range(x0, x1 + 1), range(z0, z1 + 1)) if rule(x, y, z)]
        sl = v["floor_soul_lanterns"]
        ops += [self._single((x, sl["y"], z), sl["block"]) for x, z in product(sl["x"], sl["z"])]
        for ab in v["abutments"]:
            ops.append((tuple(ab["deck"][0]), tuple(ab["deck"][1]), v["blocks"]["deck"]))
            ops += [self._single(pos, v["blocks"]["rail"]) for pos in ab["rails"]]
        return ops

    def _wall_ops(self) -> list[Op]:
        fb, w = self.course["far_bank"], self.course["wall"]
        ops = self._palette_ops(fb["top"]) + self._palette_ops(fb["approach_path"])
        ops += self._palette_ops(w["body"])
        (x0, _, z0), (x1, _, z1) = _box(w["body"])
        cr = w["crenel"]
        rule = _parse_rule(cr["rule"])
        ops += [((x0, cr["y"], z), (x1, cr["y"], z), cr["block"])
                for z in range(z0, z1 + 1) if rule(x0, cr["y"], z)]
        for tower in w["towers"]:
            ops += self._palette_ops(tower)
        mer = w["tower_merlons"]
        ops += [self._single((x, mer["y"], z), mer["block"]) for x, z in mer["positions"]]
        ps = w["passage"]
        ops.append((*self._passage_box(), ps["initial_block"]))
        ops.append(self._single(w["keystone"]["pos"], w["keystone"]["block"]))
        slits = w["arrow_slits"]
        ops += [self._single(pos, slits["block"]) for pos in slits["positions"]]
        gp = w["gate_posts"]
        for pos in gp["positions"]:
            ops += self._post_ops(pos, gp["block"], gp["height"], gp["lantern"])
        return ops

    def _passage_box(self) -> Box:
        ps = self.course["wall"]["passage"]
        return ((ps["x"][0], ps["y"][0], ps["z"][0]), (ps["x"][1], ps["y"][1], ps["z"][1]))

    def _vault_ops(self) -> list[Op]:
        v = self.course["vault"]
        ops: list[Op] = [(*_box(v["shell"]), v["shell"]["block"]), (*_box(v["interior"]), AIR)]
        checker = v["floor"]["checker"]
        ops += self._texture_ops(*_box(v["floor"]), lambda x, y, z: checker[(x + z) % 2])
        pil = v["pilasters"]
        ops += [((x, pil["y"][0], z), (x, pil["y"][1], z), pil["block"])
                for x, z in product(pil["x"], pil["z"])]
        ops.append((*_box(v["skylight"]), v["skylight"]["block"]))
        ent = v["entrance"]
        ops.append((*_box(ent["opening"]), AIR))
        for part in [*ent["arch_stairs"], ent["keystone"]]:
            ops.append(self._single(part["pos"], part["block"]))
        ops += [self._single(pos, "minecraft:gold_block") for pos in v["gold_accents"]]
        for slot in v["slots"].values():
            stand = slot.get("base") or slot.get("pedestal")
            if stand:
                ops.append((*_box(stand), stand["block"]))
        ops += [self._single(c["pos"], c["block"]) for c in v["chests"].values()]
        ops += [self._single(pos, self.course["cliff"]["hanging_lantern_block"])
                for pos in v["hanging_lanterns"]]
        return ops

    def _static_ops(self) -> list[Op]:
        return (self._terrain_ops() + self._net_ops() + self._plaza_ops() + self._cliff_ops()
                + self._valley_ops() + self._wall_ops() + self._vault_ops())

    def _vault_entity_cmds(self) -> list[str]:
        v = self.course["vault"]
        cmds = [
            f"summon minecraft:item_frame {self._xyz(f['pos'])} "
            f'{{Facing:{f["facing"]}b,Fixed:1b,Invulnerable:1b,'
            f'Tags:["{self.root_tag}","eat_frame"],Item:{{id:"{f["item"]}",count:1}}}}'
            for f in v["item_frames"]]
        cmds += [self._display_cmd(d) for d in v["labels"]]
        cd = v["counter_display"]
        cmds.append(hud.text_display_summon_cmd(
            self._shifted(cd["pos"]), [self.root_tag, cd["tag"]], self._counter_comp({}),
            cd["scale"]))
        return cmds

    # ======================================================================
    # 실행
    # ======================================================================
    def _run(self, cmds: Iterable[str]) -> None:
        """오류 응답은 기록하고 계속한다. 연결 오류(RconError)는 호출자로 올린다."""
        for cmd in cmds:
            try:
                try:
                    self.rcon.check(cmd)
                except RconCommandError as exc:
                    if NOT_LOADED not in exc.response:
                        raise
                    self.forceload()
                    self.rcon.check(cmd)
            except RconCommandError as exc:
                self.errors.append(str(exc))
                log.warning("명령 실패: %s", exc)

    def _forceload_cmd(self) -> str:
        fl = self.course["forceload"]
        dx, _, dz = self.shift
        (x0, z0), (x1, z1) = fl["from_xz"], fl["to_xz"]
        return f"forceload add {x0 + dx} {z0 + dz} {x1 + dx} {z1 + dz}"

    def forceload(self) -> None:
        """코스 청크를 고정하고 실제로 로드될 때까지 기다린다."""
        self.rcon.command(self._forceload_cmd())
        fl = self.course["forceload"]
        dx, _, dz = self.shift
        y = self.course["origin"][1]
        xs = range((fl["from_xz"][0] + dx) >> 4, ((fl["to_xz"][0] + dx) >> 4) + 1)
        zs = range((fl["from_xz"][1] + dz) >> 4, ((fl["to_xz"][1] + dz) >> 4) + 1)
        pending = list(product(xs, zs))
        deadline = time.monotonic() + _CHUNK_WAIT_SEC
        while True:
            pending = [(cx, cz) for cx, cz in pending if "failed" in self.rcon.command(
                f"execute if loaded {cx * 16 + 8} {y} {cz * 16 + 8}").lower()]
            if not pending:
                return
            if time.monotonic() > deadline:
                log.warning("청크 %d개가 %.0f초 안에 로드되지 않음", len(pending), _CHUNK_WAIT_SEC)
                return
            time.sleep(0.5)

    def init_world_cmds(self) -> list[str]:
        """init_commands → extra_init_commands → forceload. spawnpoint 는 원점 이동을 반영."""
        cmds = []
        for cmd in [*self.mc["init_commands"], *self.mc["extra_init_commands"]]:
            m = re.fullmatch(r"(spawnpoint \S+) (-?\d+) (-?\d+) (-?\d+)", cmd)
            if m and any(self.shift):
                cmd = f"{m.group(1)} {self._xyz([int(v) for v in m.groups()[1:]])}"
            cmds.append(cmd)
        return cmds + [self._forceload_cmd()]

    def init_world(self) -> None:
        *cmds, _ = self.init_world_cmds()
        self._run_init(cmds)
        self.forceload()

    def init_player(self) -> None:
        """재접속한 플레이어에게 플레이어 대상 초기화 명령만 다시 적용한다."""
        name = re.compile(rf"\b{re.escape(self.player)}\b")
        self._run_init(c for c in self.init_world_cmds() if name.search(c))

    def _run_init(self, cmds: Iterable[str]) -> None:
        fallbacks = self.mc["gamerule_fallbacks"]
        for cmd in cmds:
            try:
                self.rcon.check(cmd)
                continue
            except RconCommandError as exc:
                error = exc
            parts = cmd.split()
            if parts[0] == "gamerule" and parts[1] in fallbacks:
                retry = " ".join(["gamerule", fallbacks[parts[1]], *parts[2:]])
                try:
                    self.rcon.check(retry)
                    log.info("gamerule 대체 이름 사용: %s", retry)
                    continue
                except RconCommandError as exc:
                    error = exc
            log.warning("초기화 명령 실패: %s", error)

    def _cleanup_entities(self) -> None:
        # 대상이 없으면 "No entity was found" 가 오므로 check 를 쓰지 않는다.
        self.rcon.command(f"kill @e[tag={self.root_tag}]")

    def _kill_dropped_items(self) -> None:
        lo, hi = self.course["bounds"]["min"], self.course["bounds"]["max"]
        x, y, z = self._shifted(lo)
        dx, dy, dz = (h - l for l, h in zip(lo, hi))
        self.rcon.command(f"kill @e[type=item,x={x},y={y},z={z},dx={dx},dy={dy},dz={dz}]")

    def prepare_terrain(self) -> None:
        self._run(self._op_cmds(self._terrain_ops()))

    def build_safety_nets(self) -> None:
        self._run(self._op_cmds(self._net_ops()))

    def build_plaza(self) -> None:
        self._run(self._op_cmds(self._plaza_ops()))
        self._run([self._display_cmd(d) for d in self.course["plaza"]["displays"]])

    def build_cliff(self) -> None:
        self._run(self._op_cmds(self._cliff_ops()))
        self._run([self._display_cmd(self.course["cliff"]["sign"])])

    def build_valley(self) -> None:
        self._run(self._op_cmds(self._valley_ops()))
        self._run([self._display_cmd(self.course["valley"]["sign"])])

    def build_wall(self) -> None:
        self._run(self._op_cmds(self._wall_ops()))
        self._run([self._display_cmd(self.course["wall"]["sign"])])

    def build_vault(self) -> None:
        self._run(self._op_cmds(self._vault_ops()))
        self._run(self._vault_entity_cmds())

    def build_all(self, reset: bool = True) -> None:
        """전체 건설. reset=False 면 지형을 비우지 않고 구조물만 덧짓는다.

        표지판은 매번 새로 소환하므로 기존 eat 엔티티는 두 경우 모두 지운다.
        """
        started = time.monotonic()
        self.errors.clear()
        self.forceload()
        self._cleanup_entities()
        steps = [self.build_safety_nets, self.build_plaza, self.build_control_panel,
                 self.build_cliff, self.build_valley, self.build_wall, self.build_vault,
                 self.build_vault_retry_button]
        if reset:
            steps.insert(0, self.prepare_terrain)
        for step in steps:
            log.info("[BUILD] %s", step.__name__)
            step()
        self._kill_dropped_items()
        log.info("[BUILD] done: %.1f초, 실패 명령 %d개", time.monotonic() - started,
                 len(self.errors))

    # ---- 진행분만 되돌리기 ---------------------------------------------------
    def is_built(self) -> bool:
        """광장 문양·창고 쐐기돌·카운터가 모두 있으면 이미 건설된 월드로 본다."""
        center = self.course["plaza"]["center_block"]
        key = self.course["vault"]["entrance"]["keystone"]
        tag = self.course["vault"]["counter_display"]["tag"]
        resp = self.rcon.command(
            f"execute if block {self._xyz(center['pos'])} {center['block']} "
            f"if block {self._xyz(key['pos'])} {key['block']} "
            f"if entity @e[type=text_display,tag={tag}]")
        return "passed" in resp.lower()

    def _dynamic_boxes(self) -> list[Box]:
        """플레이 중 바뀌는 영역: 절벽 회랑, 다리, 벽 통로, 적재 슬롯·상자."""
        c, v = self.course["cliff"], self.course["valley"]
        seg, (z0, z1) = c["segment"], c["corridor_z"]
        boxes = [((seg["x0"], seg["floor0"], z0),
                  (seg["x0"] + seg["dx"] * seg["count"] - 1, c["summit_feet_y"] + 1, z1))]
        seg, (z0, z1) = v["segment"], v["rail_z"]
        boxes.append(((seg["x0"], v["beam_y"] - 1, z0),
                      (seg["x0"] + seg["dx"] * seg["count"] - 1, v["deck_y"] + 2, z1)))
        boxes.append(self._passage_box())
        vault = self.course["vault"]
        top = vault["interior"]["to"][1]
        for slot in vault["slots"].values():
            x, y, z = slot["origin"]
            span = slot["per_row"] - 1
            boxes.append(((x, y, z), (x + span, top, z) if slot["axis"] == "x"
                          else (x, top, z + span)))
        boxes += [(tuple(ch["pos"]), tuple(ch["pos"])) for ch in vault["chests"].values()]
        return boxes

    def reset_progress(self) -> None:
        """이미 지어진 코스에서 플레이로 바뀐 영역만 처음 상태로 되돌린다."""
        self.errors.clear()
        self.forceload()
        static = self._static_ops()
        for box in self._dynamic_boxes():
            self._run(self._op_cmds(self._clip_ops(static, box)))
        self._run([self.treasure_counter_cmd({})])
        # 제어판이 없던 시절에 지은 코스도 전체 재건설 없이 최신 안내판·버튼을 갖게 한다.
        self._refresh_displays([*self.course["plaza"]["displays"],
                                *(self.course[k]["sign"] for k in ("cliff", "valley", "wall"))])
        self.build_control_panel()
        self.build_vault_retry_button()
        self._kill_dropped_items()
        log.info("[BUILD] done: 진행 영역 초기화, 실패 명령 %d개", len(self.errors))

    # ======================================================================
    # 커맨드 블록 제어판 / 다시 도전 버튼
    # ======================================================================
    def _panel_command(self, button: dict) -> str:
        cp = self.course["control_panel"]
        if "command" in button:
            return button["command"]
        return (f"data modify storage {cp['storage']} {cp['key']} "
                f"set value {hud.snbt_str(button['action'])}")

    def _button_cmds(self, button: dict) -> list[str]:
        """받침 + 커맨드 블록(+ 체인) + 버튼.

        버튼을 먼저 치워야 눌린 상태로 다시 설치될 때 명령이 한 번 더 실행되지 않고,
        마지막에 붙여야 지지 블록이 없어 떨어지지 않는다.
        """
        cp = self.course["control_panel"]
        nbt = f"{{Command:{hud.snbt_single_quoted(self._panel_command(button))}}}"
        cmds = [self._set(button["button"]["pos"], AIR),
                self._set(button["base"]["pos"], button["base"]["block"]),
                self._set(button["command_pos"], cp["command_block"] + nbt)]
        chain = button.get("chain")
        if chain:
            nbt = f"{{auto:1b,Command:{hud.snbt_single_quoted(chain['command'])}}}"
            cmds.append(self._set(chain["pos"], cp["chain_block"] + nbt))
        return cmds + [self._set(button["button"]["pos"], button["button"]["block"])]

    def control_panel_cmds(self) -> list[str]:
        """시작 광장 제어판의 블록 명령 (빈 자리 정리 → 기둥 → 버튼 4개)."""
        cp = self.course["control_panel"]
        p = cp["pillars"]
        ops: list[Op] = []
        if cp.get("clear_box"):            # 배치가 다르던 예전 제어판의 기둥·버튼까지 지운다
            ops.append((*_box(cp["clear_box"]), AIR))
        for pos in p["positions"]:
            ops += self._post_ops(pos, p["block"], p["height"], p["lantern"])
        return self._op_cmds(ops) + [c for b in cp["buttons"] for c in self._button_cmds(b)]

    def vault_retry_cmds(self) -> list[str]:
        return self._button_cmds(self.course["control_panel"]["retry"])

    def build_control_panel(self) -> None:
        """제어판을 (다시) 설치한다. 난이도 표시는 기본 난이도로 시작한다."""
        cp, game = self.course["control_panel"], self.game
        self._run(self.control_panel_cmds())
        self._refresh_displays(b["label"] for b in cp["buttons"])
        d = cp["difficulty_display"]
        self.rcon.command(f"kill @e[tag={d['tag']}]")
        comp = self._difficulty_comp(game["difficulties"][game["default_difficulty"]])
        self._run([hud.text_display_summon_cmd(
            self._shifted(d["pos"]), [self.root_tag, d["tag"]], comp, d["scale"])])

    def build_vault_retry_button(self) -> None:
        self._run(self.vault_retry_cmds())
        self._refresh_displays([self.course["control_panel"]["retry"]["label"]])

    def goals_text(self, difficulty_cfg: dict) -> str:
        """"스쿼트 5회 · 플랭크 24초 · 푸시업 5회"."""
        stages = self.game["stages"]
        return " · ".join(
            f"{EXERCISE_KO[stages[name]['exercise']]} {goal:g}"
            f"{'초' if stages[name]['unit'] == 'sec' else '회'}"
            for name, goal in difficulty_cfg["goals"].items())

    def _difficulty_comp(self, difficulty_cfg: dict) -> str:
        return hud.component(f"현재 난이도: {difficulty_cfg['label_ko']}", "yellow", True, extra=[
            hud.component(f"\n{self.goals_text(difficulty_cfg)}", "white", False)])

    def difficulty_display_cmd(self, difficulty_cfg: dict) -> str:
        """제어판 위 난이도 표시를 바꾸는 명령."""
        return hud.text_display_update_cmd(
            self.course["control_panel"]["difficulty_display"]["tag"],
            self._difficulty_comp(difficulty_cfg))

    def in_plaza(self, pos) -> bool:
        """월드 좌표 pos 가 시작 광장(게이트 앞뒤 포함) 안인가."""
        (x0, y, z0), (x1, _, z1) = (self._shifted(p) for p in _box(self.course["plaza"]["floor"]))
        return (x0 <= pos[0] <= x1 + 1 and y <= pos[1] <= y + _PLAZA_HEADROOM
                and z0 <= pos[2] <= z1 + 1)

    # ======================================================================
    # 1단계 절벽
    # ======================================================================
    def _cliff_base(self, k: int) -> tuple[int, int]:
        s = self.course["cliff"]["segment"]
        if not 0 <= k < s["count"]:
            raise ValueError(f"cliff segment out of range: {k}")
        return s["x0"] + s["dx"] * k, s["floor0"] + s["dy"] * k

    def cliff_segment_cmds(self, k: int) -> list[str]:
        """스쿼트 1회분 계단 구간 (k = 0..4). 지지 블록이 먼저 놓이도록 설정 순서를 지킨다."""
        c = self.course["cliff"]
        xs, f = self._cliff_base(k)
        ops: list[Op] = []
        for op in c["segment_ops"]:
            x = xs + op["dx"]
            if op["op"] == "carve":
                y0 = f + op["dy_from"]
                if y0 <= c["summit_top_y"]:
                    ops.append(((x, y0, op["z"][0]), (x, c["summit_top_y"], op["z"][1]), AIR))
            elif op["op"] == "fill":
                y = f + op["dy"]
                ops.append(((x, y, op["z"][0]), (x, y, op["z"][1]), c["blocks"][op["block"]]))
            else:
                ops += [self._single((x, f + op["dy"], z), c["blocks"][op["block"]])
                        for z in op["z_list"]]
        return self._op_cmds(ops)

    def cliff_segment_fx_cmds(self, k: int) -> list[str]:
        """열마다 돌 놓는 소리와 초록 파티클."""
        xs, f = self._cliff_base(k)
        cmds = []
        for i in range(self.course["cliff"]["segment"]["dx"]):
            pos = hud.block_center(*self._shifted((xs + i, f + i + 1, self.course["center_z"])))
            cmds.append(hud.particle_cmd(self.player, self.particles["build"], pos,
                                         (0.3, 0.4, 0.8), 0.02, 6, "force"))
            cmds.append(hud.playsound_cmd(self.player, self.sounds["build_stone"], "block",
                                          0.8, 0.9 + 0.1 * i))
        return cmds

    def cliff_segment_path(self, k: int) -> list[Waypoint]:
        """월드 블록 좌표 경로. 첫 원소(kind="start")는 구간 시작 위치다."""
        xs, f = self._cliff_base(k)
        return [
            Waypoint(*self._shifted((xs + w["dx"], f + w["dy"], self.course["center_z"])),
                     kind=w["kind"], pitch=w["pitch"], hop_height=w.get("hop_height", 0.0))
            for w in self.course["cliff"]["segment_waypoints"]]

    # ======================================================================
    # 2단계 계곡
    # ======================================================================
    def _bridge_x(self, i: int) -> tuple[int, int]:
        s = self.course["valley"]["segment"]
        if not 1 <= i <= s["count"]:
            raise ValueError(f"bridge segment out of range: {i}")
        a = s["x0"] + s["dx"] * (i - 1)
        return a, a + s["dx"] - 1

    def bridge_segment_cmds(self, i: int) -> list[str]:
        """플랭크 tick 1회분 다리 2칸 (i = 1..12)."""
        v = self.course["valley"]
        blocks, beam, deck, rails = v["blocks"], v["beam_y"], v["deck_y"], v["rail_z"]
        a, b = self._bridge_x(i)
        ops: list[Op] = [((a, beam, z), (b, beam, z), blocks["beam"]) for z in rails]
        ops.append(((a, deck, v["path_z"][0]), (b, deck, v["path_z"][1]), blocks["deck"]))
        ops += [((a, deck, z), (b, deck, z), blocks["rail"]) for z in rails]
        if i % v["lantern_every"] == 0:
            for z in rails:
                ops += [self._single((b, deck + 1, z), blocks["post"]),
                        self._single((b, deck + 2, z), blocks["post_lantern"]),
                        self._single((b, beam - 1, z), blocks["under_lantern"])]
        return self._op_cmds(ops)

    def bridge_segment_fx_cmds(self, i: int) -> list[str]:
        x, y, z = self._shifted((self._bridge_x(i)[1], self.course["valley"]["feet_y"],
                                 self.course["center_z"]))
        return [
            hud.particle_cmd(self.player, self.particles["bridge_build"], (x, y, z + 0.5),
                             (0.8, 0.1, 1.2), 0.05, 20, "force"),
            hud.playsound_cmd(self.player, self.sounds["build_wood"], "block", 1.0, 0.9)]

    def bridge_segment_target(self, i: int) -> Waypoint:
        v = self.course["valley"]
        return Waypoint(*self._shifted((self._bridge_x(i)[1], v["feet_y"],
                                        self.course["center_z"])),
                        kind="bridge", pitch=v["pitch"])

    # ======================================================================
    # 3단계 돌벽
    # ======================================================================
    def _wall_stage(self, rep: int) -> dict:
        for stage in self.course["wall"]["rep_stages"]:
            if stage["rep"] == rep:
                return stage
        raise ValueError(f"wall rep out of range: {rep}")

    def wall_rep_cmds(self, rep: int) -> list[str]:
        """푸시업 1회분 파괴·균열 + 파편/사운드 (rep = 1..5).

        setblock destroy 모드는 아이템을 떨어뜨리므로 air 로 바꾸고 파티클을 따로 낸다.
        """
        w, st = self.course["wall"], self._wall_stage(rep)
        y0, y1 = w["passage"]["y"]
        cmds = [self._set((x, y, z), AIR) for x, z in st["break"] for y in range(y0, y1 + 1)]
        cmds += self._op_cmds([((x, y0, z), (x, y1, z), w["crack_block"]) for x, z in st["crack"]])
        for x, z in st["break"]:
            cx, cy, cz = self._shifted((x + 0.5, (y0 + y1 + 1) / 2, z + 0.5))
            cmds.append(hud.particle_cmd(self.player, self.particles["wall_debris"],
                                         (cx, cy, cz), (0.3, 0.6, 0.3), 0.15, 40, "force"))
        cmds.append(hud.playsound_cmd(self.player, self.sounds["wall_break"], "block", 1.0, 0.9))
        if st["crack"]:
            cmds.append(hud.playsound_cmd(self.player, self.sounds["wall_crack"], "block",
                                          0.8, 0.8))
        return cmds

    def wall_rep_target(self, rep: int) -> Waypoint:
        return Waypoint(*self._shifted((self._wall_stage(rep)["advance_x"],
                                        self.course["wall"]["passage"]["y"][0],
                                        self.course["center_z"])))

    # ======================================================================
    # 이동 경로
    # ======================================================================
    def waypoint_path(self, name: str) -> list[Waypoint]:
        """settings.course.waypoints 의 점 또는 점 목록 → 월드 블록 좌표 경로."""
        pts = self.course["waypoints"][name]
        if not isinstance(pts[0], (list, tuple)):
            pts = [pts]
        return [Waypoint(*self._shifted(p)) for p in pts]

    # ======================================================================
    # 보물 창고
    # ======================================================================
    def vault_add_cmds(self, kind: str, index: int, total: int) -> list[str]:
        """kind 슬롯 index(0부터)에 블록을 쌓고 상자 내용물을 total 개로 맞춘다."""
        v = self.course["vault"]
        slot, chest = v["slots"][kind], v["chests"][kind]
        ox, oy, oz = slot["origin"]
        row, col = divmod(index, slot["per_row"])
        pos = (ox + col, oy + row, oz) if slot["axis"] == "x" else (ox, oy + row, oz + col)
        cmds = []
        if pos[1] <= v["interior"]["to"][1]:       # 천장까지 찼으면 상자만 갱신
            cmds.append(self._set(pos, slot["block"]))
        for i, done in enumerate(range(0, min(total, _STACK * _CHEST_SLOTS), _STACK)):
            cmds.append(f"item replace block {self._xyz(chest['pos'])} container.{i} "
                        f"with {chest['item']} {min(_STACK, total - done)}")
        return cmds

    @staticmethod
    def _counter_comp(rewards: dict) -> str:
        return hud.component("보물 창고\n", "gold", True, extra=[
            hud.component(f"석탄 {rewards.get('coal', 0)}  ", "dark_gray"),
            hud.component(f"철 {rewards.get('iron', 0)}  ", "white"),
            hud.component(f"다이아 {rewards.get('diamond', 0)}", "aqua")])

    def treasure_counter_cmd(self, rewards: dict) -> str:
        return hud.text_display_update_cmd(
            self.course["vault"]["counter_display"]["tag"], self._counter_comp(rewards))

    def fireworks_cmds(self) -> list[str]:
        v = self.course["vault"]
        colors = v["firework_colors"]
        cmds = []
        for i, pos in enumerate(v["fireworks"]):
            main = ",".join(str(colors[(i + j) % len(colors)]) for j in range(min(2, len(colors))))
            cmds.append(
                f"summon minecraft:firework_rocket {self._xyz(pos)} {{LifeTime:30,FireworksItem:"
                '{id:"minecraft:firework_rocket",count:1,components:{"minecraft:fireworks":'
                f'{{flight_duration:1b,explosions:[{{shape:"large_ball",colors:[I;{main}],'
                "fade_colors:[I;16777215],has_trail:true,has_twinkle:true}]}}}}")
        return cmds
