"""SNBT·이동·코스 명령과 RCON 프로토콜 테스트 (architecture.md §14). 마인크래프트 서버 불필요."""

from __future__ import annotations

import copy
import itertools
import math
import os
import re
import socket
import struct
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from twin import load_settings
from twin import snbt_hud as hud
from twin.course_builder import CourseBuilder
from twin.game_engine import GameEngine
from twin.mobius_twin import EffectExecutor
from twin.motion_controller import MotionController, Waypoint
from twin.rcon_client import (
    PASSWORD_ENV,
    RconAuthError,
    RconClient,
    RconCommandError,
    RconError,
    decode_packet,
    encode_packet,
    resolve_password,
)

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = load_settings(str(ROOT / "config" / "settings.json"))
PLAYER = "GuiltyDagger"
JSON_TEXT_KEY = re.compile(r'"text"\s*:')


def dry_rcon():
    return RconClient.from_settings(SETTINGS, dry_run=True)


class SnbtTests(unittest.TestCase):
    def test_component_is_snbt_not_json(self):
        out = hud.component("Hi", "gold", True, False, [hud.component("a"), hud.component("b")])
        self.assertEqual(out, '{text:"Hi",color:"gold",bold:true,italic:false,'
                              'extra:[{text:"a"},{text:"b"}]}')
        self.assertIsNone(JSON_TEXT_KEY.search(out))

    def test_escapes(self):
        for raw, escaped in (('a"b', 'a\\"b'), ("a\\b", "a\\\\b"), ("a\nb", "a\\nb"),
                             ("a\r\nb", "a\\nb"), ("스쿼트", "\\uC2A4\\uCFFC\\uD2B8"),
                             ("\t", "\\u0009"), ("\U0001F525", "\\U0001F525")):
            with self.subTest(escaped=escaped):
                self.assertEqual(hud.component(raw), f'{{text:"{escaped}"}}')

    def test_non_ascii_escape_can_be_disabled(self):
        self.addCleanup(hud.configure, True)
        hud.configure(False)
        self.assertEqual(hud.component("스쿼트"), '{text:"스쿼트"}')

    def test_title_order(self):
        cmds = hud.title_cmds(PLAYER, "T", hud.component("S", "aqua"), (10, 50, 15))
        self.assertEqual(cmds, [f"title {PLAYER} times 10 50 15",
                                f'title {PLAYER} subtitle {{text:"S",color:"aqua"}}',
                                f'title {PLAYER} title {{text:"T"}}'])

    def test_playsound_and_particle_run_at_player(self):
        self.assertEqual(
            hud.playsound_cmd(PLAYER, "minecraft:block.stone.step", "player", 0.6, 1.0),
            f"execute at {PLAYER} run playsound minecraft:block.stone.step player {PLAYER} "
            "~ ~ ~ 0.6 1")
        self.assertEqual(
            hud.particle_cmd(PLAYER, "minecraft:end_rod", (1, 2.5, 3), (0.1, 0, 0), 0.02, 6,
                             "force"),
            f"execute at {PLAYER} run particle minecraft:end_rod 1 2.5 3 0.1 0 0 0.02 6 force")

    def test_block_center(self):
        self.assertEqual(hud.block_center(119, 64, 100), (119.5, 64, 100.5))
        self.assertEqual(hud.block_center(143, 84.5, 100), (143.5, 84.5, 100.5))


