"""실제 키 입력 이동(key_hybrid) 테스트. 진짜 키를 보내지 않으며 마인크래프트도 필요 없다."""

from __future__ import annotations

import contextlib
import copy
import ctypes
import io
import math
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from tools import mock_exercise_sender
from twin import key_driver, load_settings, mobius_twin
from twin.course_builder import CourseBuilder
from twin.key_driver import INPUT, KeyDriver, MockKeyDriver, title_matches
from twin.motion_controller import MotionController, Waypoint
from twin.rcon_client import RconClient, RconError

ROOT = Path(__file__).resolve().parent.parent
CONFIG = str(ROOT / "config" / "settings.json")
SETTINGS = load_settings(CONFIG)
PLAYER = "GuiltyDagger"
GAME_TITLE = "Minecraft 26.3 - 멀티플레이 (제3자 서버)"
TICK = 0.05
REAL_SEND = KeyDriver._send         # KeyDriverTests 는 _send 를 가짜로 바꾼다


def flat(x):
    return 64.0


def cliff(x):
    """cliff_segment_cmds(0) 이 만드는 지형의 높이 (계단은 반 칸씩 오른다)."""
    for edge, height in ((120, 64.0), (120.5, 64.5), (121, 65.0), (121.5, 65.5), (123, 66.0)):
        if x < edge:
            return height
    return 68.0 if x < 124 else 84.0


class FakeWorld:
    """가짜 시계 + RCON + 마인크래프트 이동 물리(20틱: 가속, 마찰, 계단, 사다리, 점프)."""

    dry_run = False

    def __init__(self, pos=(119.5, 64.0, 100.5), floor=flat, ladder=None, latency=0.1):
        self.keys = MockKeyDriver()
        self.floor, self.ladder = floor, ladder
        self.pos, self.vel = list(pos), [0.0, 0.0, 0.0]
        self.yaw = -90.0
        self.latency = latency          # 서버가 클라이언트 위치를 늦게 아는 시간
        self.history = []
        self.now = self.ticked = 0.0
        self.online = True
        self.frozen = False             # ESC 메뉴: 키를 눌러도 움직이지 않는다
        self.on_tick = lambda world: None
        self.rotate_reply = f"Rotated {PLAYER}"
        self.commands = []
        self.taps_seen = 0

    # ---- time 모듈 대역 ----
    def monotonic(self):
        return self.now

    def sleep(self, sec):
        self.now += sec
        while self.ticked + TICK <= self.now + 1e-9:
            self.ticked += TICK
            self._tick()
            self.history.append((self.ticked, tuple(self.pos)))
            self.on_tick(self)

    # ---- 물리 ----
    def _ground(self, x):
        return max(self.floor(x - 0.3), self.floor(x + 0.3))

    def _tick(self):
        taps = self.keys.events.count(("tap", "space"))
        jump = "space" in self.keys.held_keys or taps > self.taps_seen
        self.taps_seen = taps
        if self.frozen:
            return
        x, y, z = self.pos
        vel = self.vel
        grounded = y <= self._ground(x) + 1e-6
        if jump and grounded:
            vel[1] = 0.42
        if "w" in self.keys.held_keys:
            accel = 0.098 if grounded else 0.0196
            vel[0] -= math.sin(math.radians(self.yaw)) * accel
            vel[2] += math.cos(math.radians(self.yaw)) * accel
        on_ladder = (self.ladder is not None and self.ladder[0] <= x < self.ladder[0] + 1
                     and self.ladder[1] <= y < self.ladder[2])
        nx, blocked = x + vel[0], False
        rise = self._ground(nx) - y
        if rise > 0.6:
            nx, vel[0], blocked = x, 0.0, True
        elif rise > 0 and grounded:
            y += rise
        if on_ladder and (blocked or jump):
            vel[1] = 0.2
        y += vel[1]
        ground = self._ground(nx)
        if y <= ground:
            y, vel[1] = ground, 0.0
        vel[1] = (vel[1] - 0.08) * 0.98
        drag = 0.546 if grounded else 0.91
        vel[0] *= drag
        vel[2] *= drag
        self.pos = [nx, y, z + vel[2]]

    # ---- RCON 대역 ----
    def command(self, cmd):
        self.commands.append(cmd)
        self.sleep(0.005)
        if not self.online:
            return "No entity was found"
        if cmd.startswith("data get entity"):
            seen = [p for t, p in self.history if t <= self.now - self.latency]
            pos = seen[-1] if seen else (self.history[0][1] if self.history else self.pos)
            return (f"{PLAYER} has the following entity data: "
                    f"[{', '.join(f'{v!r}d' for v in pos)}]")
        if cmd.startswith("rotate "):
            if "Unknown" not in self.rotate_reply:
                self.yaw = float(cmd.split()[2])
            return self.rotate_reply
        if cmd.startswith("tp "):
            self.pos = [float(v) for v in cmd.split()[2:5]]
            self.vel = [0.0, 0.0, 0.0]
            self.history = [(self.now - self.latency, tuple(self.pos))]
        return ""

    def sent(self, prefix):
        return [c for c in self.commands if c.startswith(prefix)]


class InputStructTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32" and sys.maxsize > 2 ** 32, "64-bit Windows 전용")
    def test_input_is_40_bytes(self):
        self.assertEqual(ctypes.sizeof(INPUT), 40)
        self.assertEqual(INPUT.u.offset, 8)


class WindowTitleTests(unittest.TestCase):
    def test_title_filter(self):
        for title, expected in ((GAME_TITLE, True), ("Minecraft Launcher", False),
                                ("Windows PowerShell", False), ("", False)):
            with self.subTest(title=title):
                self.assertIs(title_matches(title), expected)

    @unittest.skipUnless(sys.platform == "win32", "Windows 전용")
    def test_focus_uses_foreground_title(self):
        driver = KeyDriver(SETTINGS["motion"])
        with mock.patch.object(key_driver, "get_foreground_title", return_value=GAME_TITLE):
            self.assertTrue(driver.is_minecraft_focused())
        with mock.patch.object(key_driver, "get_foreground_title",
                               return_value="Minecraft Launcher"):
            self.assertFalse(driver.is_minecraft_focused())

    def test_other_os_is_never_focused(self):
        with mock.patch.object(key_driver.sys, "platform", "linux"), \
                mock.patch.object(key_driver, "_user32", None):
            self.assertEqual(key_driver.get_foreground_title(), "")
            self.assertFalse(key_driver.is_minecraft_focused())
            with self.assertLogs("twin.keys", "WARNING"):
                self.assertFalse(KeyDriver().key_down("w"))


class KeyDriverTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.fail_up = False

        def send(_driver, key, up):
            self.sent.append((key, "up" if up else "down"))
            return not (up and self.fail_up)

        patcher = mock.patch.object(KeyDriver, "_send", send)     # 실제 키 전송 차단
        patcher.start()
        self.addCleanup(patcher.stop)
        self.driver = KeyDriver()

    def test_held_keys_are_tracked_once(self):
        self.driver.key_down("w")
        self.driver.key_down("w")
        self.assertEqual(self.driver.held_keys, {"w"})
        self.driver.key_up("w")
        self.driver.key_up("w")
        self.assertEqual(self.sent, [("w", "down"), ("w", "up")])

    def test_exception_releases_everything(self):
        with self.assertRaises(RuntimeError), self.driver as driver:
            driver.key_down("w")
            driver.key_down("space")
            raise RuntimeError
        self.assertEqual(self.driver.held_keys, set())
        self.assertEqual({k for k, action in self.sent if action == "up"}, {"w", "space"})

    def test_tap_releases_even_if_interrupted(self):
        with mock.patch.object(key_driver.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.driver.tap("space")
        self.assertEqual(self.sent, [("space", "down"), ("space", "up")])

    def test_failed_release_is_retried(self):
        self.driver.key_down("w")
        self.fail_up = True
        with self.assertLogs("twin.keys", "WARNING"):
            self.driver.release_all()
        self.assertEqual(self.driver.held_keys, {"w"})
        self.fail_up = False
        self.driver.release_all()
        self.assertEqual(self.driver.held_keys, set())

    def test_close_blocks_later_presses(self):
        self.driver.key_down("w")
        self.driver.close()
        self.assertFalse(self.driver.key_down("w"))
        self.assertEqual(self.sent, [("w", "down"), ("w", "up")])

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(ValueError):
            self.driver.key_down("q")

    def test_scan_codes_on_the_wire(self):
        captured = []

        class User32:
            @staticmethod
            def SendInput(count, pointer, size):
                event = pointer._obj
                captured.append((event.type, event.ki.wVk, event.ki.wScan, event.ki.dwFlags, size))
                return count

        with mock.patch.object(key_driver, "_user32", User32):
            for key in ("w", "s", "a", "d", "space"):
                self.assertTrue(REAL_SEND(self.driver, key, False))
            REAL_SEND(self.driver, "w", True)
        size = ctypes.sizeof(INPUT)
        self.assertEqual(captured, [(1, 0, code, 0x0008, size)
                                    for code in (0x11, 0x1F, 0x1E, 0x20, 0x39)]
                         + [(1, 0, 0x11, 0x000A, size)])


class KeyMotionCase(unittest.TestCase):
    def start(self, world, **motion_cfg):
        settings = copy.deepcopy(SETTINGS)
        settings["motion"].update(motion_cfg)
        patcher = mock.patch("twin.motion_controller.time", world)
        patcher.start()
        self.addCleanup(patcher.stop)
        motion = MotionController(world, settings, key_driver=world.keys)
        motion.position = tuple(world.pos)
        return motion

    def assertReleased(self, world):
        self.assertEqual(world.keys.held_keys, set())
        self.assertEqual(world.keys.events[-1], ("release_all", None))


class PositionTests(KeyMotionCase):
    def test_parse_pos(self):
        motion = self.start(FakeWorld())
        for reply, expected in (
                (f"{PLAYER} has the following entity data: [119.5d, 64.0d, 100.5d]",
                 (119.5, 64.0, 100.5)),
                ("[x] has the following entity data: [-0.25d, 64d, 1.5E-4d]",
                 (-0.25, 64.0, 0.00015)),
                ("No entity was found", None), ("", None)):
            with self.subTest(reply=reply), \
                    mock.patch.object(motion.rcon, "command", return_value=reply) as command:
                self.assertEqual(motion.get_player_pos(), expected)
                command.assert_called_once_with(f"data get entity {PLAYER} Pos")

    def test_offline_flag(self):
        world = FakeWorld()
        motion = self.start(world)
        world.online = False
        self.assertIsNone(motion.get_player_pos())
        self.assertFalse(motion.online)

    def test_yaw_towards(self):
        yaw = MotionController.yaw_towards
        self.assertAlmostEqual(yaw(0, 0, 1, 0), -90.0)          # 동
        self.assertAlmostEqual(yaw(0, 0, -1, 0), 90.0)          # 서
        self.assertAlmostEqual(yaw(0, 0, 0, 1), 0.0)            # 남
        self.assertAlmostEqual(abs(yaw(0, 0, 0, -1)), 180.0)    # 북

    def test_rotate_is_native(self):
        world = FakeWorld()
        self.assertTrue(self.start(world)._rotate(-90, 0))
        self.assertEqual(world.commands, [f"rotate {PLAYER} -90.0 0.0"])

    def test_rotate_falls_back_once_when_unknown(self):
        world = FakeWorld()
        world.rotate_reply = "Unknown or incomplete command"
        self.assertTrue(self.start(world)._rotate(-90, -25))
        self.assertEqual(world.commands, [
            f"rotate {PLAYER} -90.0 -25.0",
            f"execute as {PLAYER} at @s run tp @s ~ ~ ~ -90.0 -25.0"])


class KeyMoveTests(KeyMotionCase):
    def test_walk_holds_w_until_arrival(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)
        motion.move_path([Waypoint(114, 64, 100), Waypoint(119, 64, 100)])
        self.assertEqual(world.keys.events,
                         [("down", "w"), ("up", "w"), ("release_all", None)])
        self.assertEqual(world.sent("tp "), [])
        self.assertAlmostEqual(world.pos[0], 119.5, delta=0.75)
        self.assertEqual(motion.position, (119.5, 64, 100.5))
        self.assertTrue(any("footstep" in c or "step" in c for c in world.sent("execute at")))
        self.assertLess(world.now, 12 / 4.3 + 1.0)              # 중간에 멈추지 않고 걷는다

    def test_repeated_bridge_targets_do_not_drift(self):
        world = FakeWorld(pos=(143.5, 64.0, 100.5))
        motion = self.start(world)
        for x in range(145, 169, 2):
            motion.move_path([Waypoint(x, 64, 100, kind="bridge")], sound="wood")
            self.assertAlmostEqual(world.pos[0], x + 0.5, delta=0.75)
        self.assertEqual(world.sent("tp "), [])

    def test_steers_back_to_the_line(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)

        def turn_mouse(w):
            if w.pos[0] > 109 and not turned:
                turned.append(True)
                w.yaw = -50.0

        turned = []
        world.on_tick = turn_mouse
        motion.move_path([Waypoint(119, 64, 100)])
        self.assertTrue(turned)
        self.assertGreater(len(world.sent("rotate ")), 1)
        self.assertEqual(world.sent("tp "), [])
        self.assertAlmostEqual(world.pos[2], 100.5, delta=0.5)

    def test_start_teleports_only_when_far(self):
        for x, teleports in ((116.5, 0), (110.5, 1)):
            with self.subTest(x=x):
                world = FakeWorld(pos=(x, 64.0, 100.5))
                self.start(world).move_path(
                    [Waypoint(119, 64, 100, kind="start"), Waypoint(121, 64, 100)])
                self.assertEqual(len(world.sent("tp ")), teleports)
                self.assertAlmostEqual(world.pos[0], 121.5, delta=0.75)

    def cliff_world(self, latency=0.1):
        world = FakeWorld(floor=cliff, ladder=(122, 66, 68), latency=latency)
        return world, CourseBuilder(world, SETTINGS).cliff_segment_path(0)

    def test_climb_and_hop(self):
        for latency in (0.0, 0.1, 0.2):
            with self.subTest(latency=latency):
                self.check_climb_and_hop(latency)

    def check_climb_and_hop(self, latency):
        world, path = self.cliff_world(latency)
        motion = self.start(world)
        log = []
        command, up = world.command, world.keys.key_up

        def record(cmd):
            if cmd.startswith("rotate "):
                log.append(cmd.split(maxsplit=2)[2])
            return command(cmd)

        def record_up(key):
            log.append((key, round(world.pos[0], 2), round(world.pos[1], 2)))
            return up(key)

        with mock.patch.object(world, "command", record), \
                mock.patch.object(world.keys, "key_up", record_up):
            motion.move_path(path)

        self.assertEqual(world.keys.events, [
            ("down", "w"), ("down", "space"), ("up", "space"), ("up", "w"),
            ("release_all", None)])
        self.assertEqual(world.sent("tp "), [])
        space = next(i for i, e in enumerate(log) if e[0] == "space")
        self.assertEqual(log[space - 1], "-90.0 -25.0")         # 사다리를 올려다보며 오른다
        self.assertGreaterEqual(log[space][2], 68 - 0.12)
        self.assertEqual(log[space + 1], "-90.0 0.0")
        key, x, y = log[space + 2]
        self.assertEqual(key, "w")
        self.assertGreaterEqual(y, 68.0)
        self.assertGreaterEqual(x, 123.3)
        world.sleep(1.0)
        self.assertEqual(world.pos[1], 68.0)                    # 층계참에 서 있다
        self.assertLess(world.pos[0], 124.0)
        self.assertEqual(motion.position, (123.5, 68, 100.5))

    def test_single_hop_jumps(self):
        world = FakeWorld()
        peak = []
        world.on_tick = lambda w: peak.append(w.pos[1])
        self.start(world).move_path([Waypoint(120, 64, 100, kind="hop", hop_height=0.5)])
        self.assertEqual(world.keys.events, [
            ("down", "w"), ("tap", "space"), ("up", "w"), ("release_all", None)])
        self.assertGreater(max(peak), 65.0)
        self.assertEqual(world.pos[1], 64.0)
        self.assertEqual(world.sent("tp "), [])

    def assertFallback(self, world, motion, path, end):
        """키를 모두 뗀 뒤에만 tp 가 시작되고, 막힌 자리부터 끝까지 이어진다."""
        at_first_tp = []
        command = world.command

        def spy(cmd):
            if cmd.startswith("tp ") and not at_first_tp:
                at_first_tp.append((set(world.keys.held_keys), world.keys.events[-1],
                                    tuple(world.pos), [float(v) for v in cmd.split()[2:5]]))
            return command(cmd)

        with mock.patch.object(world, "command", spy), self.assertLogs("twin.motion", "INFO"):
            motion.move_path(path)
        self.assertReleased(world)
        (held, event, pos, first), = at_first_tp
        self.assertEqual((held, event), (set(), ("release_all", None)))
        self.assertLess(math.dist(pos, first), 1.0)             # 처음으로 되돌아가지 않는다
        self.assertEqual(tuple(world.sent("tp ")[-1].split()[2:5]),
                         tuple(f"{v:.3f}" for v in end))
        self.assertEqual(motion.position, end)

    def test_focus_loss_falls_back(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)

        def switch_window(w):
            if w.pos[0] > 111:
                w.keys.focused = False

        world.on_tick = switch_window
        self.assertFallback(world, motion, [Waypoint(114, 64, 100), Waypoint(119, 64, 100)],
                            (119.5, 64, 100.5))
        self.assertEqual(len([e for e in world.keys.events if e[0] == "down"]), 1)

    def test_focus_loss_on_ladder_falls_back(self):
        world, path = self.cliff_world()
        motion = self.start(world)

        def switch_window(w):
            if w.pos[1] > 67:
                w.keys.focused = False

        world.on_tick = switch_window
        self.assertFallback(world, motion, path, (123.5, 68, 100.5))

    def test_stuck_falls_back(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)
        frozen_at = []

        def open_menu(w):
            if w.pos[0] > 111 and not frozen_at:
                frozen_at.append(w.now)
                w.frozen = True

        world.on_tick = open_menu
        started = []
        release = world.keys.release_all

        def on_release():
            started.append(world.now)
            release()

        with mock.patch.object(world.keys, "release_all", on_release):
            self.assertFallback(world, motion, [Waypoint(119, 64, 100)], (119.5, 64, 100.5))
        self.assertAlmostEqual(started[0] - frozen_at[0], 0.7, delta=0.25)

    def test_segment_timeout_falls_back(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world, stuck_min_move=0.0)          # 끼임 판정을 끈다
        world.frozen = True
        self.assertFallback(world, motion, [Waypoint(109, 64, 100)], (109.5, 64, 100.5))

    def test_falling_off_falls_back(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5), floor=lambda x: 64.0 if x < 110 else 50.0)
        motion = self.start(world)
        motion.move_path([Waypoint(119, 64, 100)])
        self.assertReleased(world)
        self.assertTrue(world.sent("tp "))
        self.assertEqual(motion.position, (119.5, 64, 100.5))

    def test_overshoot_is_corrected(self):
        """발판 끝에서 미끄러져 떨어지면 마지막 위치로 되돌린다."""
        world = FakeWorld(pos=(107.5, 64.0, 100.5), latency=0.5)
        motion = self.start(world)
        motion.move_path([Waypoint(113, 64, 100)])
        self.assertEqual(world.sent("tp "), [f"tp {PLAYER} 113.500 64.000 100.500 -90.0 0.0"])

    def test_blocked_send_falls_back(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)
        with mock.patch.object(world.keys, "key_down", return_value=False):
            motion.move_path([Waypoint(109, 64, 100)])
        self.assertReleased(world)
        self.assertTrue(world.sent("tp "))

    def test_offline_only_updates_checkpoint(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)

        def disconnect(w):
            if w.pos[0] > 111:
                w.online = False

        world.on_tick = disconnect
        motion.move_path([Waypoint(114, 64, 100), Waypoint(119, 64, 100)])
        self.assertReleased(world)
        self.assertFalse(motion.online)
        self.assertEqual(motion.position, (119.5, 64, 100.5))
        self.assertLessEqual(len(world.sent("tp ")), 1)

    def test_rcon_error_releases_keys(self):
        world = FakeWorld(pos=(107.5, 64.0, 100.5))
        motion = self.start(world)
        command = world.command

        def drop(cmd):
            if world.pos[0] > 111:
                raise RconError("down")
            return command(cmd)

        with mock.patch.object(world, "command", drop), self.assertRaises(RconError):
            motion.move_path([Waypoint(119, 64, 100)])
        self.assertReleased(world)


