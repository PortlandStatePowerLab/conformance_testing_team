"""ACS37800 power-chip register access and measurement conversion.

Reads the ACS37800 RMS and power registers over I2C and converts the raw
codes into engineering units using a station calibration dictionary. Loading
and capturing that calibration lives in ``acs37800_calibration``.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

from software.station.station_hardware_map import ACS37800_I2C_ADDR

# 32-bit little-endian registers
REG_VRMS_REGISTER = 0x20   # [15:0]=VRMS(u16), [31:16]=IRMS(u16) <-- datasheets says signed but it is wrong
REG_POWER_REGISTER = 0x21 # [15:0]=PACTIVE(s16) <-- real power, [31:16]=PIMAG(u16) <-- reactive power
REG_POWER_FACTOR_REGISTER = 0x22 # [15:0]=PAPPARRENT(u16) <-- apparent power, [26:16]=PF(11b signed) <-- power factor, 
                                 # bit27 posangle <-- leading(0)/lagging(1), bit28 pospf <-- positive(consuming)/negative(generating) power factor

# Noise floors (tune if needed)
# These prevent "ghost" readings when VINP/inputs float (chip powered but mains/load removed)
NOISE_FLOOR_VRMS_CODES = 300    # raw codes near baseline treated as 0V
NOISE_FLOOR_IRMS_CODES = 80     # raw codes near baseline treated as 0A
NOISE_FLOOR_V_VOLTS    = 5.0    # Vrms below this -> show 0.0
NOISE_FLOOR_I_AMPS     = 0.02   # Irms below this -> show 0.0

# Power sign handling:
# If you want consumed power always positive, keep POWER_ABS=True
POWER_ABS = True

# Current-channel trim registers read by get_power_chip_calibration. Both hold
# QVO_FINE [8:0] (signed offset trim), SNS_FINE [18:9] (signed fine gain trim)
# and CRS_SNS [21:19] (coarse gain code); the shadow copy is what the chip uses.
REG_EEPROM_CURRENT_TRIM = 0x0B
REG_SHADOW_CURRENT_TRIM = 0x1B

# Power outputs are fixed-point fractions of full scale: PACTIVE is signed Q15,
# PIMAG and PAPPARENT are unsigned Q16; RMS codes are 16-bit.
RMS_FULL_SCALE_CODES = 2**16
SIGNED_POWER_FULL_SCALE = float(2**15)
UNSIGNED_POWER_FULL_SCALE = float(2**16)

# ACS37800 register names (reference tables used by the diagnostics)
EEPROM_REGISTERS = {
    0x0B: "EEPROM_CURRENT_TRIM_AVERAGING",
    0x0C: "EEPROM_VOLTAGE_OFFSET_AVERAGING",
    0x0D: "EEPROM_PHASE_DELAY_OVERCURRENT",
    0x0E: "EEPROM_VOLTAGE_EVENTS_ZERO_CROSSING",
    0x0F: "EEPROM_RMS_WINDOW_DIO_I2C",
}

SHADOW_REGISTERS = {
    0x1B: "SHADOW_CURRENT_TRIM_AVERAGING",
    0x1C: "SHADOW_VOLTAGE_OFFSET_AVERAGING",
    0x1D: "SHADOW_PHASE_DELAY_OVERCURRENT",
    0x1E: "SHADOW_VOLTAGE_EVENTS_ZERO_CROSSING",
    0x1F: "SHADOW_RMS_WINDOW_DIO_I2C",
}

LIVE_REGISTERS = {
    0x20: "VRMS_IRMS",
    0x21: "PACTIVE_PIMAG",
    0x22: "PAPPARENT_PFACTOR_FLAGS",
    0x25: "NUMPTSOUT",
    0x26: "RMS_AVERAGE_STAGE_1",
    0x27: "RMS_AVERAGE_STAGE_2",
    0x28: "PACTIVE_AVERAGE_STAGE_1",
    0x29: "PACTIVE_AVERAGE_STAGE_2",
    0x2A: "VCODES_ICODES",
    0x2C: "PINSTANT",
    0x2D: "STATUS_FLAGS",
}


def get_integer_from_u16(x: int) -> int:
    """Convert an integer to an unsigned 16-bit value.

    This masks the input to the lower 16 bits and returns the result.
    Used to parse unsigned register fields from the 32-bit device registers.
    """
    return x & 0xFFFF

def get_integer_from_s16(x: int) -> int:
    """Convert an integer to a signed 16-bit value.

    This masks the input to 16 bits and applies two's complement
    conversion so negative raw register values are returned correctly.
    """
    x &= 0xFFFF
    return x - 0x10000 if (x & 0x8000) else x

def get_32_bit_little_endian(bus: Any, reg: int) -> Optional[int]:
    """Read a 32-bit little-endian register from the ACS37800 sensor.

    Returns the combined 32-bit value or None if the I2C transaction fails.
    """
    try:
        b = bus.read_i2c_block_data(ACS37800_I2C_ADDR, reg, 4)
    except Exception:
        return None
    return b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)

def get_power_factor_from_11bit_register(raw_power_factor_bits: int) -> float:
    """Decode the ACS37800 power-factor field from its 11-bit register value.

    The chip stores power factor as a signed 11-bit value with 10 fractional
    bits, so the decoded result is approximately in the range -1.0 to +1.0.
    """
    decoded_value = raw_power_factor_bits & 0x7FF
    if decoded_value & 0x400:
        decoded_value -= 0x800
    return decoded_value / (2**10)



class _MeasurementFields(NamedTuple):
    """Raw fields unpacked from the three measurement registers (0x20-0x22)."""

    vrms_raw: int
    irms_raw: int
    real_power_raw: int
    pimag_raw: int
    papparent_raw: int
    power_factor: float
    posangle: int
    pospp: int


def _read_measurement_fields(bus: Any) -> Optional[_MeasurementFields]:
    """Read registers 0x20, 0x21 and 0x22 (always all three) and unpack them."""
    raw_rms_register = get_32_bit_little_endian(bus, REG_VRMS_REGISTER)
    raw_power_register = get_32_bit_little_endian(bus, REG_POWER_REGISTER)
    raw_power_factor_register = get_32_bit_little_endian(bus, REG_POWER_FACTOR_REGISTER)
    if (raw_rms_register is None) or (raw_power_register is None) or (raw_power_factor_register is None):
        return None

    pf_11bit = (raw_power_factor_register >> 16) & 0x7FF
    return _MeasurementFields(
        vrms_raw=get_integer_from_u16(raw_rms_register),
        irms_raw=get_integer_from_u16(raw_rms_register >> 16),
        real_power_raw=get_integer_from_s16(get_integer_from_u16(raw_power_register)),
        pimag_raw=get_integer_from_u16(raw_power_register >> 16),
        papparent_raw=get_integer_from_u16(raw_power_factor_register),
        power_factor=get_power_factor_from_11bit_register(pf_11bit),
        posangle=(raw_power_factor_register >> 27) & 0x1,
        pospp=(raw_power_factor_register >> 28) & 0x1,
    )


def get_raw_power_register_data(bus: Any) -> Optional[dict[str, Any]]:
    """Extract all 8 raw sensor values from the ACS37800 registers.

    Reads the three 32-bit registers and unpacks all available fields:
    - VRMS (bits 15:0 of 0x20) - unsigned voltage
    - IRMS (bits 31:16 of 0x20) - unsigned current <-- datasheets says signed but it is wrong
    - PACTIVE (bits 15:0 of 0x21) - signed real power
    - PIMAG (bits 31:16 of 0x21) - unsigned reactive power
    - PAPPARENT (bits 15:0 of 0x22) - unsigned apparent power
    - PFACTOR (bits 26:16 of 0x22) - 11-bit signed, decoded to ~[-1.0, +1.0] power factor
    - POSANGLE (bit 27 of 0x22) - 0=current leading, 1=current lagging angle
    - POSPP (bit 28 of 0x22) - 0=power generated, 1=power consumed

    Returns a dictionary with all raw values, or None if I2C read fails.
    """
    fields = _read_measurement_fields(bus)
    if fields is None:
        return None
    return {
        "vrms_raw": fields.vrms_raw,
        "irms_raw": fields.irms_raw,
        "real_power_raw": fields.real_power_raw,
        "pimag_raw": fields.pimag_raw,
        "papparent_raw": fields.papparent_raw,
        "power_factor": fields.power_factor,
        "posangle": fields.posangle,
        "pospp": fields.pospp,
    }


def _sign_extend(value: int, width: int) -> int:
    """Interpret the low ``width`` bits of value as two's complement."""
    value &= (1 << width) - 1
    return value - (1 << width) if value & (1 << (width - 1)) else value


