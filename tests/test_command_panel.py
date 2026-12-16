"""커맨드 블록 제어판·난이도·다시 도전 테스트. 마인크래프트·Mobius·카메라 불필요."""

from __future__ import annotations

import copy
import itertools
import re
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from device.exercise_device import ModeController
from device.pose_analyzer import FrameAngles, PoseAnalyzer
from tests import test_key_motion as km
from twin import load_settings
from twin.course_builder import CourseBuilder
from twin.game_engine import GameEngine
from twin.key_driver import MockKeyDriver
from twin.mobius_twin import CommandPanelPoller, EffectExecutor, TwinApp, demo_payloads
from twin.motion_controller import MotionController, Waypoint
from twin.rcon_client import RconClient, RconError

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = load_settings(str(ROOT / "config" / "settings.json"))
PLAYER = SETTINGS["player"]["name"]
SPAWN_TP = f"tp {PLAYER} 107.500 64.000 100.500 -90.0 0.0"
GET, REMOVE = "data get storage adventure:ui action", "data remove storage adventure:ui action"
_serial = itertools.count()


def dry_rcon():
    return RconClient.from_settings(SETTINGS, dry_run=True)


def unescape(cmd):
    return re.sub(r"\\u([0-9A-F]{4})", lambda m: chr(int(m.group(1), 16)), cmd)


def send_valid(engine, exercise, times=1):
    effects = []
    for i in range(times):
        effects += engine.handle_event({
            "exercise": exercise, "event_type": "plank_tick" if exercise == "plank" else "rep",
            "count": i, "valid": True, "score": 90, "rep_duration_sec": 2.0}, f"ri-{next(_serial)}")
    return effects


