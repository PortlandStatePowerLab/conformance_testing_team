"""Characterization tests for the ACS37800 power driver and calibration code.

These pin the exact outputs of the register decoding, measurement scaling,
and calibration-file helpers for fixed register bytes from a fake I2C bus,
so moving the code between modules can be checked without station hardware.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from software.power import acs37800_driver as driver
from software.power import acs37800_calibration as calibration_module

CALIBRATION_MODULE = calibration_module.__name__

# Fixed register contents (32-bit values, read little-endian by the driver).
REGISTERS = {
    0x20: (5000 << 16) | 20000,            # IRMS=5000, VRMS=20000
    0x21: (3000 << 16) | 0xD120,           # PIMAG=3000, PACTIVE=-12000
    0x22: (1 << 28) | (1 << 27) | (0x3E0 << 16) | 15000,
    0x0B: 0xFF9C1234,
    0x1B: 0x00051234,
}

CALIBRATION = {
    "vrms_scale": 0.012,
    "irms_scale": 0.004,
    "vrms_offset": 100,
    "irms_offset": 50,
}


class FakeBus:
    """Serve fixed ACS37800 register bytes; optionally a sequence of maps."""

    def __init__(self, *register_maps, fail=False):
        self.register_maps = list(register_maps) or [REGISTERS]
        self.fail = fail
        self.reads = []

    def read_i2c_block_data(self, address, register, length):
        self.reads.append((address, register, length))
        if self.fail:
            raise OSError("I2C failure")
        registers = self.register_maps[0]
        if register == 0x22 and len(self.register_maps) > 1:
            # A full measurement read ends at 0x22; advance to the next map.
            self.register_maps.pop(0)
        return list(registers[register].to_bytes(4, "little"))


class DriverCharacterizationTests(unittest.TestCase):
    def test_integer_helpers(self):
        self.assertEqual(driver.get_integer_from_u16(0x12345678), 0x5678)
        self.assertEqual(driver.get_integer_from_s16(0xD120), -12000)
        self.assertEqual(driver.get_integer_from_s16(0x1234), 0x1234)
        self.assertEqual(driver.get_power_factor_from_11bit_register(0x3E0), 0.96875)
        self.assertEqual(driver.get_power_factor_from_11bit_register(0x420), -0.96875)

    def test_32_bit_little_endian_read(self):
        bus = FakeBus()
        self.assertEqual(driver.get_32_bit_little_endian(bus, 0x20), REGISTERS[0x20])
        self.assertEqual(bus.reads, [(0x60, 0x20, 4)])
        self.assertIsNone(driver.get_32_bit_little_endian(FakeBus(fail=True), 0x20))

    def test_raw_power_register_data(self):
        self.assertEqual(
            driver.get_raw_power_register_data(FakeBus()),
            {
                "vrms_raw": 20000,
                "irms_raw": 5000,
                "real_power_raw": -12000,
                "pimag_raw": 3000,
                "papparent_raw": 15000,
                "power_factor": 0.96875,
                "posangle": 1,
                "pospp": 1,
            },
        )
        self.assertIsNone(driver.get_raw_power_register_data(FakeBus(fail=True)))

    def test_power_chip_calibration(self):
        self.assertEqual(
            driver.get_power_chip_calibration(FakeBus()),
            {
                "eeprom": {"qvo_fine": 52, "sns_fine": -503, "crs_sns": 3},
                "shadow": {"qvo_fine": 52, "sns_fine": -375, "crs_sns": 0},
            },
        )
        self.assertIsNone(driver.get_power_chip_calibration(FakeBus(fail=True)))

    def test_power_chip_calibration_matches_station_snapshot(self):
        # EEPROM 0x0B from WH-station1 (diagnostics_results, July 2026); the
        # diagnostic decoded it as QVO_FINE=17, SNS_FINE=-387, CRS_SNS=4.
        registers = {**REGISTERS, 0x0B: 0x0024FA11, 0x1B: 0x001E01FF}
        self.assertEqual(
            driver.get_power_chip_calibration(FakeBus(registers)),
            {
                "eeprom": {"qvo_fine": 17, "sns_fine": -387, "crs_sns": 4},
                "shadow": {"qvo_fine": -1, "sns_fine": -256, "crs_sns": 3},
            },
        )

    def test_raw_measurement_values(self):
        self.assertEqual(
            driver.read_raw_measurement_values(FakeBus()),
            {
                "voltage_rms_raw": 20000,
                "current_rms_raw": 5000,
                "real_power_raw": -12000,
                "reactive_power_raw": 3000,
                "apparent_power_raw": 15000,
                "power_factor": 0.96875,
            },
        )
        self.assertIsNone(driver.read_raw_measurement_values(FakeBus(fail=True)))

    def test_measurement_values_scaled(self):
        values = driver.read_measurement_values(FakeBus(), CALIBRATION)
        expected_power_full_scale = (0.012 * 2**16) * (0.004 * 2**16)
        self.assertEqual(values["voltage_rms_raw"], 20000)
        self.assertEqual(values["current_rms_raw"], 5000)
        self.assertAlmostEqual(values["voltage_rms"], 19900 * 0.012)
        self.assertAlmostEqual(values["current_rms"], 4950 * 0.004)
        self.assertAlmostEqual(values["real_power"], 12000 / 2**15 * expected_power_full_scale)
        self.assertAlmostEqual(values["reactive_power"], 3000 / 2**16 * expected_power_full_scale)
        self.assertAlmostEqual(values["apparent_power"], 15000 / 2**16 * expected_power_full_scale)
        self.assertEqual(values["power_factor"], 0.96875)
        self.assertEqual(driver.get_power_data(FakeBus(), CALIBRATION), values)
        self.assertIsNone(driver.read_measurement_values(FakeBus(fail=True), CALIBRATION))

    def test_measurement_values_noise_floor_and_missing_scale(self):
        quiet = dict(REGISTERS)
        quiet[0x20] = (60 << 16) | 250
        values = driver.read_measurement_values(FakeBus(quiet), CALIBRATION)
        self.assertEqual(values["voltage_rms_raw"], 100)
        self.assertEqual(values["current_rms_raw"], 50)
        self.assertEqual(values["voltage_rms"], 0.0)
        self.assertEqual(values["current_rms"], 0.0)

        unscaled = driver.read_measurement_values(
            FakeBus(), {"vrms_scale": None, "irms_scale": None}
        )
        self.assertIsNone(unscaled["voltage_rms"])
        self.assertIsNone(unscaled["current_rms"])
        self.assertIsNone(unscaled["real_power"])
        self.assertEqual(unscaled["real_power_raw"], -12000)


class PiNumberCharacterizationTests(unittest.TestCase):
    def test_get_pi_number_reads_trailing_hostname_digits(self):
        # The diagnostics helper imports smbus2 at module level; keep that
        # import out of sys.modules so other tests still see it absent.
        with patch.dict(sys.modules):
            from diagnostics.helpers_diagnostics.helper_power_diagnostics import get_pi_number

        with redirect_stdout(io.StringIO()):
            with patch("socket.gethostname", return_value="WH-station12"):
                self.assertEqual(get_pi_number(), "12")
            with patch("socket.gethostname", return_value="WH-station"):
                self.assertIsNone(get_pi_number())


class CalibrationCharacterizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calibration_directory = self.root / "calibration"
        self.calibration_directory.mkdir()

    def test_default_calibration_and_power_section(self):
        default = calibration_module._get_default_calibration()
        self.assertEqual(set(default), set(calibration_module.POWER_CALIBRATION_KEYS))
        self.assertIsNone(default["vrms_scale"])
        self.assertEqual(default["vrms_offset"], 0)
        self.assertEqual(calibration_module._power_section({"power": {"a": 1}}), {"a": 1})
        flat = {**CALIBRATION, "unrelated": True}
        self.assertEqual(calibration_module._power_section(flat), CALIBRATION)
        self.assertIsNone(calibration_module._power_section({"vrms_scale": 1}))
        self.assertIsNone(calibration_module._power_section([]))

    def test_equipment_identity_prefers_private_record(self):
        identity = calibration_module._equipment_identity
        self.assertIsNone(identity(self.calibration_directory, "WH-station1"))
        public = self.root / "equipment"
        public.mkdir()
        (public / "WH-station1.json").write_text(json.dumps({"equipment_id": "wh_public"}))
        self.assertEqual(identity(self.calibration_directory, "WH-station1"), "wh_public")
        private = self.root / "private" / "equipment"
        private.mkdir(parents=True)
        (private / "WH-station1.json").write_text(json.dumps({"equipment_id": "wh_private"}))
        self.assertEqual(identity(self.calibration_directory, "WH-station1"), "wh_private")

    def test_get_and_set_calibration_round_trip(self):
        directory = str(self.calibration_directory)
        with patch(f"{CALIBRATION_MODULE}.socket.gethostname", return_value="WH-station4"):
            self.assertEqual(
                calibration_module.get_calibration_from_JSON(directory, str(self.root)),
                calibration_module._get_default_calibration(),
            )
            with redirect_stdout(io.StringIO()):
                calibration_module.set_calibration(
                    {**CALIBRATION, "equipment_id": "wh_example"}, directory, str(self.root)
                )
            loaded = calibration_module.get_calibration_from_JSON(directory, str(self.root))
        saved = json.loads((self.calibration_directory / "WH-station4.json").read_text())
        self.assertEqual(saved["power"]["equipment_id"], "wh_example")
        self.assertEqual(loaded["vrms_scale"], 0.012)
        self.assertEqual(loaded["irms_offset"], 50)
        self.assertEqual(list(self.calibration_directory.glob("*.save")), [])

    def test_calibrate_with_fake_bus(self):
        zero_volts = dict(REGISTERS)
        zero_volts[0x20] = (5000 << 16) | 100
        zero_amps = dict(REGISTERS)
        zero_amps[0x20] = (50 << 16) | 100
        bus = FakeBus(zero_volts, zero_amps, REGISTERS, REGISTERS)
        calibration = calibration_module._get_default_calibration()
        answers = ["", "", "240", "", "19.8", ""]
        with patch("builtins.input", side_effect=answers), redirect_stdout(io.StringIO()):
            saved = calibration_module.calibrate(
                bus, calibration, str(self.calibration_directory), str(self.root),
                hostname="WH-station2",
            )
        self.assertTrue(saved)
        self.assertIsNone(calibration["vrms_scale"])
        stored = json.loads((self.calibration_directory / "WH-station2.json").read_text())
        power = stored["power"]
        self.assertEqual(power["vrms_offset"], 100)
        self.assertEqual(power["irms_offset"], 50)
        self.assertAlmostEqual(power["vrms_scale"], 240 / 19900)
        self.assertAlmostEqual(power["irms_scale"], 19.8 / 4950)
        self.assertEqual(power["line_vrms_used"], 240.0)
        self.assertEqual(power["clamp_irms_used"], 19.8)
        self.assertEqual(len(bus.reads), 12)


if __name__ == "__main__":
    unittest.main()
