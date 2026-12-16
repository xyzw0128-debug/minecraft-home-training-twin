"""device.pose_analyzer 테스트 (architecture.md §14). 카메라·MediaPipe·twin 패키지 불필요."""

from __future__ import annotations

import copy
import json
import math
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from device import load_settings
from device.pose_analyzer import (
    LANDMARKS,
    AngleMedianFilter,
    AngleSmoother,
    FrameAngles,
    PoseAnalyzer,
    SideSelector,
    angle_deg,
    compute_angles,
)

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = load_settings(str(ROOT / "config" / "settings.json"))
FPS = 30

MSG = {
    "squat_ok": "좋아요! 정확한 스쿼트입니다",
    "pushup_ok": "좋아요! 정확한 푸시업입니다",
    "SQUAT_DEPTH": "무릎을 100도 이하로 더 깊게 굽혀주세요",
    "BODY_LINE": "허리와 다리를 일직선(160도 이상)으로 유지하세요",
    "INCOMPLETE_REP": "팔꿈치를 95도 이하까지 굽혀 가슴을 더 내려주세요",
    "PLANK_SAG": "허리가 처졌습니다. 어깨-엉덩이-발목을 일직선(160도 이상)으로 유지하세요",
}


def landmarks(left_vis=0.9, right_vis=0.1, width=640, height=480, **pixels):
    """33개 랜드마크. ``pixels``로 왼쪽 관절의 픽셀 좌표를 지정한다."""
    points = [SimpleNamespace(x=0.5, y=0.5, visibility=0.0) for _ in range(33)]
    for side, vis in (("left", left_vis), ("right", right_vis)):
        for index in LANDMARKS[side].values():
            points[index].visibility = vis
    for name, (x, y) in pixels.items():
        point = points[LANDMARKS["left"][name]]
        point.x, point.y = x / width, y / height
    return points


def squat_pose(knee_deg, **kwargs):
    """무릎 각도가 정확히 knee_deg인 측면 자세 (정강이는 수직)."""
    rad = math.radians(knee_deg)
    hip = (320 + 100 * math.sin(rad), 340 + 100 * math.cos(rad))
    return landmarks(ankle=(320, 440), knee=(320, 340), hip=hip, shoulder=(hip[0], hip[1] - 120),
                     elbow=(hip[0], hip[1] - 70), wrist=(hip[0], hip[1] - 20), **kwargs)


def pushup_pose(elbow_deg, right_elbow_deg=None, hidden=(), **kwargs):
    """팔꿈치 각도가 정확히 elbow_deg인 엎드린 자세. hidden의 왼쪽 관절은 visibility 0.1이다."""
    def joints(deg):
        rad = math.radians(deg)
        return {"shoulder": (200, 240), "hip": (320, 240), "knee": (410, 240), "ankle": (500, 240),
                "elbow": (200, 300), "wrist": (200 + 60 * math.sin(rad), 300 - 60 * math.cos(rad))}

    points = landmarks(**joints(elbow_deg), **kwargs)
    right = joints(elbow_deg if right_elbow_deg is None else right_elbow_deg)
    for name, (x, y) in right.items():
        point = points[LANDMARKS["right"][name]]
        point.x, point.y = x / 640, y / 480
    for name in hidden:
        points[LANDMARKS["left"][name]].visibility = 0.1
    return points


class Player:
    """PoseAnalyzer에 30fps 합성 각도를 흘려 넣고 (시각, 이벤트)를 모은다."""

    def __init__(self, mode, tolerance=0.0):
        settings = copy.deepcopy(SETTINGS)
        settings["exercise"]["tolerance_deg"] = tolerance
        self.analyzer = PoseAnalyzer(settings)
        self.analyzer.set_mode(mode)
        self.frame = 0

    @property
    def t(self):
        return self.frame / FPS

    def _base(self):
        # 스쿼트는 선 자세, 푸시업·플랭크는 엎드린 자세가 기본이다.
        incline = 80.0 if self.analyzer.mode == "squat" else 12.0
        return {"knee": 172.0, "elbow": 170.0, "body_line": 174.0,
                "incline_body": incline, "incline_torso": incline}

    def hold(self, seconds, **angles):
        """같은 각도를 유지한다."""
        values = {**self._base(), **angles}
        events = []
        for _ in range(round(seconds * FPS)):
            event = self.analyzer.process_angles(
                FrameAngles(**values, side="left", visible=True), self.t)
            if event is not None:
                events.append((self.t, event))
            self.frame += 1
        return events

    def rep(self, joint, bottom, half_sec=1.0, top=170.0, **angles):
        """joint를 top→bottom→top으로 선형 이동한다 (한 방향에 half_sec초)."""
        n = round(half_sec * FPS)
        path = [top + (bottom - top) * i / n for i in range(n + 1)]
        events = []
        for value in path + path[-2::-1]:
            events += self.hold(1 / FPS, **{**angles, joint: value})
        return [event for _, event in events]

    def no_pose(self, seconds):
        for _ in range(round(seconds * FPS)):
            self.analyzer.process_landmarks(None, 640, 480, self.t)
            self.frame += 1


