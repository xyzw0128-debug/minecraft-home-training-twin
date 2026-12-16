"""랜드마크 → 각도 → 중앙값 필터 → EMA → 운동별 FSM → ExerciseEvent (architecture.md §6, §13.2).

mediapipe는 ``build_landmarker``/``PoseEstimator``에서만 지연 import하므로,
나머지 로직은 mediapipe 없이 테스트할 수 있다.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import now_iso

__all__ = [
    "LANDMARKS",
    "REQUIRED_JOINTS",
    "ExerciseEvent",
    "FrameAngles",
    "AngleMedianFilter",
    "AngleSmoother",
    "SideSelector",
    "angle_deg",
    "compute_angles",
    "SquatFSM",
    "PushupFSM",
    "PlankFSM",
    "build_landmarker",
    "PoseEstimator",
    "PoseAnalyzer",
]

# §6.3 — MediaPipe Pose 33개 랜드마크 중 판정에 쓰는 관절
LANDMARKS: dict[str, dict[str, int]] = {
    "left": {"shoulder": 11, "elbow": 13, "wrist": 15, "hip": 23, "knee": 25, "ankle": 27},
    "right": {"shoulder": 12, "elbow": 14, "wrist": 16, "hip": 24, "knee": 26, "ankle": 28},
}

# 운동별 판정에 반드시 보여야 하는 관절. 6관절 평균만 보면 손목 하나가 가려져도 통과한다.
REQUIRED_JOINTS: dict[str, tuple[str, ...]] = {
    "squat": ("hip", "knee", "ankle"),
    "pushup": ("shoulder", "elbow", "wrist", "hip", "ankle"),
    "plank": ("shoulder", "hip", "ankle"),
}

ANGLE_KEYS = ("knee", "elbow", "body_line", "incline_body", "incline_torso")
MODES = ("squat", "plank", "pushup", "none")
DEFAULT_MIN_VISIBILITY = 0.5
_EPS = 1e-6  # dt 누적 부동소수 오차로 tick이 한 프레임 밀리는 것을 막는다

# §6.9 기본값. 실제 실행에서는 settings의 exercise.scoring이 덮어쓴다.
DEFAULT_SCORING: dict[str, dict[str, float]] = {
    "squat": {"ideal_knee_deg": 85.0, "knee_penalty_per_deg": 2.0},
    "pushup": {
        "ideal_elbow_deg": 80.0,
        "elbow_penalty_per_deg": 2.0,
        "ideal_body_line_deg": 170.0,
        "body_penalty_per_deg": 3.0,
    },
    "plank": {"ideal_body_line_deg": 172.0, "body_penalty_per_deg": 3.0},
}


# --------------------------------------------------------------------------- #
# 데이터 모델
# --------------------------------------------------------------------------- #


@dataclass
class ExerciseEvent:
    """/exercise CIN의 con에 해당하는 이벤트 (§5.4)."""

    exercise: str
    event_type: str
    count: int
    hold_sec: float
    valid: bool
    score: int
    rep_duration_sec: float
    feedback_code: str
    feedback_ko: str
    angles: dict[str, float]
    timestamp: str

    def to_payload(self) -> dict:
        return asdict(self)


@dataclass
class FrameAngles:
    knee: float
    elbow: float
    body_line: float
    incline_body: float
    incline_torso: float
    side: str
    visible: bool


# --------------------------------------------------------------------------- #
# 각도 계산·스무딩·측면 선택
# --------------------------------------------------------------------------- #


class AngleSmoother:
    """각도별 독립 EMA. 첫 값은 raw로 초기화한다 (§6.4)."""

    def __init__(self, alpha: float):
        if not 0.0 < alpha <= 1.0:
            raise ValueError(f"ema alpha must be in (0, 1]: {alpha}")
        self.alpha = float(alpha)
        self._state: dict[str, float] = {}

    def update(self, raw: dict) -> dict:
        for key, value in raw.items():
            prev = self._state.get(key)
            self._state[key] = (
                float(value) if prev is None else self.alpha * value + (1.0 - self.alpha) * prev
            )
        return {key: self._state[key] for key in raw}

    def reset(self) -> None:
        self._state.clear()


class AngleMedianFilter:
    """각도별 슬라이딩 중앙값. 한두 프레임짜리 랜드마크 튐을 EMA에 넣기 전에 제거한다."""

    def __init__(self, window: int):
        self.window = max(1, int(window))
        self._values: dict[str, deque[float]] = {}

    def update(self, raw: dict) -> dict:
        if self.window <= 1:
            return {key: float(value) for key, value in raw.items()}
        out = {}
        for key, value in raw.items():
            values = self._values.setdefault(key, deque(maxlen=self.window))
            values.append(float(value))
            out[key] = statistics.median(values)
        return out

    def reset(self) -> None:
        self._values.clear()


def _side_visibility(landmarks: Sequence[Any], side: str) -> float:
    """해당 측면 6개 관절의 visibility 합 (0~6). 값이 없으면(None) 0으로 본다."""
    return sum(
        float(getattr(landmarks[i], "visibility", None) or 0.0) for i in LANDMARKS[side].values()
    )


class SideSelector:
    """visibility 합이 큰 쪽을 고르고, margin 이상 차이 날 때만 전환한다 (§6.3)."""

    def __init__(self, margin: float, min_mean_vis: float):
        self.margin = float(margin)
        self.min_mean_vis = float(min_mean_vis)
        self.side: str | None = None

    def select(
        self, landmarks: Sequence[Any], locked: bool = False
    ) -> tuple[str | None, float]:
        """locked면 이미 고른 측면을 유지한다(동작 중 전환으로 각도가 튀는 것을 막는다)."""
        vis = {side: _side_visibility(landmarks, side) for side in LANDMARKS}
        if self.side is None:
            self.side = "left" if vis["left"] >= vis["right"] else "right"
        elif not locked:
            other = "right" if self.side == "left" else "left"
            if vis[other] - vis[self.side] >= self.margin:
                self.side = other
        mean_vis = vis[self.side] / len(LANDMARKS[self.side])
        return (self.side if mean_vis >= self.min_mean_vis else None), mean_vis

    def reset(self) -> None:
        self.side = None


_Point = tuple[float, float]


def angle_deg(a: _Point, b: _Point, c: _Point) -> float:
    """B를 꼭짓점으로 하는 2D 각도(0~180°). 점이 겹쳐 정의할 수 없으면 NaN."""
    bax, bay = a[0] - b[0], a[1] - b[1]
    bcx, bcy = c[0] - b[0], c[1] - b[1]
    norm = math.hypot(bax, bay) * math.hypot(bcx, bcy)
    if norm == 0.0:
        return math.nan
    cos = (bax * bcx + bay * bcy) / norm
    return math.degrees(math.acos(max(-1.0, min(1.0, cos))))


def _incline_deg(a: _Point, b: _Point) -> float:
    """선분 AB가 수평면과 이루는 각도. 0°=수평, 90°=수직."""
    return math.degrees(math.atan2(abs(b[1] - a[1]), abs(b[0] - a[0])))


def compute_angles(landmarks: Sequence[Any], side: str, width: int, height: int) -> FrameAngles:
    """정규화 랜드마크를 픽셀 스케일로 바꿔 2D 각도를 계산한다 (§6.4)."""
    p: dict[str, _Point] = {
        name: (landmarks[i].x * width, landmarks[i].y * height)
        for name, i in LANDMARKS[side].items()
    }
    values = {
        "knee": angle_deg(p["hip"], p["knee"], p["ankle"]),
        "elbow": angle_deg(p["shoulder"], p["elbow"], p["wrist"]),
        "body_line": angle_deg(p["shoulder"], p["hip"], p["ankle"]),
        "incline_body": _incline_deg(p["shoulder"], p["ankle"]),
        "incline_torso": _incline_deg(p["shoulder"], p["hip"]),
    }
    finite = all(math.isfinite(v) for v in values.values())
    mean_vis = _side_visibility(landmarks, side) / len(LANDMARKS[side])
    return FrameAngles(**values, side=side, visible=finite and mean_vis >= DEFAULT_MIN_VISIBILITY)


# --------------------------------------------------------------------------- #
# 운동별 FSM
# --------------------------------------------------------------------------- #


def _clamp_score(value: float) -> int:
    return int(max(0, min(100, round(value))))


class _ExerciseFSM:
    """FSM 공통부: 임계값·피드백 렌더링·이벤트 생성."""

    exercise = ""
    initial_state = ""

    def __init__(
        self,
        cfg: dict,
        tolerance_deg: float,
        feedback: dict,
        scoring: dict | None = None,
    ):
        self.cfg = cfg
        # §6.5: tolerance는 판정을 느슨하게 하는 방향으로만 적용한다.
        self.tol = max(0.0, float(tolerance_deg))
        self.feedback = feedback
        self.scoring = {**DEFAULT_SCORING[self.exercise], **(scoring or {})}
        self.count = 0
        self.hold_sec = 0.0
        self.state = self.initial_state

    def update(self, a: FrameAngles, t: float) -> ExerciseEvent | None:
        raise NotImplementedError

    def reset(self) -> None:
        raise NotImplementedError

    def on_no_pose(self, t: float) -> None:
        """자세가 보이지 않는 프레임마다 호출된다."""

    def abort(self) -> None:
        """NO_POSE가 오래 지속될 때 진행 중인 동작만 이벤트 없이 버린다."""

    def _event(
        self,
        code: str,
        score: float,
        duration: float,
        angles: Mapping[str, float],
        **template_args: float,
    ) -> ExerciseEvent:
        valid = code == "OK"
        template = self.feedback[code]
        if isinstance(template, Mapping):
            template = template[self.exercise]
        if valid:
            event_type = "plank_tick" if self.exercise == "plank" else "rep"
        else:
            event_type = "invalid"
        return ExerciseEvent(
            exercise=self.exercise,
            event_type=event_type,
            count=self.count,
            hold_sec=round(self.hold_sec, 2),
            valid=valid,
            score=_clamp_score(score),
            rep_duration_sec=round(duration, 2),
            feedback_code=code,
            feedback_ko=template.format(**template_args),
            angles={k: round(float(angles[k]), 1) for k in ("knee", "elbow", "body_line")},
            timestamp=now_iso(),
        )


class _RepFSM(_ExerciseFSM):
    """스쿼트·푸시업 공통: 주 관절이 굽혀졌다가 펴지는 1회를 추적한다."""

    active_state = ""
    up_key = ""  # 복귀 임계값의 설정 키

    def __init__(self, cfg, tolerance_deg, feedback, scoring=None):
        super().__init__(cfg, tolerance_deg, feedback, scoring)
        self.reset()

    def reset(self) -> None:
        self.count = 0
        self._cooldown_until = -math.inf
        self.abort()

    def abort(self) -> None:
        # _cooldown_until은 건드리지 않는다. 매 rep 종료가 abort()를 거치기 때문이다.
        self.state = self.initial_state
        # 이미 굽힌 채로 시작/폐기된 동작의 '나머지 절반'을 1회로 세지 않도록,
        # 펴진 자세를 한 번 확인한 뒤에만 하강을 감지한다.
        self._armed = False
        self._t0 = 0.0
        self._min_joint = math.inf
        self._min_body = math.inf
        self._enter_streak = 0
        self._enter_t0: float | None = None  # 하강 확인 구간의 첫 프레임 시각
        self._exit_streak = 0

    def _joint(self, a: FrameAngles) -> float:
        raise NotImplementedError

    def _can_start(self, a: FrameAngles) -> bool:
        return True

    def _judge(self, a: FrameAngles, duration: float) -> ExerciseEvent | None:
        raise NotImplementedError

    def update(self, a: FrameAngles, t: float) -> ExerciseEvent | None:
        joint = self._joint(a)
        cooldown_sec = max(0.0, float(self.cfg.get("cooldown_sec", 0.0)))
        enter_confirm_frames = max(1, int(self.cfg.get("enter_confirm_frames", 1)))
        exit_confirm_frames = max(1, int(self.cfg.get("exit_confirm_frames", 1)))

        if self.state == self.initial_state:
            if joint >= self.cfg["descent_start_deg"]:
                self._armed = True
                self._enter_streak = 0
                self._enter_t0 = None
            elif self._armed and t >= self._cooldown_until and self._can_start(a):
                self._enter_streak += 1
                if self._enter_streak == 1:
                    self._enter_t0 = t
                if self._enter_streak >= enter_confirm_frames:
                    self.state = self.active_state
                    self._t0 = self._enter_t0 if self._enter_t0 is not None else t
                    self._min_joint = joint
                    self._min_body = a.body_line
                    self._exit_streak = 0
            else:
                self._enter_streak = 0
                self._enter_t0 = None
            return None

        duration = t - self._t0
        if duration > self.cfg["max_rep_sec"]:
            self.abort()
            return None
        self._min_joint = min(self._min_joint, joint)
        self._min_body = min(self._min_body, a.body_line)
        if joint <= self.cfg[self.up_key]:
            self._exit_streak = 0
            return None
        self._exit_streak += 1
        if self._exit_streak < exit_confirm_frames:
            return None

        event = None
        if duration >= self.cfg["min_rep_sec"] - _EPS:
            event = self._judge(a, duration)
        self.abort()
        self._armed = True  # 방금 완전히 편 자세를 확인했다
        if event is not None and cooldown_sec > 0.0:
            self._cooldown_until = t + cooldown_sec
        return event


class SquatFSM(_RepFSM):
    """STAND → DESCENT → STAND (§6.6)."""

    exercise = "squat"
    initial_state = "STAND"
    active_state = "DESCENT"
    up_key = "stand_deg"

    def _joint(self, a: FrameAngles) -> float:
        return a.knee

    def _judge(self, a: FrameAngles, duration: float) -> ExerciseEvent | None:
        knee = self._min_joint
        if knee <= self.cfg["down_deg"] + self.tol:
            self.count += 1
            code = "OK"
        elif knee <= self.cfg["shallow_max_deg"]:
            code = "SQUAT_DEPTH"
        else:
            return None  # 시도가 아닌 흔들림
        s = self.scoring
        score = 100.0 - s["knee_penalty_per_deg"] * max(0.0, knee - s["ideal_knee_deg"])
        angles = {"knee": knee, "elbow": a.elbow, "body_line": a.body_line}
        return self._event(code, score, duration, angles, squat_down_deg=self.cfg["down_deg"])


class PushupFSM(_RepFSM):
    """READY → DOWN → READY (§6.7). 판정 우선순위: BODY_LINE > INCOMPLETE_REP > OK."""

    exercise = "pushup"
    initial_state = "READY"
    active_state = "DOWN"
    up_key = "ready_deg"

    def _joint(self, a: FrameAngles) -> float:
        return a.elbow

    def _can_start(self, a: FrameAngles) -> bool:
        return a.incline_torso <= self.cfg["max_torso_incline_deg"]

    def _judge(self, a: FrameAngles, duration: float) -> ExerciseEvent | None:
        elbow, body = self._min_joint, self._min_body
        deep_enough = elbow <= self.cfg["down_deg"] + self.tol
        if not deep_enough and elbow > self.cfg["shallow_max_deg"]:
            return None
        if body < self.cfg["body_line_min_deg"] - self.tol:
            code = "BODY_LINE"
        elif not deep_enough:
            code = "INCOMPLETE_REP"
        else:
            self.count += 1
            code = "OK"
        s = self.scoring
        score = (
            100.0
            - s["elbow_penalty_per_deg"] * max(0.0, elbow - s["ideal_elbow_deg"])
            - s["body_penalty_per_deg"] * max(0.0, s["ideal_body_line_deg"] - body)
        )
        angles = {"knee": a.knee, "elbow": elbow, "body_line": body}
        return self._event(
            code,
            score,
            duration,
            angles,
            pushup_down_deg=self.cfg["down_deg"],
            body_line_min_deg=self.cfg["body_line_min_deg"],
        )


class PlankFSM(_ExerciseFSM):
    """OUT / HOLD / SAG (§6.8). count는 tick 순번, hold_sec은 누적 유지 시간."""

    exercise = "plank"
    initial_state = "OUT"

    def __init__(self, cfg, tolerance_deg, feedback, scoring=None, max_dt_sec: float = 0.25):
        super().__init__(cfg, tolerance_deg, feedback, scoring)
        self.max_dt_sec = float(max_dt_sec)
        self.reset()

    def reset(self) -> None:
        self.state = "OUT"
        self.count = 0
        self.hold_sec = 0.0
        self._tick_acc = 0.0
        self._body_sum = 0.0
        self._body_n = 0
        self._last_t: float | None = None
        self._last_tick_t: float | None = None  # 직전 tick 또는 플랭크 시작 시각
        self._clear_sag()

    def _clear_sag(self) -> None:
        self._sag_time = 0.0
        self._sag_next = self.cfg["sag_invalid_sec"]
        self._sag_min_body = math.inf

    def on_no_pose(self, t: float) -> None:
        # 한두 프레임 놓친 것으로 붕괴 시간이 지워지지 않게, 시간만 멈춘다.
        self.state = "OUT"
        self._last_t = t

    def abort(self) -> None:
        self.state = "OUT"
        self._clear_sag()

    def update(self, a: FrameAngles, t: float) -> ExerciseEvent | None:
        dt = 0.0 if self._last_t is None else min(max(0.0, t - self._last_t), self.max_dt_sec)
        self._last_t = t

        if a.incline_body > self.cfg["max_body_incline_deg"]:
            self.state = "OUT"
            self._clear_sag()
            return None

        if self.state == "OUT":
            dt = 0.0  # 직전 구간은 플랭크 자세가 아니었으므로 세지 않는다
        if self._last_tick_t is None:
            self._last_tick_t = t

        if a.body_line >= self.cfg["body_line_min_deg"] - self.tol:
            return self._hold(a, t, dt)
        return self._sag(a, dt)

    def _hold(self, a: FrameAngles, t: float, dt: float) -> ExerciseEvent | None:
        if self.state != "HOLD":
            self._clear_sag()
            self.state = "HOLD"
        self.hold_sec += dt
        self._tick_acc += dt
        self._body_sum += a.body_line
        self._body_n += 1
        if self._tick_acc < self.cfg["tick_sec"] - _EPS:
            return None

        self._tick_acc = max(0.0, self._tick_acc - self.cfg["tick_sec"])
        self.count += 1
        duration = t - self._last_tick_t
        self._last_tick_t = t
        mean_body = self._body_sum / self._body_n
        self._body_sum, self._body_n = 0.0, 0
        return self._plank_event("OK", a, mean_body, duration)

    def _sag(self, a: FrameAngles, dt: float) -> ExerciseEvent | None:
        self.state = "SAG"
        self._sag_time += dt
        self._sag_min_body = min(self._sag_min_body, a.body_line)
        if self._sag_time < self._sag_next - _EPS:
            return None
        self._sag_next += self.cfg["sag_repeat_sec"]
        return self._plank_event("PLANK_SAG", a, self._sag_min_body, self._sag_time)

    def _plank_event(
        self, code: str, a: FrameAngles, body: float, duration: float
    ) -> ExerciseEvent:
        s = self.scoring
        score = 100.0 - s["body_penalty_per_deg"] * max(0.0, s["ideal_body_line_deg"] - body)
        return self._event(
            code,
            score,
            duration,
            {"knee": a.knee, "elbow": a.elbow, "body_line": body},
            hold_sec=self.hold_sec,
            body_line_min_deg=self.cfg["body_line_min_deg"],
        )


# --------------------------------------------------------------------------- #
# MediaPipe Tasks API 래퍼
# --------------------------------------------------------------------------- #


def build_landmarker(model_path: str, pose_cfg: dict | None = None):
    """VIDEO 모드 PoseLandmarker를 생성해 반환한다 (§6.2, mp.solutions 미사용)."""
    path = Path(model_path)
    if not path.is_file():
        raise FileNotFoundError(f"pose model not found: {path}")

    import mediapipe as mp

    cfg = pose_cfg or {}
    vision = mp.tasks.vision
    options = vision.PoseLandmarkerOptions(
        # model_asset_path는 Windows에서 한글이 포함된 경로를 열지 못하므로 버퍼로 넘긴다.
        base_options=mp.tasks.BaseOptions(model_asset_buffer=path.read_bytes()),
        running_mode=vision.RunningMode.VIDEO,
        num_poses=int(cfg.get("num_poses", 1)),
        min_pose_detection_confidence=float(cfg.get("min_pose_detection_confidence", 0.5)),
        min_pose_presence_confidence=float(cfg.get("min_pose_presence_confidence", 0.5)),
        min_tracking_confidence=float(cfg.get("min_tracking_confidence", 0.5)),
    )
    return vision.PoseLandmarker.create_from_options(options)


class PoseEstimator:
    """BGR 프레임 → 33개 정규화 랜드마크."""

    def __init__(self, model_path: str, pose_cfg: dict | None = None):
        self._landmarker = build_landmarker(model_path, pose_cfg)
        import mediapipe as mp

        self._mp = mp

    def detect(self, bgr_frame, timestamp_ms: int) -> list | None:
        """timestamp_ms는 호출마다 반드시 증가해야 한다(VIDEO 모드 제약)."""
        import numpy as np

        rgb = np.ascontiguousarray(bgr_frame[:, :, ::-1])
        image = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb)
        result = self._landmarker.detect_for_video(image, int(timestamp_ms))
        return result.pose_landmarks[0] if result.pose_landmarks else None

    def close(self) -> None:
        if self._landmarker is not None:
            self._landmarker.close()
            self._landmarker = None


# --------------------------------------------------------------------------- #
# 묶음
# --------------------------------------------------------------------------- #


class PoseAnalyzer:
    """측면 선택 + 각도 + 중앙값 필터 + EMA + 현재 모드 FSM. 한 스레드에서만 사용한다."""

    def __init__(self, settings: dict):
        pose = settings["pose"]
        ex = settings["exercise"]
        scoring = ex.get("scoring", {})
        self.tolerance_deg = max(0.0, float(ex.get("tolerance_deg", 0.0)))
        common = (self.tolerance_deg, ex["feedback"])

        self.selector = SideSelector(pose["side_switch_margin"], pose["min_side_visibility_mean"])
        self.smoother = AngleSmoother(pose["ema_alpha"])
        self.min_joint_visibility = float(pose.get("min_joint_visibility", 0.0))
        self._median = AngleMedianFilter(int(pose.get("median_window", 1)))
        self._active_side: str | None = None  # 필터에 쌓인 각도가 어느 쪽 것인지
        self.no_pose_reset_sec = float(pose["no_pose_reset_sec"])
        self._fsms: dict[str, _ExerciseFSM] = {
            "squat": SquatFSM(ex["squat"], *common, scoring.get("squat")),
            "pushup": PushupFSM(ex["pushup"], *common, scoring.get("pushup")),
            "plank": PlankFSM(
                ex["plank"], *common, scoring.get("plank"), max_dt_sec=pose["max_dt_sec"]
            ),
        }
        self.mode = "none"
        self.last_angles: FrameAngles | None = None  # 마지막 프레임의 EMA 각도 (NO_POSE면 None)
        self.last_event: ExerciseEvent | None = None
        self._no_pose_since: float | None = None
        self.set_mode(settings.get("stage_sync", {}).get("default_exercise", "squat"))

    @property
    def fsm(self) -> _ExerciseFSM | None:
        return self._fsms.get(self.mode)

    @property
    def count(self) -> int:
        return self.fsm.count if self.fsm else 0

    @property
    def hold_sec(self) -> float:
        return self.fsm.hold_sec if self.fsm else 0.0

    @property
    def state(self) -> str:
        return self.fsm.state if self.fsm else "-"

    def set_mode(self, exercise: str) -> None:
        if exercise not in MODES:
            raise ValueError(f"unknown exercise mode: {exercise!r}")
        self.mode = exercise
        self.reset()

    def set_tolerance(self, deg: float) -> None:
        """허용 각도를 바꾼다. 카운터와 진행 중인 동작은 그대로 둔다."""
        value = float(deg)
        if not math.isfinite(value):
            raise ValueError(f"tolerance must be finite: {deg!r}")
        self.tolerance_deg = max(0.0, value)
        for fsm in self._fsms.values():
            fsm.tol = self.tolerance_deg

    def reset(self) -> None:
        """현재 운동의 카운터·누적 시간·FSM·필터를 초기화한다."""
        if self.fsm:
            self.fsm.reset()
        self._reset_filters()
        self.last_event = None
        self._no_pose_since = None

    def _reset_filters(self) -> None:
        self._median.reset()
        self.smoother.reset()
        self._active_side = None

    def _required_joints_visible(self, landmarks: Sequence[Any], side: str) -> bool:
        if self.min_joint_visibility <= 0:
            return True
        return all(
            float(getattr(landmarks[LANDMARKS[side][joint]], "visibility", None) or 0.0)
            >= self.min_joint_visibility
            for joint in REQUIRED_JOINTS.get(self.mode, ())
        )

    def process_landmarks(
        self, landmarks: Sequence[Any] | None, w: int, h: int, t: float
    ) -> ExerciseEvent | None:
        locked = isinstance(self.fsm, _RepFSM) and self.fsm.state == self.fsm.active_state
        side = self.selector.select(landmarks, locked=locked)[0] if landmarks else None
        if side is None or not self._required_joints_visible(landmarks, side):
            return self._no_pose(t)
        if self._active_side is not None and side != self._active_side:
            self._reset_filters()  # 반대쪽 관절 각도와 섞지 않는다
        self._active_side = side
        raw = compute_angles(landmarks, side, w, h)
        values = {key: getattr(raw, key) for key in ANGLE_KEYS}
        if not all(math.isfinite(v) for v in values.values()):
            return self._no_pose(t)
        # visible은 설정값(min_side_visibility_mean) 기준인 selector의 판단을 따른다.
        smoothed = self.smoother.update(self._median.update(values))
        return self.process_angles(replace(raw, **smoothed, visible=True), t)

    def process_angles(self, a: FrameAngles, t: float) -> ExerciseEvent | None:
        """이미 스무딩된 각도를 FSM에 전달한다(중앙값·EMA 미적용, 테스트용 진입점)."""
        if not a.visible:
            return self._no_pose(t)
        self._no_pose_since = None
        self.last_angles = a
        event = self.fsm.update(a, t) if self.fsm else None
        if event is not None:
            self.last_event = event
        return event

    def _no_pose(self, t: float) -> None:
        self.last_angles = None
        if self._no_pose_since is None:
            self._no_pose_since = t
        if self.fsm:
            self.fsm.on_no_pose(t)
        if t - self._no_pose_since >= self.no_pose_reset_sec:
            if self.fsm:
                self.fsm.abort()
            self._reset_filters()  # 오래된 자세를 새 자세와 섞지 않는다
        return None
