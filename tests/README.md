# Automated tests

## Purpose

Laptop-safe automated verification of package APIs, hardware boundaries, commands, workflows,
data processing, reports, and plotting behavior.

## Contains

- `test_package_api.py`: exact public exports, multiple package import orders, and
    hardware-safe imports in isolated Python processes.
- `test_*_builder.py`: hardware-builder configuration, ownership, and cleanup behavior using
    injected (fake) or patched hardware modules.
- `test_*_command.py`: command parsing, dependency construction, workflow delegation,
    cleanup order, and error preservation.
- `test_*_workflow.py`: finite runtime behavior using injected (fake) readers, valves,
    clocks, and delay functions.
- Plotting and reporting tests: generated summaries, figures, timelines, and report
    content without live station hardware.
- Schedule tests: parsing, validation, compilation, GUI behavior, and workbook import.
- `test_entry_points.py`: every module with a `__main__` block answers `--help` both as
    `python -m` and by file path, with stub `smbus2` and `RPi.GPIO` that fail on any hardware use.
    The `bin/` wrappers are checked the same way.
- Runner tests (`test_conformance_test_runner.py`, `test_draw_recovery_runner.py`,
    `test_draw_sequences.py`, `test_fhr_release_runner.py`, `test_manual_outside_communication.py`):
    the main loop with fake processes and log files.
- GUI tests (`test_schedule_gui*.py`, `test_gui_pages.py`, `test_gui_run_worker.py`, `test_run_data.py`):
    routes, preview mode, run control and page data.

## Does not belong here

- Manual station inspection procedures.
- Tests that unexpectedly access I2C, GPIO, relays, valves, or mains-connected equipment.
- Operator commands that print live diagnostic results.
- Hardware setup instructions or station commissioning checklists.

## Role rules

- Tests must be deterministic and independently runnable.
- Hardware access must be replaced with fakes, mocks, injected dependencies, or patched modules.
- Tests of supported consumer behavior should import through the package APIs.
- Tests may import private modules when directly verifying that implementation.
- API import-safety tests must run in isolated Python processes so existing `sys.modules` entries
    cannot hide eager imports, or circular dependencies.
- Cleanup and safety behavior must be tested when hardware operations or sensor reads fail.

## Usage

Run the complete test suite from the repository root:

```bash
python3 -m unittest discover -s tests -v     # same as: make test
```

On NixOS, use the `nix-shell` command in [DEVELOPER.md](../DEVELOPER.md#development-workflow).

Run only the package API tests:

```bash
python3 -m unittest tests.test_package_api -v
```

Run one test module by its dotted module name:

```bash
python3 -m unittest tests.test_schedule_parser
```

## Safety Notes

Automated tests must not actuate live station hardware. Builder and driver tests supply
fake ADC, SMBus, or GPIO dependencies instead of opening physical buses or changing GPIO
outputs.

Importing the public ADC, sensors, valve, and runtime packages must not load `smbus2`,
`RPi.GPIO`, or the MAX1238 hardware driver.

Plotting tests require `matplotlib`, and power tests require `smbus2` (both in
`requirements.txt`). When they are missing, about 60 tests fail during import; that dependency
failure is separate from the hardware-safe package API tests. `pytest.ini` configures pytest for those who prefer it.