class AngleTests(unittest.TestCase):
    def test_right_angle_and_straight_line(self):
        self.assertAlmostEqual(angle_deg((0, 1), (0, 0), (1, 0)), 90.0)
        self.assertAlmostEqual(angle_deg((-1, 0), (0, 0), (1, 0)), 180.0)
        self.assertAlmostEqual(angle_deg((1, 0), (0, 0), (1, 1)), 45.0)

    def test_overlapping_points_are_undefined(self):
        self.assertTrue(math.isnan(angle_deg((1, 1), (1, 1), (2, 2))))

    def test_compute_angles_uses_pixel_scale(self):
        # 정규화 좌표 그대로 계산하면 640x480에서 90도가 나오지 않는 배치다.
        pose = landmarks(shoulder=(100, 100), elbow=(160, 180), wrist=(240, 120),
                         hip=(200, 200), knee=(300, 300), ankle=(200, 400))
        a = compute_angles(pose, "left", 640, 480)
        self.assertAlmostEqual(a.elbow, 90.0, places=6)
        self.assertAlmostEqual(a.knee, 90.0, places=6)
        self.assertAlmostEqual(a.incline_torso, 45.0, places=6)
        self.assertEqual(a.side, "left")
        self.assertTrue(a.visible)

    def test_inclines_are_zero_when_horizontal_and_90_when_vertical(self):
        flat = landmarks(shoulder=(100, 300), hip=(300, 300), ankle=(500, 300),
                         knee=(400, 300), elbow=(100, 350), wrist=(100, 400))
        a = compute_angles(flat, "left", 640, 480)
        self.assertAlmostEqual(a.body_line, 180.0, places=4)
        self.assertAlmostEqual(a.incline_body, 0.0)
        self.assertAlmostEqual(a.incline_torso, 0.0)
        standing = compute_angles(squat_pose(180), "left", 640, 480)
        self.assertAlmostEqual(standing.incline_body, 90.0, places=4)


class SmootherTests(unittest.TestCase):
    def test_first_value_is_raw_then_ema(self):
        ema = AngleSmoother(0.4)
        self.assertEqual(ema.update({"knee": 100.0}), {"knee": 100.0})
        self.assertAlmostEqual(ema.update({"knee": 200.0})["knee"], 140.0)

    def test_converges_to_constant_input(self):
        ema = AngleSmoother(SETTINGS["pose"]["ema_alpha"])
        ema.update({"knee": 170.0})
        errors = [abs(ema.update({"knee": 90.0})["knee"] - 90.0) for _ in range(30)]
        self.assertEqual(errors, sorted(errors, reverse=True))
        self.assertLess(errors[-1], 0.01)

    def test_angles_are_independent_and_reset_forgets(self):
        ema = AngleSmoother(0.5)
        ema.update({"knee": 100.0, "elbow": 0.0})
        self.assertEqual(ema.update({"knee": 100.0, "elbow": 10.0}), {"knee": 100.0, "elbow": 5.0})
        ema.reset()
        self.assertEqual(ema.update({"knee": 30.0}), {"knee": 30.0})

    def test_invalid_alpha_is_rejected(self):
        for alpha in (0.0, 1.1):
            with self.subTest(alpha=alpha), self.assertRaises(ValueError):
                AngleSmoother(alpha)


