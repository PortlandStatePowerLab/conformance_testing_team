"""Track CTA operational states while a Cut-in water draw runs."""

from __future__ import annotations




class CutInStateError(RuntimeError):
    """Raised when Cut-in OpState tolerance is exhausted."""


class CutInStateTracker:
    FAILURE_LIMIT = 3

    def __init__(self, *, cut_in_state: int, cut_out_state: int) -> None:
        self.cut_in_state = cut_in_state
        self.cut_out_state = cut_out_state
        self.phase = "waiting_for_cta"
        self.consecutive_fives = 0
        self.consecutive_read_failures = 0
        self.consecutive_unexpected = 0

    def cta_completed(self) -> None:
        if self.phase == "waiting_for_cta":
            self.phase = "waiting_for_initial_cut_out"

    def read_failed(self) -> None:
        if self.phase in {"waiting_for_cta", "complete"}:
            return
        self.consecutive_read_failures += 1
        if self.consecutive_read_failures >= self.FAILURE_LIMIT:
            raise CutInStateError("three consecutive OpState read failures")

    def observe(self, state: int) -> str | None:
        if self.phase in {"waiting_for_cta", "complete"}:
            return None
        self.consecutive_read_failures = 0
        if state == 5:
            self.consecutive_fives += 1
            self.consecutive_unexpected = 0
            if self.consecutive_fives >= self.FAILURE_LIMIT:
                raise CutInStateError("three consecutive OpState 5 readings")
            return None

        self.consecutive_fives = 0
        target = (
            self.cut_out_state
            if self.phase in {"waiting_for_initial_cut_out", "recovering_to_cut_out"}
            else self.cut_in_state
        )
        hold_states = {
            "waiting_for_initial_cut_out": {0, 1, self.cut_in_state},
            "drawing_to_cut_in": {self.cut_out_state},
            "recovering_to_cut_out": {self.cut_in_state},
        }[self.phase]
        if state == target:
            self.consecutive_unexpected = 0
            if self.phase == "waiting_for_initial_cut_out":
                self.phase = "drawing_to_cut_in"
                return "start_draw"
            if self.phase == "drawing_to_cut_in":
                self.phase = "recovering_to_cut_out"
                return "stop_draw"
            self.phase = "complete"
            return "complete"
        if state in hold_states:
            self.consecutive_unexpected = 0
            return None

        self.consecutive_unexpected += 1
        if self.consecutive_unexpected >= self.FAILURE_LIMIT:
            raise CutInStateError("three consecutive unexpected OpState readings")
        return None