class ModeSelectionTests(KeyMotionCase):
    def assertTeleportsOnly(self, world, motion, interval=None):
        motion.move_path([Waypoint(121, 64, 100)], interval)
        self.assertEqual(world.keys.events, [])
        self.assertEqual(world.sent("data get") + world.sent("rotate "), [])
        self.assertEqual(world.sent("tp ")[-1], f"tp {PLAYER} 121.500 64.000 100.500 -90.0 0.0")

    def test_fast_interval_argument(self):
        for interval in (0.01, 0.03, 0.035):
            with self.subTest(interval=interval):
                world = FakeWorld()
                self.assertTeleportsOnly(world, self.start(world), interval)

    def test_fast_interval_from_settings(self):
        """--fast 는 설정의 step_interval_sec 를 줄이고 인자는 None 으로 둔다."""
        world = FakeWorld()
        self.assertTeleportsOnly(world, self.start(world, step_interval_sec=0.01))

    def test_tp_interp_mode(self):
        world = FakeWorld()
        self.assertTeleportsOnly(world, self.start(world, mode="tp_interp"))

    def test_unfocused_window(self):
        world = FakeWorld()
        world.keys.focused = False
        self.assertTeleportsOnly(world, self.start(world))

    def test_dry_run(self):
        rcon, keys = RconClient.from_settings(SETTINGS, dry_run=True), MockKeyDriver()
        MotionController(rcon, SETTINGS, keys).move_path([Waypoint(109, 64, 100)])
        self.assertEqual(keys.events, [])
        self.assertTrue(rcon.sent[-1].startswith("tp ") or "particle" in rcon.sent[-1])

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self.start(FakeWorld(), mode="fly")