class SideSelectorTests(unittest.TestCase):
    def setUp(self):
        pose = SETTINGS["pose"]
        self.selector = SideSelector(pose["side_switch_margin"], pose["min_side_visibility_mean"])

    def test_picks_more_visible_side(self):
        side, mean = self.selector.select(landmarks(0.6, 0.9))
        self.assertEqual(side, "right")
        self.assertAlmostEqual(mean, 0.9)

    def test_hysteresis_keeps_side_until_margin(self):
        self.assertEqual(self.selector.select(landmarks(0.90, 0.80))[0], "left")
        # 6개 관절 합의 차이 0.24 < 0.3 → 유지, 0.36 ≥ 0.3 → 전환
        self.assertEqual(self.selector.select(landmarks(0.80, 0.84))[0], "left")
        self.assertEqual(self.selector.select(landmarks(0.80, 0.86))[0], "right")
        self.assertEqual(self.selector.select(landmarks(0.84, 0.80))[0], "right")

    def test_low_visibility_returns_none(self):
        self.assertIsNone(self.selector.select(landmarks(0.4, 0.1))[0])


class SquatTests(unittest.TestCase):
    def test_full_squat_is_valid(self):
        events = Player("squat").rep("knee", 90.0)
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual((e.exercise, e.event_type, e.valid, e.count, e.feedback_code),
                         ("squat", "rep", True, 1, "OK"))
        self.assertEqual(e.feedback_ko, MSG["squat_ok"])
        self.assertEqual(e.score, 90)                  # 100 - 2*(90-85)
        self.assertEqual(e.angles["knee"], 90.0)
        # 145도 하강 시작 ~ 155도 복귀: (55 + 65) / 80도/초 = 1.5초
        self.assertAlmostEqual(e.rep_duration_sec, 1.5, delta=0.07)

    def test_count_accumulates(self):
        p = Player("squat")
        self.assertEqual([p.rep("knee", 90.0)[0].count for _ in range(3)], [1, 2, 3])

    def test_shallow_squat_is_rejected(self):
        p = Player("squat")
        events = p.rep("knee", 120.0)
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual((e.event_type, e.valid, e.count, e.feedback_code, e.score),
                         ("invalid", False, 0, "SQUAT_DEPTH", 30))
        self.assertEqual(e.feedback_ko, MSG["SQUAT_DEPTH"])
        self.assertEqual(p.analyzer.count, 0)

    def test_wobble_is_ignored(self):
        self.assertEqual(Player("squat").rep("knee", 140.0), [])

    def test_too_fast_rep_is_discarded(self):
        p = Player("squat")
        self.assertEqual(p.rep("knee", 90.0, half_sec=0.2), [])
        self.assertEqual(p.analyzer.count, 0)
        self.assertEqual(len(p.rep("knee", 90.0)), 1)   # 폐기 후에도 정상 동작은 센다

    def test_too_slow_rep_is_discarded(self):
        self.assertEqual(Player("squat").rep("knee", 90.0, half_sec=8.0), [])

    def test_tolerance_only_loosens_depth(self):
        for tolerance, bottom, code in ((0.0, 104.0, "SQUAT_DEPTH"), (5.0, 104.0, "OK"),
                                        (5.0, 106.0, "SQUAT_DEPTH"), (-5.0, 100.0, "OK")):
            with self.subTest(tolerance=tolerance, bottom=bottom):
                events = Player("squat", tolerance).rep("knee", bottom)
                self.assertEqual([e.feedback_code for e in events], [code])

    def test_starting_already_bent_is_not_counted(self):
        p = Player("squat")
        p.hold(1.0, knee=90.0)
        self.assertEqual(p.hold(0.5, knee=170.0), [])
        self.assertEqual(len(p.rep("knee", 90.0)), 1)

    def test_long_no_pose_aborts_rep(self):
        p = Player("squat")
        p.hold(0.2)
        p.hold(0.5, knee=90.0)
        p.no_pose(2.5)
        self.assertEqual(p.hold(0.5, knee=170.0), [])


