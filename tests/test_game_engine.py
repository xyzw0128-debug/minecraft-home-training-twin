"""twin.game_engine 과 twin.mobius_twin.parse_con 테스트 (architecture.md §14)."""

from __future__ import annotations

import copy
import itertools
import json
import unittest
from datetime import datetime
from pathlib import Path

from device.pose_analyzer import ExerciseEvent
from twin import load_settings
from twin.game_engine import GameEngine
from twin.mobius_twin import parse_con

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = load_settings(str(ROOT / "config" / "settings.json"))
_serial = itertools.count()


def event(exercise="squat", valid=True, duration=2.0, **over):
    tick = "plank_tick" if exercise == "plank" else "rep"
    return {
        "exercise": exercise, "event_type": tick if valid else "invalid", "count": 1,
        "hold_sec": 0.0, "valid": valid, "score": 90, "rep_duration_sec": duration,
        "feedback_code": "OK" if valid else "SQUAT_DEPTH", "feedback_ko": "문구",
        "angles": {"knee": 90.0, "elbow": 160.0, "body_line": 170.0},
        "timestamp": f"t{next(_serial)}", **over}


def kinds(effects):
    return [e.kind for e in effects]


def find(effects, kind):
    return [e.data for e in effects if e.kind == kind]


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.engine = GameEngine(copy.deepcopy(SETTINGS), clock=lambda: self.now)

    def send(self, exercise="squat", times=1, **kwargs):
        """같은 종류의 이벤트를 times번 보내고 모든 Effect를 모아 돌려준다."""
        effects = []
        for _ in range(times):
            effects += self.engine.handle_event(event(exercise, **kwargs))
        return effects

    def go_to(self, stage):
        for name, exercise, times in (("cliff", "squat", 5), ("valley", "plank", 12),
                                      ("wall", "pushup", 5)):
            if self.engine.stage == stage:
                return
            if self.engine.stage == name:
                self.send(exercise, times)
        self.assertEqual(self.engine.stage, stage)


class StageTests(EngineCase):
    def test_start_effects(self):
        effects = self.engine.start()
        self.assertEqual(kinds(effects), ["transition", "status"])
        self.assertEqual(effects[0].data,
                         {"from": None, "to": "cliff", "progress": 0.0, "goal": 5.0})

    def test_full_course_order_and_rewards(self):
        effects = self.send("squat", 5) + self.send("plank", 12) + self.send("pushup", 5)
        self.assertEqual([(d["from"], d["to"]) for d in find(effects, "transition")],
                         [("cliff", "valley"), ("valley", "wall"), ("wall", "cleared")])
        self.assertEqual([d["stage"] for d in find(effects, "stage_clear")],
                         ["cliff", "valley", "wall"])
        self.assertEqual(find(effects, "course_clear"),
                         [{"rewards": {"coal": 5, "iron": 5, "diamond": 2}}])
        self.assertEqual(self.engine.stage, "cleared")
        self.assertEqual(len(find(effects, "build_segment")), 22)
        self.assertEqual(set(kinds(effects)), {
            "build_segment", "move_segment", "give", "vault_add", "hud_valid", "stage_clear",
            "transition", "course_clear", "status"})
        given = {}
        for d in find(effects, "give"):
            given[d["item"]] = given.get(d["item"], 0) + d["amount"]
        self.assertEqual(given, {"minecraft:coal": 5, "minecraft:diamond": 2,
                                 "minecraft:iron_ingot": 5})
        self.assertEqual([d["index"] for d in find(effects, "vault_add") if d["kind"] == "coal"],
                         [0, 1, 2, 3, 4])

    def test_diamond_only_at_12_and_24_seconds(self):
        self.go_to("valley")
        paid = []
        for tick in range(1, 13):
            effects = self.send("plank")
            if find(effects, "give"):
                paid.append(tick * 2)
        self.assertEqual(paid, [12, 24])
        self.assertEqual(self.engine.rewards["diamond"], 2)

    def test_valid_event_effect_order(self):
        effects = self.send()
        self.assertEqual(kinds(effects), ["build_segment", "move_segment", "give", "vault_add",
                                          "hud_valid", "status"])
        self.assertEqual(effects[0].data, {"stage": "cliff", "index": 1})
        self.assertEqual(find(effects, "hud_valid")[0]["gained"], {"coal": 1})

    def test_invalid_event_gives_feedback_without_progress(self):
        effects = self.send(valid=False)
        self.assertEqual(kinds(effects), ["hud_invalid", "status"])
        self.assertEqual(effects[0].data["feedback_code"], "SQUAT_DEPTH")
        self.assertEqual((self.engine.progress, self.engine.rewards["coal"]), (0.0, 0))

    def test_events_after_clear_are_ignored(self):
        self.go_to("cleared")
        self.assertEqual(self.send("pushup"), [])

    def test_start_again_resets_progress(self):
        self.send(times=3)
        self.engine.start()
        self.assertEqual((self.engine.stage, self.engine.progress, self.engine.rewards["coal"]),
                         ("cliff", 0.0, 0))


