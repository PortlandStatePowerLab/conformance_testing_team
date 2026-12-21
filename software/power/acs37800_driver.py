"""ACS37800 power-chip register access and measurement conversion.

Reads the ACS37800 RMS and power registers over I2C and converts the raw
codes into engineering units using a station calibration dictionary.
"""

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

# ACS37800_REGISTERS for reference (not used in code, but useful for debugging)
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


def get_integer_from_u16(x):
    """Convert an integer to an unsigned 16-bit value.

    This masks the input to the lower 16 bits and returns the result.
    Used to parse unsigned register fields from the 32-bit device registers.
    """
    return x & 0xFFFF

def get_integer_from_s16(x):
    """Convert an integer to a signed 16-bit value.

    This masks the input to 16 bits and applies two's complement
    conversion so negative raw register values are returned correctly.
    """
    x &= 0xFFFF
    return x - 0x10000 if (x & 0x8000) else x

def get_32_bit_little_endian(bus, reg):
    """Read a 32-bit little-endian register from the ACS37800 sensor.

    Returns the combined 32-bit value or None if the I2C transaction fails.
    """
    try:
        b = bus.read_i2c_block_data(ACS37800_I2C_ADDR, reg, 4)
    except Exception:
        return None
    return b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)

def get_power_factor_from_11bit_register(raw_power_factor_bits):
    """Decode the ACS37800 power-factor field from its 11-bit register value.

    The chip stores power factor as a signed 11-bit value with 10 fractional
    bits, so the decoded result is approximately in the range -1.0 to +1.0.
    """
    decoded_value = raw_power_factor_bits & 0x7FF
    if decoded_value & 0x400:
        decoded_value -= 0x800
    return decoded_value / (2**10)

def get_raw_power_register_data(bus):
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
    raw_rms_register = get_32_bit_little_endian(bus, REG_VRMS_REGISTER)
    raw_power_register = get_32_bit_little_endian(bus, REG_POWER_REGISTER)
    raw_power_factor_register = get_32_bit_little_endian(bus, REG_POWER_FACTOR_REGISTER)

    if (raw_rms_register is None) or (raw_power_register is None) or (raw_power_factor_register is None):
        return None

    # Extract all 8 fields from the three registers
    vrms_raw = get_integer_from_u16(raw_rms_register)
    irms_raw = get_integer_from_u16(raw_rms_register >> 16)

    real_power_raw = get_integer_from_s16(get_integer_from_u16(raw_power_register))
    pimag_raw = get_integer_from_u16(raw_power_register >> 16)

    papparent_raw = get_integer_from_u16(raw_power_factor_register)
    pf_11bit = (raw_power_factor_register >> 16) & 0x7FF
    pf_decoded = get_power_factor_from_11bit_register(pf_11bit)
    posangle = (raw_power_factor_register >> 27) & 0x1
    pospp = (raw_power_factor_register >> 28) & 0x1

    return {
        "vrms_raw": vrms_raw,
        "irms_raw": irms_raw,
        "real_power_raw": real_power_raw,
        "pimag_raw": pimag_raw,
        "papparent_raw": papparent_raw,
        "power_factor": pf_decoded,
        "posangle": posangle,  # 1=leading, 0=lagging
        "pospp": pospp,  # 1=generated, 0=consumed
    }

def get_power_chip_calibration(bus):
    """Read the ACS37800 chip's internal calibration registers.

    Returns a dictionary containing the raw calibration values for voltage and
    current scaling, or None if I2C read fails.
    """
    raw_calibration_register = get_32_bit_little_endian(bus, 0x0B)  # Initial SNS_FINE register - calibration register address (bits 18:9)
    raw_calibration_register2 = get_32_bit_little_endian(bus, 0x1B)  # Initial SNS_FINE register - calibration register address (bits 18:9)

    if raw_calibration_register is None or raw_calibration_register2 is None:
        return None

    vrms_scale_raw = get_integer_from_u16(raw_calibration_register)
    irms_scale_raw = get_integer_from_s16(raw_calibration_register >> 16)

    return {
        "vrms_scale_raw": vrms_scale_raw,
        "irms_scale_raw": irms_scale_raw,
    }

def read_raw_measurement_values(bus):
    """Read raw sensor registers without calibration, clamping, or scaling."""
    raw_rms_register = get_32_bit_little_endian(bus, REG_VRMS_REGISTER)
    raw_power_register = get_32_bit_little_endian(bus, REG_POWER_REGISTER)
    raw_power_factor_register = get_32_bit_little_endian(bus, REG_POWER_FACTOR_REGISTER)

    if (raw_rms_register is None) or (raw_power_register is None) or (raw_power_factor_register is None):
        return None

    vrms_raw = get_integer_from_u16(raw_rms_register)
    irms_raw = get_integer_from_u16(raw_rms_register >> 16)

    real_power_raw = get_integer_from_s16(get_integer_from_u16(raw_power_register))
    pimag_raw = get_integer_from_u16(raw_power_register >> 16)

    papparent_raw = get_integer_from_u16(raw_power_factor_register)
    pf_11bit = (raw_power_factor_register >> 16) & 0x7FF
    pf = get_power_factor_from_11bit_register(pf_11bit)

    return {
        "voltage_rms_raw": vrms_raw,
        "current_rms_raw": irms_raw,
        "real_power_raw": real_power_raw,
        "reactive_power_raw": pimag_raw,
        "apparent_power_raw": papparent_raw,
        "power_factor": pf,
    }

