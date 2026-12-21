"""Release an FHR Temp Drop draw at the heater's first cut-out after a draw.

DOE first-hour rating for heat pump water heaters with supplemental resistive
heating starts each successive draw immediately after the first of either the
compressor or the uppermost resistive element cuts out. OpState cannot tell the
heat sources apart, so element cut-out is detected from real power: the element
draws several kilowatts while the compressor draws a few hundred watts.

Compressor cut-out is detected as a fresh idle OpState (everything off). A
compressor cut-out while the element is still energized is not detected; it
appears only as a small step on top of element power.

The DOE requirement that the water above the thermostat be within the
setpoint range at cut-out is not measured; callers record it as assumed.
When a heater is known not to meet it (``element_release=False``), element
cut-out is only logged and the draw waits for compressor cut-out, as DOE
specifies for that case.
"""

from __future__ import annotations

from typing import Any

from software.runtime.draw_recovery import (
    IDLE_STATES,
    OBSERVATION_SECONDS,
    RECOVERY_TIMEOUT_SECONDS,
    RUNNING_STATES,
    STATE_FRESHNESS_SECONDS,
)

ELEMENT_ON_WATTS = 3000.0
ELEMENT_OFF_WATTS = 1500.0
CUT_OUT_DEBOUNCE_SECONDS = 5.0
# The power monitor writes at least one row per 60 s heartbeat.
POWER_FRESHNESS_SECONDS = 150.0

TRIGGER_ELEMENT_CUT_OUT = "element_cut_out"
TRIGGER_COMPRESSOR_CUT_OUT = "compressor_cut_out"


def threshold_details() -> dict[str, float]:
    return {
        "element_on_watts": ELEMENT_ON_WATTS,
        "element_off_watts": ELEMENT_OFF_WATTS,
        "cut_out_debounce_seconds": CUT_OUT_DEBOUNCE_SECONDS,
        "power_freshness_seconds": POWER_FRESHNESS_SECONDS,
    }


class FirstCutOutRelease:
    """Follow heating after a draw and release at the first cut-out.

    Phases: ``waiting_for_heat`` -> ``heating`` -> ``released``. Heating
    starts on a running OpState or element-level power. ``action`` returns
    ``"next_draw"`` once released, or ``"end_test"`` if heating never starts
    within the observation window.
    """

    def __init__(self, started: float, *, element_release: bool = True) -> None:
        self.element_release = element_release
        self.phase = "waiting_for_heat"
        self.deadline = started + OBSERVATION_SECONDS
        self.heating_deadline: float | None = None
        self.trigger: str | None = None
        self.element_on = False
        self.element_seen = False
        self._low_since: float | None = None
        self._state_at: float | None = None
        self._power_at: float | None = None
        self._last_high_watts: float | None = None
        self._low_watts: float | None = None
        self._events: list[tuple[str, dict[str, Any]]] = []

    # -- inputs ------------------------------------------------------------

    def observe_state(self, state: int, now: float) -> None:
        self._check_heating_deadline(now)
        if state not in RUNNING_STATES | IDLE_STATES:
            self._state_at = None
            return
        self._state_at = now
        if state in RUNNING_STATES:
            self._start_heating(now)
        elif self.phase == "heating":
            self._release(TRIGGER_COMPRESSOR_CUT_OUT, {"operational_state": state})

    def observe_power(self, watts: float | None, now: float) -> None:
        self._check_heating_deadline(now)
        if watts is None:
            self._power_at = None
            self._low_since = None
            return
        self._power_at = now
        if watts >= ELEMENT_ON_WATTS:
            self._low_since = None
            self._last_high_watts = watts
            if not self.element_on:
                self.element_on = True
                self.element_seen = True
                self._events.append(("element_on", {"real_power_watts": watts}))
            self._start_heating(now)
        elif watts < ELEMENT_OFF_WATTS:
            if self.element_on and self._low_since is None:
                self._low_since = now
                self._low_watts = watts
        else:
            # Between thresholds: not clearly off, so restart the debounce.
            self._low_since = None

    # -- decision ----------------------------------------------------------

    def action(self, now: float) -> str | None:
        self._check_heating_deadline(now)
        if (
            self.element_on
            and self._low_since is not None
            and self._power_fresh(now)
            and now - self._low_since >= CUT_OUT_DEBOUNCE_SECONDS
        ):
            self.element_on = False
            details = {
                "power_before_watts": self._last_high_watts,
                "power_after_watts": self._low_watts,
            }
            self._events.append(("element_cut_out", details))
            if self.phase == "heating" and self.element_release:
                self._release(TRIGGER_ELEMENT_CUT_OUT, details)
        if self.phase == "released":
            return "next_draw"
        if not self._state_fresh(now) and not self._power_fresh(now):
            if now >= self.deadline + RECOVERY_TIMEOUT_SECONDS:
                raise TimeoutError("No fresh operating state or power available for FHR draw release")
            return None
        if self.phase == "waiting_for_heat" and now >= self.deadline:
            return "end_test"
        return None

    def pop_events(self) -> list[tuple[str, dict[str, Any]]]:
        """Return and clear events (element_on, element_cut_out, released) for logging."""
        events, self._events = self._events, []
        return events

    # -- helpers -----------------------------------------------------------

    def _start_heating(self, now: float) -> None:
        if self.phase == "waiting_for_heat" and now <= self.deadline:
            self.phase = "heating"
            self.heating_deadline = now + RECOVERY_TIMEOUT_SECONDS

    def _release(self, trigger: str, details: dict[str, Any]) -> None:
        if self.phase != "heating":
            return
        self.phase = "released"
        self.trigger = trigger
        self._events.append(("released", {"trigger": trigger, **details}))

    def _check_heating_deadline(self, now: float) -> None:
        if self.phase == "heating" and self.heating_deadline is not None and now >= self.heating_deadline:
            raise TimeoutError("Water heater did not cut out within 12 hours")

    def _state_fresh(self, now: float) -> bool:
        return self._state_at is not None and now - self._state_at <= STATE_FRESHNESS_SECONDS

    def _power_fresh(self, now: float) -> bool:
        return self._power_at is not None and now - self._power_at <= POWER_FRESHNESS_SECONDS