class FixedGoalTests(EngineCase):
    """동작이 느려지거나 불인정이 이어져도 목표는 그대로이고 추가 연출이 없다."""

    REP = ["build_segment", "move_segment", "give", "vault_add", "hud_valid", "status"]

    def test_slow_reps_do_not_change_goal(self):
        self.send(times=3)
        self.assertEqual(kinds(self.send(duration=10.0)), self.REP)
        self.assertEqual((self.engine.stage, self.engine.progress, self.engine.goal),
                         ("cliff", 4.0, 5.0))

    def test_slow_plank_ticks_do_not_change_goal(self):
        self.go_to("valley")
        self.send("plank", 3)
        self.assertEqual(kinds(self.send("plank", duration=10.0)),
                         ["build_segment", "move_segment", "hud_valid", "status"])
        self.assertEqual((self.engine.progress, self.engine.goal), (8.0, 24.0))

    def test_invalid_streak_only_gives_feedback(self):
        for stage, exercise, goal in (("cliff", "squat", 5.0), ("valley", "plank", 24.0),
                                      ("wall", "pushup", 5.0)):
            with self.subTest(stage=stage):
                self.go_to(stage)
                effects = self.send(exercise, 9, valid=False)
                self.assertEqual(kinds(effects), ["hud_invalid", "status"] * 9)
                for data in find(effects, "hud_invalid"):
                    self.assertEqual(set(data), {"exercise", "feedback_code", "feedback_ko",
                                                 "angles"})
                self.assertEqual({d["stage_goal"] for d in find(effects, "status")}, {goal})
                self.assertEqual((self.engine.stage, self.engine.progress), (stage, 0.0))

    def test_full_goal_is_required_after_invalid_streak(self):
        self.send()
        self.send(times=3, valid=False)
        self.send(times=3)
        self.assertEqual(self.engine.stage, "cliff")
        effects = self.send()
        self.assertEqual(self.engine.stage, "valley")
        self.assertEqual(find(effects, "build_segment"), [{"stage": "cliff", "index": 5}])
        self.assertEqual(self.engine.rewards["coal"], 5)


class FilterTests(EngineCase):
    def test_mismatch_is_ignored_with_hint_cooldown(self):
        effects = self.send("pushup")
        self.assertEqual([(e.kind, e.data) for e in effects], [("hud_hint", {
            "stage": "cliff", "expected_exercise": "squat", "got": "pushup"})])
        self.now = 9.9
        self.assertEqual(self.send("plank"), [])
        self.now = 10.0
        self.assertEqual(kinds(self.send("pushup", valid=False)), ["hud_hint"])
        self.assertEqual(self.engine.progress, 0.0)

    def test_duplicate_ri_is_ignored(self):
        self.assertTrue(self.engine.handle_event(event(), "ri-1"))
        self.assertEqual(self.engine.handle_event(event(), "ri-1"), [])
        self.assertTrue(self.engine.handle_event(event(), "ri-2"))
        self.assertEqual(self.engine.progress, 2.0)

    def test_duplicate_without_ri_uses_event_key(self):
        payload = event()
        self.assertTrue(self.engine.handle_event(dict(payload)))
        self.assertEqual(self.engine.handle_event(dict(payload)), [])

    def test_mark_seen_survives_start(self):
        self.engine.mark_seen("old")
        self.engine.start()
        self.assertEqual(self.engine.handle_event(event(), "old"), [])

    def test_dedupe_window_is_bounded(self):
        window = SETTINGS["game"]["dedupe_window"]
        for i in range(window):
            self.engine.mark_seen(f"ri-{i}")
        self.assertEqual(self.engine.handle_event(event(), "ri-0"), [])
        self.engine.mark_seen("one-more")                     # 가장 오래된 ri-0 이 밀려난다
        self.assertTrue(self.engine.handle_event(event(), "ri-0"))


