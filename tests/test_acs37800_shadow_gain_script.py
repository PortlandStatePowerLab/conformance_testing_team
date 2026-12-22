"""Characterize diagnostics/test_acs37800_shadow_gain.py against a fake bus.

The script writes ACS37800 registers, so the exact register writes, their
order and the console transcript are pinned here with a stub smbus2.
"""

from __future__ import annotations

import importlib
import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch


class FakeBus:
    def __init__(self, registers, *, accept_shadow=True, eeprom_drift=False, unlock=True):
        self.registers = dict(registers)
        self.accept_shadow = accept_shadow
        self.eeprom_drift = eeprom_drift
        self.unlock = unlock
        self.log = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read_i2c_block_data(self, address, register, length):
        self.log.append(("read", address, register, length))
        value = self.registers[register]
        if register == 0x30:
            value = 1 if self.unlock else 0
        return list(value.to_bytes(4, "little"))

    def write_i2c_block_data(self, address, register, data):
        self.log.append(("write", address, register, list(data)))
        if register == 0x1B and self.accept_shadow:
            self.registers[register] = int.from_bytes(bytes(data), "little")
        if register == 0x1B and self.eeprom_drift:
            self.registers[0x0B] ^= 1


REGISTERS = {0x0B: 0x0010ABCD, 0x1B: 0x0038ABCD, 0x20: 0xFF9C1234, 0x30: 0}


def run_script(bus, answer="yes"):
    stub = types.ModuleType("smbus2")
    stub.SMBus = lambda number: bus
    stdout = io.StringIO()
    error = None
    with patch.dict(sys.modules, {"smbus2": stub}):
        sys.modules.pop("diagnostics.test_acs37800_shadow_gain", None)
        module = importlib.import_module("diagnostics.test_acs37800_shadow_gain")
        with patch.object(module.time, "sleep"), patch("builtins.input", return_value=answer) as prompt, redirect_stdout(stdout):
            try:
                module.main()
            except RuntimeError as raised:
                error = raised
    sys.modules.pop("diagnostics.test_acs37800_shadow_gain", None)
    return stdout.getvalue(), error, prompt


class ShadowGainScriptTests(unittest.TestCase):
    def test_successful_restore_transcript_and_writes(self):
        bus = FakeBus(REGISTERS)
        output, error, prompt = run_script(bus)
        self.assertIsNone(error)
        prompt.assert_called_once_with(
            "\nType YES to unlock the chip and apply this temporary shadow-register change: "
        )
        writes = [entry for entry in bus.log if entry[0] == "write"]
        self.assertEqual(writes, [
            ("write", 0x60, 0x2F, [0x6E, 0x65, 0x70, 0x4F]),
            ("write", 0x60, 0x1B, [0xCD, 0xAB, 0x20, 0x00]),
        ])
        self.assertEqual(
            [entry[2] for entry in bus.log],
            [0x0B, 0x1B, 0x2F, 0x30, 0x1B, 0x1B, 0x0B] + [0x20] * 20,
        )
        self.assertEqual(output.splitlines()[:9], [
            "ACS37800 shadow-gain restoration",
            "EEPROM will not be modified.",
            "",
            "EEPROM 0x0B:           0x0010ABCD",
            "Original shadow 0x1B:  0x0038ABCD",
            "Original CRS_SNS:      7",
            "Proposed shadow 0x1B:  0x0020ABCD",
            "Proposed CRS_SNS:      4",
            "",
        ])
        self.assertIn("Customer access 0x30:  0x00000001\nCustomer write access is enabled.\n", output)
        self.assertIn(
            "\nVerification\nReadback shadow 0x1B:  0x0020ABCD\nReadback CRS_SNS:      4\n"
            "EEPROM 0x0B remains:   0x0010ABCD\n\nOriginal gain setting restored in the shadow register.\n"
            "Only shadow register 0x1B was changed.\nPower-cycling the ACS37800 restores the EEPROM setting.\n"
            "\nReading IRMS for 10 seconds:\n\n",
            output,
        )
        self.assertEqual(output.splitlines()[-1], "IRMS field=0xFF9C signed=-100")
        self.assertEqual(output.count("IRMS field="), 20)

    def test_anything_but_yes_cancels_without_writes(self):
        bus = FakeBus(REGISTERS)
        output, error, _ = run_script(bus, answer="no")
        self.assertIsNone(error)
        self.assertTrue(output.endswith("Cancelled. Nothing was written.\n"))
        self.assertFalse([entry for entry in bus.log if entry[0] == "write"])

    def test_locked_chip_stops_before_shadow_write(self):
        bus = FakeBus(REGISTERS, unlock=False)
        _, error, _ = run_script(bus)
        self.assertIn("Customer write access was not enabled", str(error))
        self.assertEqual([entry[2] for entry in bus.log if entry[0] == "write"], [0x2F])

    def test_rejected_shadow_write_and_eeprom_drift_raise(self):
        _, error, _ = run_script(FakeBus(REGISTERS, accept_shadow=False))
        self.assertIn("Shadow-register verification failed", str(error))
        _, error, _ = run_script(FakeBus(REGISTERS, eeprom_drift=True))
        self.assertEqual(str(error), "Unexpected EEPROM change detected. Stop testing.")


if __name__ == "__main__":
    unittest.main()