class CliTests(unittest.TestCase):
    def test_twin_option_overrides_settings(self):
        for argv, expected in (([], "key_hybrid"), (["--motion-mode", "tp_interp"], "tp_interp")):
            with self.subTest(argv=argv), \
                    mock.patch.object(mobius_twin, "_setup_logging", return_value=ROOT / "logs"), \
                    mock.patch.object(mobius_twin, "TwinApp") as app:
                app.return_value.run.return_value = 0
                self.assertEqual(mobius_twin.main(["--config", CONFIG, *argv]), 0)
                self.assertEqual(app.call_args.args[0]["motion"]["mode"], expected)

    def test_mock_sender_option_overrides_settings(self):
        seen = []

        class FakeApp:
            def __init__(self, settings, **_options):
                seen.append(settings["motion"]["mode"])

            def run(self):
                return 0

        for argv in ([], ["--motion-mode", "tp_interp"]):
            args = mock_exercise_sender.build_parser().parse_args(["--mode", "direct-twin", *argv])
            with mock.patch.object(mobius_twin, "TwinApp", FakeApp):
                self.assertEqual(mock_exercise_sender.run_direct_twin(args, SETTINGS, []), 0)
        self.assertEqual(seen, ["key_hybrid", "tp_interp"])

    def test_mock_sender_option_is_direct_twin_only(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            mock_exercise_sender.main(["--mode", "http", "--motion-mode", "tp_interp"])
        self.assertRegex(err.getvalue(), re.escape("--motion-mode"))


if __name__ == "__main__":
    unittest.main()