class PushupTests(unittest.TestCase):
    def test_full_pushup_is_valid(self):
        events = Player("pushup").rep("elbow", 90.0, body_line=168.0)
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual((e.exercise, e.event_type, e.valid, e.count, e.feedback_code),
                         ("pushup", "rep", True, 1, "OK"))
        self.assertEqual(e.feedback_ko, MSG["pushup_ok"])
        self.assertEqual(e.score, 74)                  # 100 - 2*10 - 3*2
        self.assertEqual((e.angles["elbow"], e.angles["body_line"]), (90.0, 168.0))

    def test_bent_body_is_rejected(self):
        events = Player("pushup").rep("elbow", 90.0, body_line=155.0)
        self.assertEqual([(e.feedback_code, e.valid, e.count) for e in events],
                         [("BODY_LINE", False, 0)])
        self.assertEqual(events[0].feedback_ko, MSG["BODY_LINE"])

    def test_body_line_has_priority_over_depth(self):
        events = Player("pushup").rep("elbow", 110.0, body_line=155.0)
        self.assertEqual([e.feedback_code for e in events], ["BODY_LINE"])

    def test_shallow_pushup_is_rejected(self):
        events = Player("pushup").rep("elbow", 110.0)
        self.assertEqual([(e.feedback_code, e.valid, e.count) for e in events],
                         [("INCOMPLETE_REP", False, 0)])
        self.assertEqual(events[0].feedback_ko, MSG["INCOMPLETE_REP"])

    def test_tolerance_applies_to_elbow_and_body(self):
        events = Player("pushup", 5.0).rep("elbow", 99.0, body_line=156.0)
        self.assertEqual([e.feedback_code for e in events], ["OK"])

    def test_wobble_and_too_fast_are_ignored(self):
        self.assertEqual(Player("pushup").rep("elbow", 140.0), [])
        self.assertEqual(Player("pushup").rep("elbow", 90.0, half_sec=0.15), [])

    def test_bending_arms_while_standing_is_ignored(self):
        p = Player("pushup")
        self.assertEqual(p.rep("elbow", 80.0, incline_torso=88.0, incline_body=88.0), [])
        self.assertEqual(p.analyzer.state, "READY")

    def test_plank_to_pushup_needs_ready_before_counting(self):
        p = Player("plank")
        self.assertEqual(len(p.hold(2.5, elbow=90.0)), 1)
        p.analyzer.set_mode("pushup")
        # 팔꿈치를 굽힌 플랭크에서 팔을 펴는 동작은 푸시업 '절반'이므로 세지 않는다.
        self.assertEqual(p.hold(1.0, elbow=90.0), [])
        self.assertEqual(p.analyzer.state, "READY")
        self.assertEqual(p.hold(0.5, elbow=170.0), [])
        self.assertEqual(p.analyzer.count, 0)
        self.assertEqual([e.count for e in p.rep("elbow", 85.0)], [1])