def _decode_current_trim(register_value: int) -> dict[str, int]:
    """Decode QVO_FINE, SNS_FINE and CRS_SNS from a 0x0B / 0x1B value."""
    return {
        "qvo_fine": _sign_extend(register_value, 9),
        "sns_fine": _sign_extend(register_value >> 9, 10),
        "crs_sns": (register_value >> 19) & 0b111,
    }


def get_power_chip_calibration(bus: Any) -> Optional[dict[str, dict[str, int]]]:
    """Read the ACS37800 current-channel trim from EEPROM and shadow registers.

    Returns ``{"eeprom": {...}, "shadow": {...}}``, each holding the signed
    ``qvo_fine`` and ``sns_fine`` trims and the ``crs_sns`` coarse gain code,
    or None if an I2C read fails. The shadow values are the ones in effect;
    they differ from the EEPROM only after a volatile shadow write.
    """
    eeprom_value = get_32_bit_little_endian(bus, REG_EEPROM_CURRENT_TRIM)
    shadow_value = get_32_bit_little_endian(bus, REG_SHADOW_CURRENT_TRIM)
    if eeprom_value is None or shadow_value is None:
        return None

    return {
        "eeprom": _decode_current_trim(eeprom_value),
        "shadow": _decode_current_trim(shadow_value),
    }