def wait_until(condition, timeout=20.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("시간 초과")
        time.sleep(0.005)


class PanelCommandTests(unittest.TestCase):
    # 커맨드 블록 x: (받침, 명령)
    BUTTONS = {
        104: ("emerald_block", 'data modify storage adventure:ui action set value "demo_full"'),
        106: ("gold_block", 'data modify storage adventure:ui action set value "reset"'),
        108: ("redstone_ore", "clear @p"),
        110: ("lapis_block", 'data modify storage adventure:ui action set value "cycle_difficulty"'),
    }

    def setUp(self):
        self.rcon = dry_rcon()
        self.builder = CourseBuilder(self.rcon, SETTINGS)

    def test_plaza_buttons(self):
        cmds = self.builder.control_panel_cmds()
        self.assertEqual(len([c for c in cmds if " minecraft:command_block" in c]), 4)
        # 예전 배치를 먼저 지우고 나서 새로 놓는다
        self.assertEqual(cmds[0], "fill 102 64 94 112 67 96 minecraft:air")
        for x, (base, command) in self.BUTTONS.items():
            with self.subTest(x=x):
                order = [cmds.index(c) for c in (
                    f"setblock {x} 65 96 minecraft:air",
                    f"setblock {x} 64 95 minecraft:{base}",
                    f"setblock {x} 65 95 minecraft:command_block[facing=north]"
                    f"{{Command:'{command}'}}",
                    f"setblock {x} 65 96 minecraft:oak_button[face=wall,facing=south]")]
                self.assertEqual(order, sorted(order))      # 버튼은 지지 블록 다음에 붙는다

    def test_pillars(self):
        cmds = self.builder.control_panel_cmds()
        for x in (103, 111):
            self.assertIn(f"fill {x} 64 95 {x} 66 95 minecraft:chiseled_stone_bricks", cmds)
            self.assertIn(f"setblock {x} 67 95 minecraft:lantern[hanging=false]", cmds)

    def test_inventory_chain_block(self):
        self.assertIn(
            "setblock 108 65 94 minecraft:chain_command_block[facing=north]{auto:1b,Command:"
            "'title @p actionbar {text:\"\\uC778\\uBCA4\\uD1A0\\uB9AC\\uB97C "
            "\\uBE44\\uC6E0\\uC2B5\\uB2C8\\uB2E4\",color:\"yellow\"}'}",
            self.builder.control_panel_cmds())

    def test_bases_do_not_power_command_blocks(self):
        """redstone_block 받침은 커맨드 블록을 항상 켜 두어 버튼이 듣지 않게 만든다."""
        cp = SETTINGS["course"]["control_panel"]
        for button in [*cp["buttons"], cp["retry"]]:
            self.assertNotIn("redstone_block", button["base"]["block"])

    def test_retry_button(self):
        self.assertEqual(self.builder.vault_retry_cmds(), [
            "setblock 184 85 102 minecraft:air",
            "setblock 184 84 103 minecraft:emerald_block",
            "setblock 184 85 103 minecraft:command_block[facing=north]"
            "{Command:'data modify storage adventure:ui action set value \"retry\"'}",
            "setblock 184 85 102 minecraft:oak_button[face=wall,facing=north]"])

    def test_displays(self):
        self.builder.build_control_panel()
        self.builder.build_vault_retry_button()
        summons = [unescape(c) for c in self.rcon.sent if c.startswith("summon ")]
        self.assertEqual(len(summons), 6)
        for pos, text in (("104.5 66.35 95.5", "시연용 실행"), ("106.5 66.35 95.5", "초기화"),
                          ("108.5 66.35 95.5", "인벤토리 제거"), ("110.5 66.35 95.5", "난이도 변경"),
                          ("107.5 67.6 95.5", "현재 난이도: 보통"),
                          ("184.5 86.35 103.2", "다시 도전\\n(클릭 시 시작 광장으로)")):
            with self.subTest(text=text):
                self.assertEqual(len([c for c in summons if f" {pos} " in c and text in c]), 1)

    @staticmethod
    def last_block_at(sent, x, y, z):
        """(x, y, z) 를 마지막으로 바꾼 명령."""
        found = ""
        for cmd in sent:
            parts = cmd.split(" ")
            if parts[0] == "setblock" and parts[1:4] == [str(x), str(y), str(z)]:
                found = cmd
            elif parts[0] == "fill":
                lo, hi = [int(v) for v in parts[1:4]], [int(v) for v in parts[4:7]]
                if all(a <= v <= b for a, v, b in zip(lo, (x, y, z), hi)):
                    found = cmd
        return found

    def test_old_layout_is_cleared(self):
        """버튼 5개(x 103~111 홀수)와 기둥(102, 112)이던 제어판의 블록이 남지 않는다."""
        kept = {x for x in self.BUTTONS} | {103, 111}
        cells = [(x, y, 95) for x in (102, 103, 105, 107, 109, 111, 112) for y in range(64, 68)]
        cells += [(x, 65, 96) for x in (103, 105, 107, 109, 111)] + [(107, 65, 94)]
        self.builder.reset_progress()
        for x, y, z in cells:
            if x in kept and z == 95:                # 새 기둥이 들어선 자리
                continue
            with self.subTest(cell=(x, y, z)):
                self.assertTrue(
                    self.last_block_at(self.rcon.sent, x, y, z).endswith(" minecraft:air"))

    def test_build_and_reset_both_install_everything(self):
        cells = [(x, 65, z) for x in self.BUTTONS for z in (95, 96)]
        cells += [(184, 85, 102), (184, 85, 103)]
        for build in (self.builder.build_all, self.builder.reset_progress):
            with self.subTest(build=build.__name__):
                self.rcon.sent.clear()
                build()
                sent = self.rcon.sent
                for cmd in self.builder.control_panel_cmds() + self.builder.vault_retry_cmds():
                    self.assertIn(cmd, sent)
                for cell in cells:                  # 설치한 뒤 다른 명령이 지우지 않는다
                    self.assertRegex(self.last_block_at(sent, *cell), "command_block|oak_button")
                for tag in ("eat_difficulty_display", "eat_retry", "eat_info"):
                    killed = max(i for i, c in enumerate(sent)
                                 if c in (f"kill @e[tag={tag}]", "kill @e[tag=eat]"))
                    self.assertEqual(len([c for c in sent[killed:] if c.startswith("summon")
                                          and f'"{tag}"' in c]), 1)
                for cmd in sent:
                    if not cmd.isascii() or len(cmd) > 1400 or "\n" in cmd:
                        self.fail(f"bad command: {cmd[:200]}")
                self.assertEqual(self.builder.errors, [])

    def test_origin_shift(self):
        settings = copy.deepcopy(SETTINGS)
        settings["course"]["origin"] = [110, 70, 80]
        moved = CourseBuilder(dry_rcon(), settings)
        cmds = moved.control_panel_cmds() + moved.vault_retry_cmds()
        for prefix in ("114 71 75 minecraft:command_block",
                       "118 71 74 minecraft:chain_command_block",
                       "114 71 76 minecraft:oak_button", "194 91 83 minecraft:command_block",
                       "194 91 82 minecraft:oak_button"):
            self.assertTrue(any(c.startswith(f"setblock {prefix}") for c in cmds), prefix)
        self.assertTrue(moved.in_plaza((117.5, 70, 80.5)))
        self.assertFalse(moved.in_plaza((107.5, 64, 100.5)))

    def test_difficulty_display_cmd(self):
        for name, label, goals in (("easy", "쉬움", "스쿼트 3회 · 플랭크 12초 · 푸시업 3회"),
                                   ("normal", "보통", "스쿼트 5회 · 플랭크 24초 · 푸시업 5회"),
                                   ("hard", "어려움", "스쿼트 10회 · 플랭크 36초 · 푸시업 10회")):
            with self.subTest(difficulty=name):
                cmd = self.builder.difficulty_display_cmd(SETTINGS["game"]["difficulties"][name])
                self.assertTrue(cmd.startswith(
                    "data modify entity @e[type=text_display,tag=eat_difficulty_display,limit=1] "
                    "text set value "))
                self.assertIn(label, unescape(cmd))
                self.assertIn(goals, unescape(cmd))

    def test_gamerule_is_configured(self):
        mc = SETTINGS["minecraft"]
        self.assertIn("gamerule commandBlockOutput false", mc["init_commands"])
        self.assertEqual(mc["gamerule_fallbacks"]["commandBlockOutput"], "command_block_output")


class DifficultyTests(unittest.TestCase):
    def setUp(self):
        self.engine = GameEngine(copy.deepcopy(SETTINGS))

    def test_every_difficulty_builds_the_whole_course(self):
        stages = SETTINGS["game"]["stages"]
        for name, goals, coal, diamond in (("easy", (3, 12, 3), 3, 1), ("normal", (5, 24, 5), 5, 2),
                                           ("hard", (10, 36, 10), 10, 3)):
            with self.subTest(difficulty=name):
                effects = self.engine.set_difficulty(name)
                self.assertEqual([e.kind for e in effects], ["transition", "status"])
                for stage, goal in zip(("cliff", "valley", "wall"), goals):
                    self.assertEqual((self.engine.stage, self.engine.goal), (stage, goal))
                    cfg = stages[stage]
                    effects = send_valid(self.engine, cfg["exercise"],
                                         int(goal / cfg.get("tick_sec", 1)))
                    steps = [(e.kind, e.data["index"]) for e in effects
                             if e.kind in ("build_segment", "move_segment")]
                    self.assertEqual(steps, [(kind, i) for i in range(1, cfg["segments"] + 1)
                                             for kind in ("build_segment", "move_segment")])
                self.assertEqual(self.engine.stage, "cleared")
                self.assertEqual(self.engine.rewards,
                                 {"coal": coal, "iron": coal, "diamond": diamond})

    def test_segments_follow_progress_ratio(self):
        for name, expected in (("easy", [1, 3, 5]), ("normal", [1, 2, 3, 4, 5]),
                               ("hard", [0, 1, 1, 2, 2, 3, 3, 4, 4, 5])):
            with self.subTest(difficulty=name):
                self.engine.set_difficulty(name)
                built, seen = 0, []
                for _ in expected:
                    built += sum(e.kind == "build_segment"
                                 for e in send_valid(self.engine, "squat"))
                    seen.append(built)
                self.assertEqual(seen, expected)

    def test_cycle_and_snapshot(self):
        snap = self.engine.snapshot()
        self.assertEqual((snap["difficulty"], snap["tolerance_deg"]), ("normal", 0.0))
        seen = []
        for _ in range(3):
            send_valid(self.engine, "squat")
            name, effects = self.engine.cycle_difficulty()
            snap = effects[-1].data
            self.assertEqual((name, snap["stage"], snap["stage_progress"]),
                             (snap["difficulty"], "cliff", 0.0))
            seen.append((name, snap["stage_goal"], snap["tolerance_deg"]))
        self.assertEqual(seen, [("hard", 10.0, 0.0), ("easy", 3.0, 10.0), ("normal", 5.0, 0.0)])

    def test_start_keeps_difficulty(self):
        self.engine.set_difficulty("hard")
        self.engine.start()
        self.assertEqual((self.engine.difficulty, self.engine.goal), ("hard", 10.0))

    def test_unknown_difficulty_is_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.set_difficulty("insane")
        self.assertEqual(self.engine.difficulty, "normal")

    def test_calibrated_tolerance_is_never_lowered(self):
        settings = copy.deepcopy(SETTINGS)
        settings["exercise"]["tolerance_deg"] = 5.0
        engine = GameEngine(settings)
        self.assertEqual(engine.tolerance_deg, 5.0)
        engine.set_difficulty("easy")
        self.assertEqual(engine.tolerance_deg, 10.0)


class ToleranceTests(unittest.TestCase):
    @staticmethod
    def squat(analyzer, knee, t0):
        """무릎을 knee 도까지 굽힌 스쿼트 1회의 판정 코드."""
        code = None
        # 복귀는 exit_confirm_frames(2)프레임 연속으로 확인되므로 편 자세를 두 번 넣는다.
        for i, angle in enumerate((170.0, 120.0, knee, 120.0, 170.0, 170.0)):
            event = analyzer.process_angles(
                FrameAngles(angle, 160.0, 170.0, 80.0, 80.0, "left", True), t0 + i * 0.5)
            code = event.feedback_code if event else code
        return code

    def test_set_tolerance_changes_judgement(self):
        analyzer = PoseAnalyzer(SETTINGS)
        self.assertEqual(self.squat(analyzer, 108.0, 0.0), "SQUAT_DEPTH")
        analyzer.set_tolerance(10)
        self.assertEqual(self.squat(analyzer, 108.0, 10.0), "OK")
        self.assertEqual({fsm.tol for fsm in analyzer._fsms.values()}, {10.0})
        analyzer.set_tolerance(0.0)
        self.assertEqual(analyzer.count, 1)              # 카운터는 유지된다
        self.assertEqual(self.squat(analyzer, 108.0, 20.0), "SQUAT_DEPTH")

    def test_set_tolerance_limits(self):
        analyzer = PoseAnalyzer(SETTINGS)
        analyzer.set_tolerance(-5)
        self.assertEqual(analyzer.tolerance_deg, 0.0)
        with self.assertRaises(ValueError):
            analyzer.set_tolerance(float("nan"))

    def test_auto_mode_follows_status_even_in_same_stage(self):
        sync = SimpleNamespace(expected_exercise="squat", last_status=None)
        ctl = ModeController(PoseAnalyzer(SETTINGS), sync, SETTINGS, "auto")
        for status, expected in ((None, 0.0), ({"tolerance_deg": 10.0}, 10.0),
                                 ({"stage": "cliff"}, 10.0), ({"tolerance_deg": "bad"}, 10.0),
                                 ({"tolerance_deg": 0.0}, 0.0)):
            with self.subTest(status=status):
                sync.last_status = status
                ctl.apply_sync()
                self.assertEqual(ctl.analyzer.tolerance_deg, expected)

    def test_manual_mode_ignores_status(self):
        sync = SimpleNamespace(expected_exercise="squat", last_status={"tolerance_deg": 10.0})
        ctl = ModeController(PoseAnalyzer(SETTINGS), sync, SETTINGS, "pushup")
        ctl.apply_sync()
        self.assertEqual(ctl.analyzer.tolerance_deg, 0.0)
        ctl.handle_key("a")
        self.assertEqual((ctl.analyzer.mode, ctl.analyzer.tolerance_deg), ("squat", 10.0))


class EntryTests(unittest.TestCase):
    """시작 시에는 광장에 머물고 첫 세그먼트가 열릴 때 걸어서 들어간다."""

    def setUp(self):
        self.rcon = dry_rcon()
        self.builder = CourseBuilder(self.rcon, SETTINGS)
        self.motion = MotionController(self.rcon, SETTINGS, MockKeyDriver())
        self.executor = EffectExecutor(SETTINGS, self.rcon, self.builder, self.motion,
                                       lambda status: None)
        self.engine = GameEngine(SETTINGS)

    def track(self):
        return [tuple(float(v) for v in c.split()[2:5]) for c in self.rcon.sent
                if c.startswith("tp ")]

    def test_start_stays_at_spawn(self):
        self.executor.execute(self.engine.start())
        self.assertEqual([c for c in self.rcon.sent if c.startswith("tp ")], [SPAWN_TP])
        self.assertEqual(self.motion.position, (107.5, 64, 100.5))
        self.assertTrue(any(c.startswith("bossbar add adventure:progress") for c in self.rcon.sent))

    def test_first_squat_walks_through_the_gate(self):
        self.executor.execute(self.engine.start())
        self.rcon.sent.clear()
        self.executor.execute(send_valid(self.engine, "squat"))
        track = self.track()
        self.assertIn((114.5, 64.0, 100.5), track)
        for a, b in zip([(107.5, 64.0, 100.5)] + track, track):
            self.assertLessEqual(b[0] - a[0], 0.26)                # 순간이동 없이 이어진다
        self.assertEqual(self.motion.position, (123.5, 68.0, 100.5))

    def test_second_squat_does_not_go_back(self):
        self.executor.execute(self.engine.start())
        self.executor.execute(send_valid(self.engine, "squat"))
        self.rcon.sent.clear()
        self.executor.execute(send_valid(self.engine, "squat"))
        self.assertGreaterEqual(min(x for x, *_ in self.track()), 123.4)

    def test_entry_uses_real_position(self):
        for pos, first_x, entry in (((103.5, 64.0, 97.5), 103.7, True),     # 제어판 앞
                                    ((116.5, 64.0, 102.5), 116.7, False),   # 게이트를 지남
                                    ((118.5, 64.0, 100.5), 119.5, False),   # 이미 절벽 앞
                                    ((-300.0, 70.0, 8.0), 107.5, True),     # 코스 밖
                                    (None, 107.7, True)):                   # 조회 실패 → checkpoint
            with self.subTest(pos=pos), \
                    mock.patch.object(self.motion, "get_player_pos", return_value=pos):
                self.motion.position = (107.5, 64.0, 100.5)
                self.rcon.sent.clear()
                self.executor._move("cliff", 1, None)
                track = self.track()
                self.assertAlmostEqual(track[0][0], first_x, delta=0.1)
                self.assertEqual((114.5, 64.0, 100.5) in track, entry)
                self.assertEqual(self.motion.position, (123.5, 68.0, 100.5))

    def test_offline_uses_checkpoint(self):
        self.motion.online = False
        with mock.patch.object(self.motion, "get_player_pos") as get:
            self.assertEqual(self.executor.player_pos(), (107.5, 64, 100.5))
            get.assert_not_called()

    def test_stage_clear_title_uses_difficulty_goal(self):
        self.engine.set_difficulty("easy")
        self.executor.execute(send_valid(self.engine, "squat", 3))
        self.assertTrue(any("플랭크 12초" in unescape(c) for c in self.rcon.sent))


class KeyWorld(km.FakeWorld):
    """EffectExecutor 가 쓰는 RCON 메서드를 더한 가짜 세계."""

    def find_error(self, _resp):
        return False


class KeyEntryTests(km.KeyMotionCase):
    def make(self, pos):
        world = KeyWorld(pos=pos, floor=km.cliff, ladder=(122, 66, 68))
        motion = self.start(world)
        builder = CourseBuilder(world, SETTINGS)
        return world, motion, EffectExecutor(SETTINGS, world, builder, motion, lambda s: None)

    def test_real_keys_walk_from_plaza_to_first_landing(self):
        # 스폰, 제어판 버튼 양 끝 앞, 게이트 기둥 바로 앞
        for pos in ((107.5, 64.0, 100.5), (103.5, 64.0, 97.5), (111.5, 64.0, 97.5),
                    (113.2, 64.0, 98.0), (111.5, 64.0, 104.0)):
            with self.subTest(pos=pos):
                world, motion, executor = self.make(pos)
                gate = []

                def watch(w, gate=gate):
                    if 114 <= w.pos[0] <= 115:
                        gate.append(w.pos[2])

                world.on_tick = watch
                executor._move("cliff", 1, None)
                self.assertEqual(world.sent("tp "), [])
                self.assertTrue(gate and all(99.3 <= z <= 101.7 for z in gate))   # 아치 폭 안
                self.assertEqual(motion.position, (123.5, 68, 100.5))
                self.assertReleased(world)

    def test_cancel_stops_in_place(self):
        for focused in (True, False):
            with self.subTest(keys=focused):
                world, motion, _ = self.make((107.5, 64.0, 100.5))
                world.keys.focused = focused
                tps_at_cancel = []

                def stop(w, motion=motion, tps=tps_at_cancel):
                    if w.pos[0] > 110 and not motion.cancel.is_set():
                        motion.cancel.set()
                        tps.append(len(w.sent("tp ")))

                world.on_tick = stop
                motion.move_path([Waypoint(119, 64, 100)])
                self.assertEqual(world.keys.held_keys, set())
                self.assertLess(world.pos[0], 112)
                self.assertLessEqual(len(world.sent("tp ")) - tps_at_cancel[0], 1)
                before = len(world.commands)
                motion.move_path([Waypoint(119, 64, 100)])          # 취소 중에는 새 이동도 없다
                self.assertEqual(len(world.commands), before)


class StorageRcon:
    """data get/remove storage 만 흉내 내는 RCON."""

    dry_run = False

    def __init__(self, value=None):
        self.value = value
        self.sent = []
        self.fail = 0

    def command(self, cmd):
        self.sent.append(cmd)
        if self.fail:
            self.fail -= 1
            raise RconError("down")
        if cmd == GET and self.value is not None:
            return f'Storage adventure:ui has the following contents: "{self.value}"'
        if cmd == REMOVE and self.value is not None:
            self.value = None
            return "Modified storage adventure:ui"
        return "Found no elements matching action"


class PollerTests(unittest.TestCase):
    def test_reads_then_clears_then_calls_back(self):
        rcon, got = StorageRcon("demo_full"), []
        poller = CommandPanelPoller(rcon, SETTINGS, lambda a: got.append((a, list(rcon.sent))))
        self.assertEqual(poller.poll_once(), "demo_full")
        self.assertEqual(got, [("demo_full", [GET, REMOVE])])
        self.assertIsNone(poller.poll_once())
        self.assertEqual(rcon.sent, [GET, REMOVE, GET])

    def test_other_replies_are_ignored(self):
        poller = CommandPanelPoller(StorageRcon(), SETTINGS, self.fail)
        for reply in ("", "Found no elements matching action", "Unknown or incomplete command",
                      "Storage adventure:ui has the following contents: 3",
                      "Storage adventure:ui has the following contents: {a:1}"):
            with self.subTest(reply=reply), \
                    mock.patch.object(poller.rcon, "command", return_value=reply) as command:
                self.assertIsNone(poller.poll_once())
                command.assert_called_once_with(GET)

    def test_dry_run_is_skipped(self):
        rcon = dry_rcon()
        poller = CommandPanelPoller(rcon, SETTINGS, self.fail)
        poller.start()
        self.assertIsNone(poller.poll_once())
        poller.stop()
        self.assertEqual(rcon.sent, [])

    def test_thread_drops_stale_click_and_survives_errors(self):
        settings = copy.deepcopy(SETTINGS)
        settings["course"]["control_panel"]["poll_interval_sec"] = 0.005
        rcon, got = StorageRcon("demo_full"), []      # 트윈이 꺼져 있을 때 눌린 버튼
        rcon.fail = 1
        poller = CommandPanelPoller(rcon, settings, got.append)
        with mock.patch.object(CommandPanelPoller, "_RETRY_SEC", 0.01), \
                self.assertLogs("twin.app", "WARNING"):
            poller.start()
            wait_until(lambda: rcon.value is None)
            rcon.value = "reset"
            wait_until(lambda: got)
            poller.stop()
        self.assertEqual(got, ["reset"])


class ActionTests(unittest.TestCase):
    """실제 워커·시연 스레드를 dry-run RCON 으로 돌린다."""

    def setUp(self):
        self.app = TwinApp(copy.deepcopy(SETTINGS), dry_rcon=True)
        self.app.motion.key_driver = MockKeyDriver()
        self.statuses = []
        self.app.http = mock.Mock()                  # 실행 중인 Mobius 에 기록하지 않는다
        self.app.http.post_status.side_effect = lambda s: self.statuses.append(s) or True
        self.worker = threading.Thread(target=self.app._worker, daemon=True)
        self.worker.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.app.stop_event.set()
        self.app._stop_demo()
        self.worker.join(5.0)
        self.assertFalse(self.worker.is_alive())

    def act(self, action):
        """액션을 보내고 워커가 끝낼 때까지 기다린 뒤, 그동안 나간 명령을 돌려준다."""
        start, done = len(self.app.rcon.sent), []
        handle = self.app._handle_action

        def wrapped(name):
            try:
                handle(name)
            finally:
                done.append(name)

        with mock.patch.object(self.app, "_handle_action", wrapped):
            self.app.submit_action(action)
            wait_until(lambda: done)
        self.assertFalse(self.app.motion.cancel.is_set())
        return [unescape(c) for c in self.app.rcon.sent[start:]]

    def slow_demo(self, interval):
        """시연 간격을 실제로 둔다 (dry-run 은 간격이 0)."""
        self.app.settings["course"]["control_panel"]["demo_interval_sec"] = interval
        self.app.dry = False

    def wait_status(self, **expected):
        wait_until(lambda: self.statuses and expected.items() <= self.statuses[-1].items())

    def squat(self, ri):
        self.app.submit({"exercise": "squat", "event_type": "rep", "valid": True, "count": 1,
                         "rep_duration_sec": 2.0}, ri)

    def assertReset(self, sent, title):
        self.assertIn(self.app.builder.vault_retry_cmds()[2], sent)     # 코스를 다시 정리했다
        self.assertTrue(any(c.startswith(f"title {PLAYER} title ") and title in c for c in sent))
        self.assertEqual((self.app.engine.stage, self.app.engine.progress), ("cliff", 0.0))
        self.assertIn(("release_all", None), self.app.motion.key_driver.events)

    def test_reset(self):
        self.squat("a")
        self.wait_status(stage_progress=1.0)
        sent = self.act("reset")
        self.assertReset(sent, "초기화 완료")
        self.assertIn(SPAWN_TP, sent)
        self.assertEqual(self.app.motion.position, (107.5, 64, 100.5))
        self.assertNotIn(f"clear {PLAYER}", sent)
        self.assertEqual((self.statuses[-1]["stage"], self.statuses[-1]["stage_progress"]),
                         ("cliff", 0.0))

    def test_cycle_difficulty(self):
        for name, label, goal, tolerance in (("hard", "어려움", 10.0, 0.0),
                                             ("easy", "쉬움", 3.0, 10.0),
                                             ("normal", "보통", 5.0, 0.0)):
            with self.subTest(difficulty=name):
                sent = self.act("cycle_difficulty")
                self.assertReset(sent, f"난이도: {label}")
                self.assertTrue(any("tag=eat_difficulty_display" in c and label in c
                                    for c in sent if c.startswith("data modify entity")))
                self.assertIn(f"bossbar set adventure:progress max {goal:g}", sent)
                self.assertTrue(any("playsound" in c for c in sent))
                self.assertNotIn(SPAWN_TP, sent)            # 제어판 앞에서 옮기지 않는다
                status = self.statuses[-1]
                self.assertEqual((status["difficulty"], status["stage_goal"],
                                  status["tolerance_deg"]), (name, goal, tolerance))

    def test_cycle_from_course_returns_to_plaza(self):
        self.app.motion.position = (145.5, 84.5, 100.5)
        self.assertIn(SPAWN_TP, self.act("cycle_difficulty"))

    def test_retry_keeps_difficulty_and_clears_inventory(self):
        self.act("cycle_difficulty")
        self.app.motion.position = (184.5, 84.0, 100.5)
        sent = self.act("retry")
        self.assertReset(sent, "다시 도전!")
        self.assertIn(f"clear {PLAYER}", sent)
        self.assertIn(SPAWN_TP, sent)
        self.assertTrue(any(c.startswith("setblock 186 84 95 minecraft:chest") for c in sent))
        self.assertEqual((self.app.engine.difficulty, self.app.engine.goal), ("hard", 10.0))

    def test_demo_full_clears_course_in_every_difficulty(self):
        for name, coal, diamond in (("hard", 10, 3), ("easy", 3, 1), ("normal", 5, 2)):
            with self.subTest(difficulty=name):
                self.act("cycle_difficulty")
                self.assertTrue(any("시연 시작" in c for c in self.act("demo_full")))
                self.wait_status(stage="cleared")
                self.assertEqual((self.app.engine.difficulty, self.app.engine.rewards),
                                 (name, {"coal": coal, "iron": coal, "diamond": diamond}))
                self.assertEqual(self.app.motion.position, (184.5, 84.0, 100.5))

    def test_new_action_interrupts_demo(self):
        self.slow_demo(0.05)
        self.act("demo_full")
        demo = self.app._demo
        wait_until(lambda: self.app.engine.progress >= 2)
        self.assertReset(self.act("reset"), "초기화 완료")
        self.assertFalse(demo.is_alive())
        time.sleep(0.2)
        self.assertEqual(self.app.engine.progress, 0.0)  # 취소된 시연 이벤트가 남지 않는다

    def test_real_events_are_ignored_only_during_demo(self):
        self.slow_demo(30.0)
        self.act("demo_full")
        self.squat("live-1")
        wait_until(lambda: "live-1" in self.app.engine._seen)
        self.assertEqual(self.app.engine.progress, 0.0)
        self.act("reset")
        self.squat("live-2")
        wait_until(lambda: self.app.engine.progress == 1.0)

    def test_pending_action_skips_queued_events(self):
        self.app.motion.cancel.set()
        self.squat("queued")
        wait_until(lambda: "queued" in self.app.engine._seen)
        self.assertEqual(self.app.engine.progress, 0.0)
        self.app.motion.cancel.clear()

    def test_unknown_action_is_ignored(self):
        for action in ("format_disk", "demo_fatigue"):       # 뒤쪽은 없어진 버튼의 액션
            with self.subTest(action=action):
                with self.assertLogs("twin.app", "WARNING"):
                    self.app.submit_action(action)
                self.assertFalse(self.app.motion.cancel.is_set())
                self.assertTrue(self.app.events.empty())

    def test_rcon_outage_does_not_skip_a_difficulty(self):
        failures = [RconError("down")] * 2
        show = self.app.executor.show_difficulty

        def flaky(cfg):
            if failures:
                raise failures.pop()
            show(cfg)

        with mock.patch.object(self.app.executor, "show_difficulty", flaky), \
                mock.patch.object(TwinApp, "_RCON_RETRY_SEC", 0.01), \
                self.assertLogs("twin.app", "ERROR"):
            self.act("cycle_difficulty")
        self.assertEqual((failures, self.app.engine.difficulty), ([], "hard"))


class DemoPayloadTests(unittest.TestCase):
    def test_counts_follow_goals(self):
        for name, expected in (("easy", (3, 6, 3)), ("normal", (5, 12, 5)), ("hard", (10, 18, 10))):
            with self.subTest(difficulty=name):
                goals = SETTINGS["game"]["difficulties"][name]["goals"]
                names = [p["exercise"] for p in demo_payloads("demo_full", SETTINGS, goals)]
                self.assertEqual(tuple(names.count(e) for e in ("squat", "plank", "pushup")),
                                 expected)


class ResetOnlyTests(unittest.TestCase):
    def test_reset_only_returns_to_spawn_and_shows_difficulty(self):
        app = TwinApp(copy.deepcopy(SETTINGS), dry_rcon=True, reset_only=True)
        self.assertEqual(app.run(), 0)
        sent = [unescape(c) for c in app.rcon.sent]
        self.assertEqual([c for c in sent if c.startswith("tp ")][-1], SPAWN_TP)
        self.assertTrue(any(c.startswith("data modify entity") and "eat_difficulty_display" in c
                            and "보통" in c for c in sent))
        self.assertIn("gamerule commandBlockOutput false", sent)


if __name__ == "__main__":
    unittest.main()