def read_measurement_values(bus, calibration):
    """Read raw sensor registers and convert them into engineering values.

    Fetches the three ACS37800 registers needed for voltage, current,
    real power, reactive power, apparent power, power factor. It also collects the angle for current and if the power factor is consuming or generating. Applies raw-domain offset clamping and scaling
    using the loaded calibration data. Returns a dictionary containing both
    raw codes and converted values.
    """
    raw_rms_register = get_32_bit_little_endian(bus, REG_VRMS_REGISTER)
    raw_power_register = get_32_bit_little_endian(bus, REG_POWER_REGISTER)
    raw_power_factor_register = get_32_bit_little_endian(bus, REG_POWER_FACTOR_REGISTER)
    #print(f"Raw RMS Register: {raw_rms_register}, Raw Power Register: {raw_power_register}, Raw Power Factor Register: {raw_power_factor_register}")
    #print(f"Raw register data: {get_raw_power_register_data(bus)}")
    if (raw_rms_register is None) or (raw_power_register is None) or (raw_power_factor_register is None):
        return None

    vrms_raw = get_integer_from_u16(raw_rms_register)
    irms_raw = get_integer_from_u16(raw_rms_register >> 16)

    real_power_raw = get_integer_from_s16(get_integer_from_u16(raw_power_register))
    pimag_raw = get_integer_from_u16(raw_power_register >> 16)

    papparent_raw = get_integer_from_u16(raw_power_factor_register)
    pf_11bit = (raw_power_factor_register >> 16) & 0x7FF
    pf = get_power_factor_from_11bit_register(pf_11bit)

    # ---------- Raw-domain clamping (prevents floating-input ghosts) ----------
    vrms_offset_raw = int(calibration.get("vrms_offset", 0))
    irms_offset_raw = int(calibration.get("irms_offset", 0))

    if abs(vrms_raw - vrms_offset_raw) < NOISE_FLOOR_VRMS_CODES:
        vrms_raw = vrms_offset_raw

    if abs(irms_raw - irms_offset_raw) < NOISE_FLOOR_IRMS_CODES:
        irms_raw = irms_offset_raw
    # ------------------------------------------------------------------------

    vrms = None
    if calibration["vrms_scale"] is not None:
        vrms = (vrms_raw - vrms_offset_raw) * float(calibration["vrms_scale"])

    irms = None
    if calibration["irms_scale"] is not None:
        irms = (irms_raw - irms_offset_raw) * float(calibration["irms_scale"])

    # Engineering-domain clamping
    if vrms is not None and vrms < NOISE_FLOOR_V_VOLTS:
        vrms = 0.0
    if irms is not None and abs(irms) < NOISE_FLOOR_I_AMPS:
        irms = 0.0

    # Convert the ACS37800 power-register outputs to line-power units.
    # PACTIVE is signed Q15. PIMAG and PAPPARENT are unsigned Q16.
    # The calibrated V/code and A/code values define the corresponding
    # full-scale line voltage and current for the normalized chip outputs.
    real_power = None
    reactive_power = None
    apparent_power = None
    if (calibration["vrms_scale"] is not None) and (calibration["irms_scale"] is not None):
        voltage_full_scale = float(calibration["vrms_scale"]) * (2**16)
        current_full_scale = float(calibration["irms_scale"]) * (2**16)
        power_full_scale = voltage_full_scale * current_full_scale

        real_power = (real_power_raw / float(2**15)) * power_full_scale
        reactive_power = (pimag_raw / float(2**16)) * power_full_scale
        apparent_power = (papparent_raw / float(2**16)) * power_full_scale

        if POWER_ABS:
            real_power = abs(real_power)

    return {
        "voltage_rms_raw": vrms_raw,
        "current_rms_raw": irms_raw,
        "real_power_raw": real_power_raw,
        "reactive_power_raw": pimag_raw,
        "apparent_power_raw": papparent_raw,
        "power_factor": pf,
        "voltage_rms": vrms,
        "current_rms": irms,
        "real_power": real_power,
        "reactive_power": reactive_power,
        "apparent_power": apparent_power,
    }

def get_power_data(bus, calibration):
    """Read the current power data from the ACS37800 sensor.

    Returns a dictionary containing both raw codes and converted values.
    """
    return read_measurement_values(bus, calibration)