class MotionTests(unittest.TestCase):
    def test_walk_excludes_start_and_includes_end(self):
        a, b = Waypoint(119, 64, 100), Waypoint(120, 65, 100, pitch=-10.0)
        points = MotionController.interpolate(a, b, 0.25, 10)
        self.assertEqual(len(points), math.ceil(math.sqrt(2) / 0.25))
        self.assertNotIn((119.5, 64, 100.5), [p[:3] for p in points])
        self.assertEqual(points[-1], (120.5, 65.0, 100.5, -10.0))
        track = [(119.5, 64, 100.5)] + [p[:3] for p in points]
        for p, q in zip(track, track[1:]):
            self.assertLessEqual(math.dist(p, q), 0.25 + 1e-9)

    def test_hop_is_parabola_with_peak_h(self):
        a = Waypoint(122, 68, 100)
        b = Waypoint(123, 68, 100, kind="hop", hop_height=0.5)
        points = MotionController.interpolate(a, b, 0.25, 10)
        ys = [p[1] for p in points]
        self.assertEqual(len(points), 10)
        self.assertAlmostEqual(max(ys), 68.5)
        self.assertEqual(ys.index(max(ys)), 4)          # u = 0.5
        self.assertEqual(points[-1][:3], (123.5, 68.0, 100.5))

    def test_zero_distance_still_reaches_end(self):
        a = Waypoint(1, 2, 3)
        self.assertEqual(MotionController.interpolate(a, a, 0.25, 10), [(1.5, 2.0, 3.5, 0.0)])

    def test_move_path_ends_at_target_with_teleports(self):
        rcon = dry_rcon()
        motion = MotionController(rcon, SETTINGS)
        path = CourseBuilder(rcon, SETTINGS).cliff_segment_path(0)
        motion.teleport(path[0])
        motion.move_path(path)
        self.assertEqual(motion.position, (123.5, 68.0, 100.5))
        tps = [c for c in rcon.sent if c.startswith("tp ")]
        self.assertEqual(tps[0], f"tp {PLAYER} 119.500 64.000 100.500 -90.0 0.0")
        self.assertEqual(tps[-1], f"tp {PLAYER} 123.500 68.000 100.500 -90.0 0.0")


class CourseTests(unittest.TestCase):
    def setUp(self):
        self.rcon = dry_rcon()
        self.builder = CourseBuilder(self.rcon, SETTINGS)

    @staticmethod
    def volume(lo, hi):
        return math.prod(abs(b - a) + 1 for a, b in zip(lo, hi))

    def test_split_fill_preserves_volume_without_overlap(self):
        clear = SETTINGS["course"]["terrain"]["clear"]
        boxes = [(tuple(clear["from"]), tuple(clear["to"])), ((0, 0, 0), (0, 0, 0)),
                 ((10, 5, 9), (-120, 70, -60)), ((0, 0, 0), (32, 31, 31))]
        for frm, to in boxes:
            with self.subTest(frm=frm, to=to):
                parts = CourseBuilder.split_fill(frm, to)
                self.assertTrue(all(self.volume(*p) <= 32768 for p in parts))
                self.assertEqual(sum(self.volume(*p) for p in parts), self.volume(frm, to))
                for (alo, ahi), (blo, bhi) in itertools.combinations(parts, 2):
                    self.assertTrue(any(ahi[i] < blo[i] or bhi[i] < alo[i] for i in range(3)))
                for axis in range(3):
                    self.assertEqual(min(p[0][axis] for p in parts), min(frm[axis], to[axis]))
                    self.assertEqual(max(p[1][axis] for p in parts), max(frm[axis], to[axis]))

    def test_split_fill_keeps_exact_limit_in_one_piece(self):
        self.assertEqual(CourseBuilder.split_fill((0, 0, 0), (31, 31, 31)),
                         [((0, 0, 0), (31, 31, 31))])

    def test_palette_pick_is_deterministic_and_weighted(self):
        palette = [["a", 60], ["b", 30], ["c", 10]]
        cells = list(itertools.product(range(96, 136), range(64, 74), range(90, 110)))
        first = [CourseBuilder.palette_pick(*c, palette) for c in cells]
        self.assertEqual(first, [CourseBuilder.palette_pick(*c, palette) for c in cells])
        self.assertEqual(set(first), {"a", "b", "c"})
        self.assertGreater(first.count("a"), first.count("b"))
        self.assertGreater(first.count("b"), first.count("c"))

    def test_first_cliff_segment_blocks(self):
        cmds = self.builder.cliff_segment_cmds(0)
        self.assertIn("fill 120 64 99 120 64 101 "
                      "minecraft:stone_brick_stairs[facing=east,half=bottom]", cmds)
        self.assertIn("setblock 122 66 100 minecraft:ladder[facing=west]", cmds)

    def test_out_of_range_segments_are_rejected(self):
        for call, index in ((self.builder.cliff_segment_cmds, 5),
                            (self.builder.bridge_segment_cmds, 0),
                            (self.builder.bridge_segment_cmds, 13),
                            (self.builder.wall_rep_cmds, 6)):
            with self.subTest(call=call.__name__, index=index), self.assertRaises(ValueError):
                call(index)

    def test_origin_shift_moves_commands(self):
        settings = copy.deepcopy(SETTINGS)
        settings["course"]["origin"] = [110, 64, 80]
        moved = CourseBuilder(self.rcon, settings).cliff_segment_cmds(0)
        self.assertIn("setblock 132 66 80 minecraft:ladder[facing=west]", moved)

    def test_whole_session_produces_valid_commands(self):
        """건설 → 불인정 포함 완주까지 모든 명령이 크기·ASCII·SNBT 규칙을 지킨다."""
        self.builder.init_world()
        self.builder.build_all()
        motion = MotionController(self.rcon, SETTINGS)
        statuses = []
        executor = EffectExecutor(SETTINGS, self.rcon, self.builder, motion, statuses.append)
        engine = GameEngine(SETTINGS)
        executor.execute(engine.start())
        script = ([("squat", False)] * 3 + [("squat", True)] * 5 + [("plank", True)] * 12
                  + [("pushup", True)] * 5)
        for n, (exercise, valid) in enumerate(script):
            tick = "plank_tick" if exercise == "plank" else "rep"
            executor.execute(engine.handle_event({
                "exercise": exercise, "event_type": tick if valid else "invalid", "count": n,
                "valid": valid, "score": 90, "rep_duration_sec": 2.0, "timestamp": str(n),
                "feedback_code": "OK" if valid else "SQUAT_DEPTH", "feedback_ko": "더 깊게",
                "angles": {"knee": 120.0}}))
        executor.cleanup()
        self.assertEqual(statuses[-1]["stage"], "cleared")
        self.assertEqual(motion.position, (184.5, 84.0, 100.5))
        self.assertEqual(self.builder.errors, [])
        for cmd in self.rcon.sent:
            if JSON_TEXT_KEY.search(cmd) or not cmd.isascii() or len(cmd) > 1400 or "\n" in cmd:
                self.fail(f"bad command: {cmd[:200]}")