def _raw_measurement_dict(
    fields: _MeasurementFields, vrms_raw: int, irms_raw: int
) -> dict[str, Any]:
    return {
        "voltage_rms_raw": vrms_raw,
        "current_rms_raw": irms_raw,
        "real_power_raw": fields.real_power_raw,
        "reactive_power_raw": fields.pimag_raw,
        "apparent_power_raw": fields.papparent_raw,
        "power_factor": fields.power_factor,
    }


def read_raw_measurement_values(bus: Any) -> Optional[dict[str, Any]]:
    """Read raw sensor registers without calibration, clamping, or scaling."""
    fields = _read_measurement_fields(bus)
    if fields is None:
        return None
    return _raw_measurement_dict(fields, fields.vrms_raw, fields.irms_raw)


def _clamp_to_offset(raw_code: int, offset_code: int, noise_floor_codes: int) -> int:
    """Snap codes near the zero baseline to it (prevents floating-input ghosts)."""
    return offset_code if abs(raw_code - offset_code) < noise_floor_codes else raw_code


def _scaled_power(
    fields: _MeasurementFields, calibration: dict[str, Any]
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Return (real, reactive, apparent) power, or Nones without both scales.

    The calibrated V/code and A/code values define the full-scale line voltage
    and current that the chip's normalized power outputs are fractions of.
    """
    if (calibration["vrms_scale"] is None) or (calibration["irms_scale"] is None):
        return None, None, None
    voltage_full_scale = float(calibration["vrms_scale"]) * RMS_FULL_SCALE_CODES
    current_full_scale = float(calibration["irms_scale"]) * RMS_FULL_SCALE_CODES
    power_full_scale = voltage_full_scale * current_full_scale

    real_power = (fields.real_power_raw / SIGNED_POWER_FULL_SCALE) * power_full_scale
    reactive_power = (fields.pimag_raw / UNSIGNED_POWER_FULL_SCALE) * power_full_scale
    apparent_power = (fields.papparent_raw / UNSIGNED_POWER_FULL_SCALE) * power_full_scale
    if POWER_ABS:
        real_power = abs(real_power)
    return real_power, reactive_power, apparent_power


def read_measurement_values(bus: Any, calibration: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Read raw sensor registers and convert them into engineering values.

    Applies raw-domain offset clamping, then scaling with the loaded
    calibration, then engineering-domain noise floors. Values whose scale is
    not calibrated are None.

    Returns:
        Raw codes (clamped) plus voltage, current, real, reactive and apparent
        power and power factor, or None if the I2C read fails.
    """
    fields = _read_measurement_fields(bus)
    if fields is None:
        return None

    vrms_offset_raw = int(calibration.get("vrms_offset", 0))
    irms_offset_raw = int(calibration.get("irms_offset", 0))
    vrms_raw = _clamp_to_offset(fields.vrms_raw, vrms_offset_raw, NOISE_FLOOR_VRMS_CODES)
    irms_raw = _clamp_to_offset(fields.irms_raw, irms_offset_raw, NOISE_FLOOR_IRMS_CODES)

    vrms = None
    if calibration["vrms_scale"] is not None:
        vrms = (vrms_raw - vrms_offset_raw) * float(calibration["vrms_scale"])
        if vrms < NOISE_FLOOR_V_VOLTS:
            vrms = 0.0
    irms = None
    if calibration["irms_scale"] is not None:
        irms = (irms_raw - irms_offset_raw) * float(calibration["irms_scale"])
        if abs(irms) < NOISE_FLOOR_I_AMPS:
            irms = 0.0

    real_power, reactive_power, apparent_power = _scaled_power(fields, calibration)
    return {
        **_raw_measurement_dict(fields, vrms_raw, irms_raw),
        "voltage_rms": vrms,
        "current_rms": irms,
        "real_power": real_power,
        "reactive_power": reactive_power,
        "apparent_power": apparent_power,
    }


def get_power_data(bus: Any, calibration: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Alias of ``read_measurement_values`` kept for the diagnostics helpers."""
    return read_measurement_values(bus, calibration)