class PlankTests(unittest.TestCase):
    def test_tick_every_two_seconds(self):
        p = Player("plank")
        events = p.hold(24.1, body_line=168.0)
        self.assertEqual(len(events), 12)
        for n, (t, e) in enumerate(events, 1):
            with self.subTest(tick=n):
                self.assertAlmostEqual(t, 2.0 * n, delta=0.05)
                self.assertEqual((e.event_type, e.valid, e.count, e.feedback_code, e.score),
                                 ("plank_tick", True, n, "OK", 88))
                self.assertAlmostEqual(e.hold_sec, 2.0 * n, delta=0.05)
                self.assertAlmostEqual(e.rep_duration_sec, 2.0, delta=0.05)
                self.assertEqual(e.feedback_ko, f"좋아요! 몸통 일직선 유지 중 ({2 * n}초)")

    def test_sag_after_1_5_sec_then_every_3_sec(self):
        p = Player("plank")
        p.hold(1.0)
        events = p.hold(7.7, body_line=150.0)
        self.assertEqual([e.feedback_code for _, e in events], ["PLANK_SAG"] * 3)
        for (t, e), expected in zip(events, (1.5, 4.5, 7.5)):
            self.assertAlmostEqual(t - 1.0, expected, delta=0.07)
            self.assertAlmostEqual(e.rep_duration_sec, expected, delta=0.05)
        e = events[0][1]
        self.assertEqual((e.event_type, e.valid, e.count, e.score), ("invalid", False, 0, 34))
        self.assertEqual(e.feedback_ko, MSG["PLANK_SAG"])
        self.assertEqual(e.angles["body_line"], 150.0)

    def test_short_sag_pauses_but_keeps_accumulated_time(self):
        p = Player("plank")
        self.assertEqual(p.hold(1.0), [])
        self.assertEqual(p.hold(1.0, body_line=150.0), [])
        self.assertAlmostEqual(p.analyzer.hold_sec, 1.0, delta=0.05)
        events = p.hold(1.2)
        self.assertEqual([e.event_type for _, e in events], ["plank_tick"])
        self.assertAlmostEqual(events[0][1].hold_sec, 2.0, delta=0.05)
        self.assertAlmostEqual(events[0][1].rep_duration_sec, 3.0, delta=0.1)

    def test_recovery_restarts_sag_timer(self):
        p = Player("plank")
        p.hold(0.5)
        self.assertEqual(p.hold(1.2, body_line=150.0), [])
        p.hold(0.3)
        self.assertEqual(p.hold(1.2, body_line=150.0), [])

    def test_standing_does_not_accumulate(self):
        p = Player("plank")
        self.assertEqual(p.hold(10.0, incline_body=88.0, body_line=178.0), [])
        self.assertEqual((p.analyzer.hold_sec, p.analyzer.state), (0.0, "OUT"))

    def test_dropped_frames_do_not_add_hold_time(self):
        p = Player("plank")
        p.hold(1.0)
        p.frame += 10 * FPS       # 10초 동안 프레임이 없었다 → dt는 max_dt_sec로 제한
        p.hold(0.1)
        self.assertLess(p.analyzer.hold_sec, 1.0 + SETTINGS["pose"]["max_dt_sec"] + 0.15)


class AnalyzerTests(unittest.TestCase):
    def test_landmarks_to_event_with_ema(self):
        analyzer = PoseAnalyzer(copy.deepcopy(SETTINGS))
        analyzer.set_mode("squat")
        path = [170.0] * 15 + [170 - 80 * i / 30 for i in range(31)] + [90.0] * 15
        path += path[::-1]
        events = [analyzer.process_landmarks(squat_pose(deg), 640, 480, i / FPS)
                  for i, deg in enumerate(path)]
        events = [e for e in events if e]
        self.assertEqual([(e.event_type, e.count) for e in events], [("rep", 1)])
        self.assertAlmostEqual(events[0].angles["knee"], 90.0, delta=0.5)

    def test_invisible_landmarks_are_no_pose(self):
        analyzer = PoseAnalyzer(copy.deepcopy(SETTINGS))
        pose = squat_pose(170, left_vis=0.2, right_vis=0.1)
        self.assertIsNone(analyzer.process_landmarks(pose, 640, 480, 0.0))
        self.assertIsNone(analyzer.last_angles)

    def test_none_mode_and_unknown_mode(self):
        p = Player("none")
        self.assertEqual(p.rep("knee", 90.0), [])
        with self.assertRaises(ValueError):
            p.analyzer.set_mode("situp")

    def test_set_mode_resets_counter(self):
        p = Player("squat")
        p.rep("knee", 90.0)
        p.analyzer.set_mode("squat")
        self.assertEqual(p.analyzer.count, 0)


class MedianFilterTests(unittest.TestCase):
    def test_single_spike_is_removed_and_reset_forgets(self):
        median = AngleMedianFilter(3)
        out = [median.update({"elbow": v})["elbow"] for v in (165.0, 165.0, 44.8, 165.0, 165.0)]
        self.assertEqual(out, [165.0] * 5)
        median.reset()
        self.assertEqual(median.update({"elbow": 90.0}), {"elbow": 90.0})

    def test_window_of_one_or_less_passes_through(self):
        for window in (1, 0, -3):
            with self.subTest(window=window):
                median = AngleMedianFilter(window)
                self.assertEqual([median.update({"knee": v})["knee"] for v in (170, 40, 170)],
                                 [170.0, 40.0, 170.0])


