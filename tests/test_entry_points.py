"""Smoke-test every command-line entry point without station hardware.

Each module with a ``__main__`` block must import cleanly and answer
``--help`` both as ``python -m package.module`` and when launched by file
path from an unrelated working directory. ``smbus2`` and ``RPi.GPIO`` are
replaced by stub packages whose hardware constructors raise, so an entry
point that touches hardware at import or argument-parsing time fails here.
The ``bin/`` wrappers are exercised the same way.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
ENTRY_POINT_DIRECTORIES = ("software", "diagnostics")
# Entry points without argparse: running them would act on hardware, so only
# check that they import with the hardware modules stubbed.
IMPORT_ONLY = frozenset({
    "diagnostics.test_acs37800_shadow_gain",
})
# Entry points launched only with ``python -m`` (cold_water runs as a systemd
# module service and is intentionally left without a direct-launch shim).
MODULE_ONLY = frozenset({
    "software.cold_water.client",
    "software.cold_water.service",
})
TIMEOUT_SECONDS = 120

SMBUS2_STUB = textwrap.dedent('''
    """Stub smbus2: importable, but any attempt to open a bus fails."""


    class SMBus:
        def __init__(self, *args, **kwargs):
            raise OSError("smbus2 stub: no I2C hardware in entry-point tests")


    class i2c_msg:
        @staticmethod
        def read(*args, **kwargs):
            raise OSError("smbus2 stub: no I2C hardware in entry-point tests")

        @staticmethod
        def write(*args, **kwargs):
            raise OSError("smbus2 stub: no I2C hardware in entry-point tests")
''')

GPIO_STUB = textwrap.dedent('''
    """Stub RPi.GPIO: importable, but any pin operation fails."""

    BCM = 11
    OUT = 0
    IN = 1
    LOW = 0
    HIGH = 1


    def _no_hardware(*args, **kwargs):
        raise RuntimeError("RPi.GPIO stub: no GPIO hardware in entry-point tests")


    setmode = setwarnings = setup = output = input = cleanup = _no_hardware
''')


def entry_point_modules() -> list[str]:
    """Return dotted names of every module with a ``__main__`` block."""
    modules = []
    for directory in ENTRY_POINT_DIRECTORIES:
        for path in sorted((REPOSITORY_ROOT / directory).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r'^if __name__ == "__main__":', text, re.MULTILINE):
                relative = path.relative_to(REPOSITORY_ROOT).with_suffix("")
                modules.append(".".join(relative.parts))
    return modules


class EntryPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        root = Path(cls._temporary.name)
        cls.stub_directory = root / "stubs"
        cls.work_directory = root / "work"
        (cls.stub_directory / "smbus2").mkdir(parents=True)
        (cls.stub_directory / "RPi").mkdir()
        cls.work_directory.mkdir()
        (cls.stub_directory / "smbus2" / "__init__.py").write_text(SMBUS2_STUB)
        (cls.stub_directory / "RPi" / "__init__.py").write_text("")
        (cls.stub_directory / "RPi" / "GPIO.py").write_text(GPIO_STUB)

    @classmethod
    def tearDownClass(cls):
        cls._temporary.cleanup()

    def _environment(self, *, include_repository: bool) -> dict[str, str]:
        environment = dict(os.environ)
        paths = [str(self.stub_directory)]
        if include_repository:
            paths.append(str(REPOSITORY_ROOT))
        environment["PYTHONPATH"] = os.pathsep.join(paths)
        environment["MPLBACKEND"] = "Agg"
        return environment

    def _run(self, command: list[str], *, cwd: Path, include_repository: bool):
        return subprocess.run(
            command,
            cwd=cwd,
            env=self._environment(include_repository=include_repository),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def _commands(self, module: str):
        """Yield (label, command, cwd, include_repository) for one module."""
        path = REPOSITORY_ROOT / (module.replace(".", "/") + ".py")
        if module in IMPORT_ONLY:
            yield ("import", [sys.executable, "-c", f"import {module}"],
                   REPOSITORY_ROOT, True)
            return
        yield ("-m --help", [sys.executable, "-m", module, "--help"],
               REPOSITORY_ROOT, True)
        if module not in MODULE_ONLY:
            yield ("file --help", [sys.executable, str(path), "--help"],
                   self.work_directory, False)

    def _check_all(self, jobs):
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            futures = [
                (label, pool.submit(self._run, command, cwd=cwd,
                                    include_repository=include_repository))
                for label, command, cwd, include_repository in jobs
            ]
            for label, future in futures:
                with self.subTest(label):
                    result = future.result()
                    self.assertEqual(
                        result.returncode, 0,
                        f"{label} failed:\n{result.stdout}\n{result.stderr}",
                    )
                    if label.endswith("--help"):
                        self.assertIn("usage", result.stdout.lower(), label)

    def test_entry_point_modules_are_found(self):
        modules = entry_point_modules()
        self.assertIn("software.conformance_test_runner", modules)
        self.assertIn("software.gui.schedule_gui", modules)

    def test_entry_points_import_and_answer_help(self):
        jobs = [
            (f"{module} {label}", command, cwd, include_repository)
            for module in entry_point_modules()
            for label, command, cwd, include_repository in self._commands(module)
        ]
        self._check_all(jobs)

    def test_bin_wrappers_answer_help(self):
        wrappers = sorted((REPOSITORY_ROOT / "bin").iterdir())
        self.assertTrue(wrappers)
        jobs = []
        for wrapper in wrappers:
            text = wrapper.read_text(encoding="utf-8")
            match = re.search(r"python3 -m ([\w.]+)", text)
            self.assertIsNotNone(match, wrapper.name)
            self.assertIn(match.group(1), entry_point_modules(), wrapper.name)
            # Run the wrapper with this interpreter first on PATH.
            jobs.append((f"bin/{wrapper.name} --help",
                         ["bash", "-c", f'PATH="{Path(sys.executable).parent}:$PATH" '
                                        f'exec bash "{wrapper}" --help'],
                         self.work_directory, False))
        self._check_all(jobs)


if __name__ == "__main__":
    unittest.main()
