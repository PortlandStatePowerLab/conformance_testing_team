"""Stop rules that decide when a water draw is complete.

Each draw type (volume, cut-in, temp drop with its setpoint / peak / cutoff
variants) gets a small rule object that observes logged sensor samples. The
draw loop, hardware and output writing live in ``water_draw_monitor``; the
safety stops shared by every draw (stop request, max runtime) live there too.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Optional

from software.sensors import SensorSnapshot


TEMP_ARM_MARGIN_F = 0.1
TEMP_CONFIRMATION_SAMPLES = 20
MAX_INVALID_TEMP_SAMPLES = 20
TEMPERATURE_COMPARISON_EPSILON_F = 1e-6
# DOE first-hour rating records outlet temperature from 15 s after a draw starts;
# the "peak" stop rule takes T*max,i from those samples.
PEAK_START_SECONDS = 15.0
STOP_RULE_SETPOINT = "setpoint"
STOP_RULE_PEAK = "peak"
# DOE FHR final draw at one hour: run at least 30 s, then stop at the first outlet
# reading at or below the previous draw's cut-off temperature (T*min,n-1).
STOP_RULE_CUTOFF = "cutoff"
FINAL_DRAW_MIN_SECONDS = 30.0

STOP_REASON_TARGET_REACHED = "target_reached"
STOP_REASON_TEMPERATURE_THRESHOLD = "temperature_threshold_reached"
STOP_REASON_MAX_RUNTIME = "max_runtime"
STOP_REASON_TIME_LIMIT = "time_limit_reached"

ArmedCallback = Callable[[float, float], None]


def temperature_arm_threshold_f(temp_set_f: float, temp_drop_f: float) -> float:
    """Return the unrounded temperature that arms Temp Drop shutdown logic."""
    return temp_set_f - temp_drop_f + TEMP_ARM_MARGIN_F


def _at_or_below(temperature_f: float, limit_f: float) -> bool:
    return temperature_f <= limit_f + TEMPERATURE_COMPARISON_EPSILON_F


class StopRule:
    """A draw with no completion rule; it runs until a safety stop (Cut-In)."""

    #: Whether a failed sensor read counts as an invalid sample instead of
    #: aborting the draw.
    tolerates_sensor_errors = False
    #: Reaching max runtime ends the draw with this reason.
    max_runtime_reason = STOP_REASON_MAX_RUNTIME
    #: Whether reaching max runtime counts as a successful draw.
    max_runtime_is_success = False

    @property
    def sensor_unavailable(self) -> bool:
        """True once too many invalid temperature samples were seen."""
        return False

    def record_invalid_sample(self) -> bool:
        """Count a failed sensor read; return True when the sensor is unavailable."""
        raise NotImplementedError("only temperature rules tolerate sensor errors")

    def observe(self, snapshot: SensorSnapshot, elapsed_seconds: float) -> None:
        """Update rule state from one logged sample."""

    def completion_reason(self, volume_gal: float) -> Optional[str]:
        """Return the stop reason when the draw is complete, else None."""
        return None

    def ready_stop_temp_f(self) -> Optional[float]:
        """Stop temperature known before the draw starts (WATER_DRAW_READY)."""
        return None

    def stopped_fields(self) -> dict[str, Any]:
        """Rule-specific fields of the WATER_DRAW_STOPPED record, in order."""
        return {
            "peak_hot_temp_f": None,
            "stop_temp_f": None,
            "exceeded_cutoff_in_min_run": None,
        }


class VolumeStopRule(StopRule):
    """Stop once the integrated volume reaches the target."""

    def __init__(self, target_gal: float) -> None:
        self.target_gal = target_gal

    def completion_reason(self, volume_gal: float) -> Optional[str]:
        if volume_gal >= self.target_gal:
            return STOP_REASON_TARGET_REACHED
        return None


class TemperatureStopRule(StopRule):
    """Shared Temp Drop behavior: invalid-sample counting and confirmation count."""

    tolerates_sensor_errors = True
    max_runtime_reason = STOP_REASON_TIME_LIMIT
    max_runtime_is_success = True

    def __init__(self) -> None:
        self.invalid_temp_count = 0
        self.stop_temp_count = 0

    @property
    def sensor_unavailable(self) -> bool:
        return self.invalid_temp_count >= MAX_INVALID_TEMP_SAMPLES

    def record_invalid_sample(self) -> bool:
        self.invalid_temp_count += 1
        return self.sensor_unavailable

    def observe(self, snapshot: SensorSnapshot, elapsed_seconds: float) -> None:
        hot_temp_f = snapshot.hot_temp_f
        if not math.isfinite(hot_temp_f):
            self.record_invalid_sample()
            return
        self.invalid_temp_count = 0
        self._observe_valid(hot_temp_f, elapsed_seconds)

    def _observe_valid(self, hot_temp_f: float, elapsed_seconds: float) -> None:
        raise NotImplementedError

    def completion_reason(self, volume_gal: float) -> Optional[str]:
        if self.stop_temp_count >= TEMP_CONFIRMATION_SAMPLES:
            return STOP_REASON_TEMPERATURE_THRESHOLD
        return None


class SetpointStopRule(TemperatureStopRule):
    """Arm just above setpoint minus drop, then stop after 20 consecutive low samples."""

    def __init__(
        self, temp_set_f: float, temp_drop_f: float, on_armed: ArmedCallback
    ) -> None:
        super().__init__()
        self.arm_temp_f = temperature_arm_threshold_f(temp_set_f, temp_drop_f)
        self.stop_temp_f = temp_set_f - temp_drop_f
        self.armed = False
        self._on_armed = on_armed

    def _observe_valid(self, hot_temp_f: float, elapsed_seconds: float) -> None:
        if not self.armed and hot_temp_f >= self.arm_temp_f:
            self.armed = True
            self._on_armed(hot_temp_f, self.arm_temp_f)
        if self.armed:
            self.stop_temp_count = (
                self.stop_temp_count + 1
                if _at_or_below(hot_temp_f, self.stop_temp_f)
                else 0
            )

    def ready_stop_temp_f(self) -> Optional[float]:
        return self.stop_temp_f


class PeakStopRule(TemperatureStopRule):
    """DOE FHR: stop 20 consecutive samples at or below (peak since 15 s) minus drop."""

    def __init__(self, temp_drop_f: float) -> None:
        super().__init__()
        self.temp_drop_f = temp_drop_f
        self.peak_hot_temp_f: Optional[float] = None
        self.peak_stop_temp_f: Optional[float] = None

    def _observe_valid(self, hot_temp_f: float, elapsed_seconds: float) -> None:
        if elapsed_seconds < PEAK_START_SECONDS:
            return
        self.peak_hot_temp_f = (
            hot_temp_f if self.peak_hot_temp_f is None
            else max(self.peak_hot_temp_f, hot_temp_f)
        )
        self.peak_stop_temp_f = self.peak_hot_temp_f - self.temp_drop_f
        self.stop_temp_count = (
            self.stop_temp_count + 1
            if _at_or_below(hot_temp_f, self.peak_stop_temp_f)
            else 0
        )

    def stopped_fields(self) -> dict[str, Any]:
        return {
            "peak_hot_temp_f": self.peak_hot_temp_f,
            "stop_temp_f": self.peak_stop_temp_f,
            "exceeded_cutoff_in_min_run": None,
        }


class CutoffStopRule(TemperatureStopRule):
    """DOE FHR final draw: after 30 s, stop at the first reading at or below the cut-off."""

    def __init__(self, stop_temp_f: float) -> None:
        super().__init__()
        self.stop_temp_f = stop_temp_f
        # Whether any reading in the first 30 s exceeded the cut-off temperature;
        # if not, DOE gives the final draw zero credit.
        self.exceeded_cutoff_in_min_run = False

    def _observe_valid(self, hot_temp_f: float, elapsed_seconds: float) -> None:
        at_or_below_cutoff = _at_or_below(hot_temp_f, self.stop_temp_f)
        if elapsed_seconds < FINAL_DRAW_MIN_SECONDS:
            if not at_or_below_cutoff:
                self.exceeded_cutoff_in_min_run = True
        elif at_or_below_cutoff:
            # DOE: terminate when the outlet "first indicates" the cut-off.
            self.stop_temp_count = TEMP_CONFIRMATION_SAMPLES

    def ready_stop_temp_f(self) -> Optional[float]:
        return self.stop_temp_f

    def stopped_fields(self) -> dict[str, Any]:
        return {
            "peak_hot_temp_f": None,
            "stop_temp_f": self.stop_temp_f,
            "exceeded_cutoff_in_min_run": self.exceeded_cutoff_in_min_run,
        }


def build_stop_rule(
    *,
    draw_type: str,
    stop_rule: str,
    target_gal: Optional[float],
    temp_set_f: Optional[float],
    temp_drop_f: Optional[float],
    stop_temp_f: Optional[float],
    on_armed: ArmedCallback,
) -> StopRule:
    """Return the stop rule for already-validated draw arguments."""
    if draw_type == "volume":
        return VolumeStopRule(target_gal)
    if draw_type != "temp_drop":
        return StopRule()
    if stop_rule == STOP_RULE_CUTOFF:
        return CutoffStopRule(stop_temp_f)
    if stop_rule == STOP_RULE_PEAK:
        return PeakStopRule(temp_drop_f)
    return SetpointStopRule(temp_set_f, temp_drop_f, on_armed)


class LowFlowTimer:
    """Safety stop shared by all draws: flow below a threshold for too long."""

    def __init__(self, threshold_gpm: float, timeout_seconds: float) -> None:
        self.threshold_gpm = threshold_gpm
        self.timeout_seconds = timeout_seconds
        self.low_flow_start: Optional[float] = None

    def update(self, flow_gpm: float, sample_time: float) -> bool:
        """Record one sample; return True when low flow has lasted the timeout."""
        if not flow_gpm < self.threshold_gpm:  # also resets on a NaN reading
            self.low_flow_start = None
            return False
        if self.low_flow_start is None:
            self.low_flow_start = sample_time
            return False
        return sample_time - self.low_flow_start >= self.timeout_seconds