class PushupDoubleCountTests(unittest.TestCase):
    """푸시업 1회가 2~3회로 세어지던 문제의 회귀 테스트."""

    @staticmethod
    def analyzer(mode="pushup", **pose):
        settings = copy.deepcopy(SETTINGS)
        settings["pose"].update(pose)
        analyzer = PoseAnalyzer(settings)
        analyzer.set_mode(mode)
        return analyzer

    @staticmethod
    def rep_path():
        path = [170.0] * 15 + [170 - 80 * i / 30 for i in range(31)] + [90.0] * 5
        return path + path[::-1]

    def test_spike_while_down_does_not_split_rep(self):
        for spike_frames in (1, 2):
            with self.subTest(spike_frames=spike_frames):
                p = Player("pushup")
                p.hold(0.5)
                events = []
                for _ in range(2):      # 스파이크 앞뒤가 각각 1회로 세어질 만큼 길다
                    events += p.hold(1.0, elbow=90.0)
                    events += p.hold(spike_frames / FPS, elbow=165.0)
                    self.assertEqual(p.analyzer.state, "DOWN")
                events += p.hold(1.0, elbow=90.0)
                self.assertEqual(events, [])
                events = p.hold(0.5)
                self.assertEqual([(e.event_type, e.count) for _, e in events], [("rep", 1)])
                self.assertGreater(events[0][1].rep_duration_sec, 3.0)

    def test_descent_during_cooldown_is_not_counted(self):
        p = Player("pushup")
        p.hold(0.5)
        p.hold(1.0, elbow=90.0)
        self.assertEqual([e.count for _, e in p.hold(3 / FPS)], [1])
        p.hold(7 / FPS)                 # 다음 프레임이 판정 8프레임(약 0.27초) 뒤다
        self.assertEqual(p.hold(0.5, elbow=90.0), [])
        self.assertEqual(p.analyzer.state, "READY")
        # 쿨다운이 없다면 min_rep_sec을 넘겨 2회차로 세어질 1.0초짜리 하강이다.
        self.assertEqual(p.hold(0.5, elbow=90.0) + p.hold(0.5), [])
        self.assertEqual(p.analyzer.count, 1)
        self.assertEqual([e.count for e in p.rep("elbow", 90.0)], [2])

    def test_rep_shorter_than_min_rep_sec_is_ignored(self):
        # duration은 첫 하강 프레임부터 세 번째 복귀 프레임까지다.
        for frames, expected in ((20, []), (24, [1])):      # 0.67초, 0.8초
            with self.subTest(duration=round(frames / FPS, 2)):
                p = Player("pushup")
                p.hold(0.5)
                events = p.hold((frames - 2) / FPS, elbow=90.0) + p.hold(0.5)
                self.assertEqual([e.count for _, e in events], expected)

    def test_single_frame_landmark_spike_is_filtered(self):
        # 중앙값 필터를 꺼도(window=1) EMA에 번진 스파이크를 진입 확인 프레임이 막는다.
        for window in (3, 1):
            with self.subTest(median_window=window):
                analyzer = self.analyzer(median_window=window)
                elbows = []
                for i, deg in enumerate([165.0] * 10 + [44.8] + [165.0] * 40):
                    self.assertIsNone(
                        analyzer.process_landmarks(pushup_pose(deg), 640, 480, i / FPS))
                    self.assertEqual(analyzer.state, "READY")
                    elbows.append(analyzer.last_angles.elbow)
                if window == 3:
                    self.assertAlmostEqual(min(elbows), 165.0, places=4)
                else:
                    self.assertLess(min(elbows), 145.0)

    def test_hidden_arm_joint_is_no_pose(self):
        for hidden in ((), ("elbow",), ("wrist",), ("elbow", "wrist")):
            with self.subTest(hidden=hidden):
                analyzer = self.analyzer()
                events = []
                for i, deg in enumerate(self.rep_path()):
                    pose = pushup_pose(deg, hidden=hidden, left_vis=0.95)
                    # 6관절 평균만으로는 걸러지지 않는 자세다.
                    self.assertEqual(analyzer.selector.select(pose)[0], "left")
                    events.append(analyzer.process_landmarks(pose, 640, 480, i / FPS))
                    self.assertEqual(analyzer.last_angles is None, bool(hidden))
                self.assertEqual([e.count for e in events if e], [] if hidden else [1])

    def test_hidden_wrist_does_not_matter_for_squat(self):
        analyzer = self.analyzer("squat")
        analyzer.process_landmarks(pushup_pose(170.0, hidden=("wrist",)), 640, 480, 0.0)
        self.assertIsNotNone(analyzer.last_angles)

    def test_side_is_locked_only_while_down(self):
        analyzer = self.analyzer()
        frame = 0

        def feed(n, left, right, left_vis, right_vis):
            nonlocal frame
            events = []
            for _ in range(n):
                pose = pushup_pose(left, right, left_vis=left_vis, right_vis=right_vis)
                events.append(analyzer.process_landmarks(pose, 640, 480, frame / FPS))
                frame += 1
            return [e for e in events if e]

        feed(15, 170.0, 170.0, 0.9, 0.1)
        feed(15, 90.0, 170.0, 0.9, 0.1)
        self.assertEqual(analyzer.state, "DOWN")
        # 반대쪽이 margin 이상 잘 보여도 동작이 끝날 때까지 왼쪽을 본다.
        self.assertEqual(feed(30, 90.0, 170.0, 0.6, 0.95), [])
        self.assertEqual((analyzer.state, analyzer.last_angles.side), ("DOWN", "left"))
        self.assertAlmostEqual(analyzer.last_angles.elbow, 90.0, delta=0.5)
        self.assertEqual([e.count for e in feed(15, 170.0, 170.0, 0.9, 0.1)], [1])

        # 대기 중 전환: 왼쪽 170도가 섞이지 않고 오른쪽 raw 값에서 다시 시작한다.
        self.assertEqual((analyzer.state, analyzer.last_angles.side), ("READY", "left"))
        feed(1, 170.0, 150.0, 0.6, 0.95)
        self.assertEqual((analyzer.state, analyzer.last_angles.side), ("READY", "right"))
        self.assertAlmostEqual(analyzer.last_angles.elbow, 150.0, places=4)

    def test_locked_selector_keeps_side_but_checks_visibility(self):
        selector = SideSelector(0.3, 0.5)
        self.assertEqual(selector.select(landmarks(0.6, 0.9), locked=True)[0], "right")
        self.assertEqual(selector.select(landmarks(0.9, 0.6), locked=True)[0], "right")
        self.assertIsNone(selector.select(landmarks(0.9, 0.2), locked=True)[0])
        self.assertEqual(selector.select(landmarks(0.9, 0.6))[0], "left")

    def test_two_normal_pushups_count_one_and_two(self):
        p = Player("pushup")
        events = p.rep("elbow", 90.0)
        p.hold(0.5)                     # 쿨다운(0.8초)이 지난 뒤 다시 내려간다
        events += p.rep("elbow", 90.0)
        self.assertEqual([(e.event_type, e.count) for e in events], [("rep", 1), ("rep", 2)])

    def test_two_normal_pushups_through_landmarks(self):
        analyzer = self.analyzer()
        events = [analyzer.process_landmarks(pushup_pose(deg), 640, 480, i / FPS)
                  for i, deg in enumerate(self.rep_path() * 2)]
        self.assertEqual([(e.event_type, e.count) for e in events if e], [("rep", 1), ("rep", 2)])


class PayloadTests(unittest.TestCase):
    SCHEMA = {"exercise": str, "event_type": str, "count": int, "hold_sec": float, "valid": bool,
              "score": int, "rep_duration_sec": float, "feedback_code": str, "feedback_ko": str,
              "angles": dict, "timestamp": str}

    def test_payload_matches_schema(self):
        plank = Player("plank")
        events = {
            "squat": Player("squat").rep("knee", 90.0)[0],
            "squat_invalid": Player("squat").rep("knee", 120.0)[0],
            "pushup": Player("pushup").rep("elbow", 90.0)[0],
            "plank": plank.hold(2.1)[0][1],
            "plank_sag": plank.hold(1.7, body_line=150.0)[0][1],
        }
        for name, event in events.items():
            with self.subTest(event=name):
                payload = event.to_payload()
                self.assertEqual({k: type(v) for k, v in payload.items()}, self.SCHEMA)
                self.assertEqual({k: type(v) for k, v in payload["angles"].items()},
                                 {"knee": float, "elbow": float, "body_line": float})
                self.assertIsNotNone(datetime.fromisoformat(payload["timestamp"]).tzinfo)
                self.assertEqual(json.loads(json.dumps(payload)), payload)


if __name__ == "__main__":
    unittest.main()