class SnapshotTests(EngineCase):
    SCHEMA = {"stage": str, "expected_exercise": str, "stage_progress": float,
              "stage_goal": float, "rewards": dict, "difficulty": str, "tolerance_deg": float,
              "timestamp": str}

    def check(self, expected):
        snap = self.engine.snapshot()
        self.assertEqual({k: type(v) for k, v in snap.items()}, self.SCHEMA)
        self.assertEqual({k: type(v) for k, v in snap["rewards"].items()},
                         {"coal": int, "iron": int, "diamond": int})
        self.assertIsNotNone(datetime.fromisoformat(snap["timestamp"]).tzinfo)
        self.assertEqual(json.loads(json.dumps(snap)), snap)
        self.assertEqual((snap["stage"], snap["expected_exercise"], snap["stage_progress"],
                          snap["stage_goal"]), expected)

    def test_schema_in_every_stage(self):
        for expected in (("cliff", "squat", 0.0, 5.0), ("valley", "plank", 0.0, 24.0),
                         ("wall", "pushup", 0.0, 5.0), ("cleared", "none", 1.0, 1.0)):
            with self.subTest(stage=expected[0]):
                self.go_to(expected[0])
                self.check(expected)


class ParseConTests(unittest.TestCase):
    def setUp(self):
        self.payload = event()

    def test_supported_encodings(self):
        text = json.dumps(self.payload, ensure_ascii=False)
        for name, con in {"dict": self.payload, "str": text, "double": json.dumps(text),
                          "bytes": text.encode("utf-8"), "bytearray": bytearray(text, "utf-8"),
                          "padded": f"  {text}\n"}.items():
            with self.subTest(con=name):
                self.assertEqual(parse_con(con), self.payload)

    def test_device_payload_round_trips(self):
        payload = ExerciseEvent("plank", "plank_tick", 2, 4.0, True, 88, 2.0, "OK", "좋아요",
                                {"knee": 1.0, "elbow": 2.0, "body_line": 3.0}, "t").to_payload()
        self.assertEqual(parse_con(json.dumps(payload)), payload)

    def test_coerces_types_and_defaults(self):
        data = parse_con({"exercise": "squat", "event_type": "rep", "valid": "true", "count": "3",
                          "score": 140, "rep_duration_sec": "2.5"})
        self.assertEqual((data["valid"], data["count"], data["score"], data["rep_duration_sec"],
                          data["hold_sec"], data["angles"], data["feedback_ko"]),
                         (True, 3, 100, 2.5, 0.0, {}, ""))
        self.assertIs(parse_con({**self.payload, "valid": "false"})["valid"], False)

    def test_bad_values_raise_value_error(self):
        text = json.dumps(self.payload)
        for _ in range(3):
            text = json.dumps(text)                           # 허용 깊이를 넘는 중첩 직렬화
        bad = [None, "", "  ", 42, [], "not json", "[1, 2]", b"\xff\xfe", text, {},
               {**self.payload, "exercise": "situp"}, {**self.payload, "event_type": "jump"},
               {**self.payload, "count": "many"}, {**self.payload, "count": [1]},
               {**self.payload, "valid": "maybe"}, {**self.payload, "valid": None}]
        bad += [{k: v for k, v in self.payload.items() if k != key}
                for key in ("exercise", "event_type", "valid", "count")]
        for con in bad:
            with self.subTest(con=str(con)[:60]), self.assertRaises(ValueError):
                parse_con(con)


if __name__ == "__main__":
    unittest.main()
