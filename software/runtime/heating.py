def heating_mode(current_a: float, previous: str = "standby") -> str:
    """Classify aggregate current with downward hysteresis."""
    if current_a > 19.0:
        return "combined"
    if previous == "combined" and current_a >= 18.5:
        return "combined"
    if current_a >= 16.0:
        return "element"
    if previous == "element" and current_a >= 15.5:
        return "element"
    if current_a >= 8.0:
        return "unexpected"
    if previous == "unexpected" and current_a >= 7.5:
        return "unexpected"
    if current_a >= 1.0:
        return "compressor"
    if previous == "compressor" and current_a >= 0.8:
        return "compressor"
    if current_a > 0.4:
        return "ramp"
    if previous == "ramp" and current_a >= 0.35:
        return "ramp"
    if current_a >= 0.2:
        return "fan"
    if previous == "fan" and current_a >= 0.15:
        return "fan"
    return "standby"


