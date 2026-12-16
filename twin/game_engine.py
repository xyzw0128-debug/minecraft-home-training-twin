"""스테이지·진행·보상 판단 (순수 로직, I/O 없음 — §7).

Effect.data 규약 (실행은 mobius_twin.EffectExecutor):
  build_segment / move_segment  stage, index(1부터)
  give                          item, amount, key
  vault_add                     kind, index(0부터), total, rewards
  hud_valid                     stage, exercise, progress, goal, score, gained
  hud_invalid                   exercise, feedback_code, feedback_ko, angles
  hud_hint                      stage, expected_exercise, got
  stage_clear                   stage, next_stage, next_goal
  transition                    from(시작 시 None), to, progress, goal
  course_clear                  rewards
  status                        §5.5 스냅샷
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from . import now_iso

CLEARED = "cleared"
_EPS = 1e-9


@dataclass
class Effect:
    kind: str
    data: dict = field(default_factory=dict)


class GameEngine:
    def __init__(self, settings: dict, clock: Callable[[], float] = time.monotonic):
        self.cfg = settings["game"]
        self.stages = self.cfg["stages"]
        self.order = self.cfg["stage_order"]
        self.difficulties = self.cfg["difficulties"]
        # 설정에서 직접 보정한 허용 각도는 난이도를 바꿔도 줄어들지 않는다.
        self._base_tolerance = float(settings["exercise"]["tolerance_deg"])
        self._apply_difficulty(self.cfg["default_difficulty"])
        self._clock = clock
        self._seen: set = set()
        self._seen_order: deque = deque()
        self._reset()

    def _reset(self) -> None:
        self.rewards: dict[str, int] = {"coal": 0, "iron": 0, "diamond": 0}
        self._last_hint_at: float | None = None
        self._enter_stage(self.order[0])

    def _apply_difficulty(self, name: str) -> None:
        if name not in self.difficulties:
            raise ValueError(f"unknown difficulty: {name!r}")
        self.difficulty = name
        self.tolerance_deg = max(self._base_tolerance, float(self.difficulty_cfg["tolerance_deg"]))

    def _enter_stage(self, stage: str) -> None:
        """스테이지별 진행 상태를 초기화한다."""
        self.stage = stage
        cleared = stage == CLEARED
        self.progress = 1.0 if cleared else 0.0
        self.goal = self.current_stage_goal(stage)
        self.segment_index = 0

    # ---- 공개 API -----------------------------------------------------------
    def start(self) -> list[Effect]:
        """처음 상태로 되돌리고 초기 보스바·광장 복귀와 status 를 낸다. 난이도는 유지한다.

        중복 제거 이력은 지우지 않는다 (이전 세션의 CIN 이 다시 와도 무시).
        """
        self._reset()
        return [self._transition(None), self._status()]

    @property
    def difficulty_cfg(self) -> dict:
        return self.difficulties[self.difficulty]

    def current_stage_goal(self, stage: str) -> float:
        """현재 난이도에서 스테이지 목표."""
        return 1.0 if stage == CLEARED else float(self.difficulty_cfg["goals"][stage])

    def set_difficulty(self, name: str) -> list[Effect]:
        """난이도를 바꾸고 코스를 처음부터 다시 시작한다."""
        self._apply_difficulty(name)
        return self.start()

    def cycle_difficulty(self) -> tuple[str, list[Effect]]:
        """difficulty_order 의 다음 난이도로 바꾼다 (마지막 다음은 처음)."""
        order = self.cfg["difficulty_order"]
        name = order[(order.index(self.difficulty) + 1) % len(order)]
        return name, self.set_difficulty(name)

    def mark_seen(self, ri: str | None) -> None:
        """트윈 시작 전에 이미 있던 CIN 을 처리 대상에서 뺀다."""
        if ri:
            self._is_duplicate({}, ri)

    def handle_event(self, payload: dict, ri: str | None = None) -> list[Effect]:
        if self._is_duplicate(payload, ri) or self.stage == CLEARED:
            return []
        cfg = self.stages[self.stage]
        if payload["exercise"] != cfg["exercise"]:
            return self._mismatch_hint(payload["exercise"], cfg["exercise"])

        effects: list[Effect] = []
        if payload["valid"] and payload["event_type"] in ("rep", "plank_tick"):
            self._apply_valid(payload, cfg, effects)
        else:
            self._apply_invalid(payload, effects)

        if self.progress >= self.goal - _EPS:
            effects += self._clear_stage()
        if effects[-1].kind != "status":
            effects.append(self._status())
        return effects

    def snapshot(self) -> dict:
        """/exercise_status CIN 의 con (§5.5)."""
        return {
            "stage": self.stage,
            "expected_exercise": ("none" if self.stage == CLEARED
                                  else self.stages[self.stage]["exercise"]),
            "stage_progress": float(self.progress),
            "stage_goal": float(self.goal),
            "rewards": dict(self.rewards),
            "difficulty": self.difficulty,
            "tolerance_deg": float(self.tolerance_deg),
            "timestamp": now_iso(),
        }

    # ---- 유효 / 불인정 --------------------------------------------------------
    def _apply_valid(self, payload: dict, cfg: dict, effects: list[Effect]) -> None:
        before = self.progress
        self.progress += float(cfg["tick_sec"]) if cfg["unit"] == "sec" else 1.0
        # 세그먼트 수는 고정이므로 난이도 목표에 대한 진행 비율만큼 짓는다 (normal 은 1:1).
        target = min(cfg["segments"], math.floor(
            (self.progress + _EPS) * cfg["segments"] / self.current_stage_goal(self.stage)))
        for index in range(self.segment_index + 1, target + 1):
            where = {"stage": self.stage, "index": index}
            effects += [Effect("build_segment", dict(where)), Effect("move_segment", dict(where))]
        self.segment_index = max(self.segment_index, target)
        gained = self._reward(before, cfg["reward"], effects)
        effects.append(Effect("hud_valid", {
            "stage": self.stage, "exercise": payload["exercise"], "progress": self.progress,
            "goal": self.goal, "score": payload.get("score", 0), "gained": gained}))

    def _reward(self, before: float, reward: dict, effects: list[Effect]) -> dict[str, int]:
        if reward["mode"] == "every_sec":
            every = float(reward["every_sec"])
            times = int((self.progress + _EPS) // every) - int((before + _EPS) // every)
        else:
            times = 1
        amount = times * int(reward["amount"])
        if amount <= 0:
            return {}
        key = reward["status_key"]
        effects.append(Effect("give", {"item": reward["item"], "amount": amount, "key": key}))
        for _ in range(amount):
            index = self.rewards[key]
            self.rewards[key] = index + 1
            effects.append(Effect("vault_add", {
                "kind": key, "index": index, "total": index + 1, "rewards": dict(self.rewards)}))
        return {key: amount}

    def _apply_invalid(self, payload: dict, effects: list[Effect]) -> None:
        effects.append(Effect("hud_invalid", {
            "exercise": payload["exercise"],
            "feedback_code": payload.get("feedback_code", ""),
            "feedback_ko": payload.get("feedback_ko", ""),
            "angles": dict(payload.get("angles") or {})}))

    # ---- 스테이지 전환 ----------------------------------------------------------
    def _clear_stage(self) -> list[Effect]:
        done = self.stage
        next_stage = self.order[self.order.index(done) + 1]
        effects = [Effect("stage_clear", {
            "stage": done, "next_stage": next_stage,
            "next_goal": self.current_stage_goal(next_stage)})]
        self._enter_stage(next_stage)
        effects.append(self._transition(done))
        if next_stage == CLEARED:
            effects.append(Effect("course_clear", {"rewards": dict(self.rewards)}))
        return effects

    def _transition(self, from_stage: str | None) -> Effect:
        return Effect("transition", {"from": from_stage, "to": self.stage,
                                     "progress": self.progress, "goal": self.goal})

    def _status(self) -> Effect:
        return Effect("status", self.snapshot())

    # ---- 기타 -----------------------------------------------------------------
    def _mismatch_hint(self, got: str, expected: str) -> list[Effect]:
        now = self._clock()
        if (self._last_hint_at is not None
                and now - self._last_hint_at < self.cfg["mismatch_hint_cooldown_sec"]):
            return []
        self._last_hint_at = now
        return [Effect("hud_hint", {"stage": self.stage, "expected_exercise": expected,
                                    "got": got})]

    def _is_duplicate(self, payload: dict, ri: str | None) -> bool:
        key = ri or tuple(payload.get(k) for k in ("exercise", "event_type", "count", "timestamp"))
        if key in self._seen:
            return True
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > self.cfg["dedupe_window"]:
            self._seen.discard(self._seen_order.popleft())
        return False