class PasswordTests(unittest.TestCase):
    def test_environment_has_priority(self):
        with mock.patch.dict(os.environ, {PASSWORD_ENV: "from-env"}):
            self.assertEqual(resolve_password(SETTINGS), "from-env")

    def test_default_from_settings(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(PASSWORD_ENV, None)
            self.assertEqual(resolve_password(SETTINGS), "fitquest1234")


class PacketTests(unittest.TestCase):
    def test_round_trip(self):
        for packet in ((1, 3, "secret"), (2, 2, ""), (-1, 2, ""), (7, 0, "한글 응답\n")):
            with self.subTest(packet=packet):
                raw = encode_packet(*packet)
                self.assertEqual(struct.unpack_from("<i", raw)[0], len(raw) - 4)
                self.assertTrue(raw.endswith(b"\x00\x00"))
                self.assertEqual(decode_packet(raw), packet)

    def test_broken_packets_are_rejected(self):
        raw = encode_packet(1, 0, "hello")
        for data in (b"", raw[:8], raw[:-1], struct.pack("<iii", 4, 1, 0) + b"\x00\x00"):
            with self.subTest(size=len(data)), self.assertRaises(RconError):
                decode_packet(data)


class FakeRconServer:
    """127.0.0.1 임시 포트의 최소 RCON 서버. byte_delay를 주면 응답을 1바이트씩 보낸다."""

    def __init__(self, password="pw", responses=None, byte_delay=None, drop_first_command=False):
        self.password = password
        self.responses = responses or {}
        self.byte_delay = byte_delay
        self.drop_first_command = drop_first_command
        self.received = []
        self.logins = 0
        self._closing = False
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        self._closing = True
        socket.create_connection(("127.0.0.1", self.port), 1.0).close()   # accept를 깨운다
        self._thread.join(3.0)
        self._listener.close()

    def _serve(self):
        while True:
            conn, _ = self._listener.accept()
            with conn:
                if self._closing:
                    return
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    self._session(conn)
                except OSError:
                    pass            # 클라이언트가 연결을 닫음

    @staticmethod
    def _recv(conn, size):
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def _send(self, conn, data):
        if self.byte_delay is None:
            conn.sendall(data)
            return
        for i in range(len(data)):
            conn.sendall(data[i:i + 1])
            time.sleep(self.byte_delay)

    def _session(self, conn):
        while True:
            head = self._recv(conn, 4)
            rid, ptype, body = decode_packet(head + self._recv(conn, struct.unpack("<i", head)[0]))
            if ptype == 3:
                self.logins += 1
                self._send(conn, encode_packet(rid if body == self.password else -1, 2, ""))
                continue
            self.received.append(body)
            if self.drop_first_command and len(self.received) == 1:
                return
            reply = self.responses.get(body, f"ok {body}")
            # 실제 서버처럼 4096자 단위로 나눠 보낸다.
            for start in range(0, max(1, len(reply)), 4096):
                self._send(conn, encode_packet(rid, 0, reply[start:start + 4096]))


class RconSocketTests(unittest.TestCase):
    def serve(self, **kwargs):
        server = FakeRconServer(**kwargs)
        self.addCleanup(server.close)
        return server

    def client(self, server, password="pw", **kwargs):
        client = RconClient("127.0.0.1", server.port, password, timeout=3.0,
                            reconnect_attempts=2, reconnect_backoff=0.01, **kwargs)
        self.addCleanup(client.close)       # 서버보다 먼저 닫힌다 (등록 역순)
        return client

    def test_login_and_commands(self):
        server = self.serve()
        client = self.client(server)
        client.connect()
        self.assertEqual(client.command("list"), "ok list")
        self.assertEqual(client.run_many(["a", "b"]), ["ok a", "ok b"])
        self.assertEqual(server.received, ["list", "a", "b"])
        self.assertEqual(client.sent, [])

    def test_wrong_password(self):
        server = self.serve()
        client = self.client(server, password="wrong")
        with self.assertRaises(RconAuthError):
            client.connect()
        self.assertEqual((server.logins, server.received), (1, []))

    def test_connection_refused(self):
        with socket.create_server(("127.0.0.1", 0)) as probe:
            port = probe.getsockname()[1]
        with self.assertRaises(RconError):
            RconClient("127.0.0.1", port, "pw", timeout=1.0).connect()

    def test_response_split_into_single_bytes(self):
        client = self.client(self.serve(byte_delay=0.001))
        client.connect()
        self.assertEqual(client.command("time set day"), "ok time set day")

    def test_long_response_is_joined(self):
        for size in (4096, 5000, 8192, 9000):
            with self.subTest(size=size):
                reply = "".join(chr(97 + i % 26) for i in range(size))
                client = self.client(self.serve(responses={"help": reply}))
                client.connect()
                self.assertEqual(client.command("help"), reply)
                self.assertEqual(client.command("list"), "ok list")   # 다음 응답이 밀리지 않는다

    def test_reconnects_and_resends_after_drop(self):
        server = self.serve(drop_first_command=True)
        client = self.client(server)
        client.connect()
        with self.assertLogs("twin.rcon", "WARNING"):
            self.assertEqual(client.command("list"), "ok list")
        self.assertEqual((server.logins, server.received), (2, ["list", "list"]))

    def test_check_distinguishes_errors(self):
        mc = SETTINGS["minecraft"]
        server = self.serve(responses={"bad": "Unknown or incomplete command, see below",
                                       "same": "Could not set the block"})
        client = self.client(server, error_markers=mc["error_markers"],
                             benign_markers=mc["benign_markers"])
        client.connect()
        with self.assertRaises(RconCommandError) as caught:
            client.check("bad")
        self.assertEqual(caught.exception.command, "bad")
        self.assertEqual(client.check("same"), "Could not set the block")

    def test_korean_is_escaped_on_the_wire(self):
        server = self.serve()
        client = self.client(server)
        client.connect()
        client.command('say "스쿼트"')
        self.assertEqual(server.received, ['say "\\uC2A4\\uCFFC\\uD2B8"'])


class CommandSizeTests(unittest.TestCase):
    def test_limit_is_1400_bytes(self):
        rcon = dry_rcon()
        self.assertEqual(rcon.max_command_bytes, 1400)
        rcon.command("x" * 1400)
        with self.assertRaises(ValueError):
            rcon.command("x" * 1401)
        self.assertEqual(len(rcon.sent), 1)

    def test_limit_counts_escaped_bytes(self):
        rcon = dry_rcon()
        rcon.command("가" * 233)                # 233 * 6 = 1398
        with self.assertRaises(ValueError):
            rcon.command("가" * 234)            # 1404


if __name__ == "__main__":
    unittest.main()
