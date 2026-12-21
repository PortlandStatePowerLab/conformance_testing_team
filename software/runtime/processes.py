"""Launch, supervise, and stop the runner's child processes.

Each ManagedProcess owns a child started in its own session with its output
redirected to a per-process log file in the run folder.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from software.runtime.run_folder import RunEventLogger


@dataclass
class ManagedProcess:
    name: str
    process: subprocess.Popen[str]
    log_handle: IO[str]
    event_id: str = ""

    def close_log(self) -> None:
        self.log_handle.close()


def start_process(
    name: str,
    command: list[str],
    *,
    log_path: Path,
    cwd: Path,
    environment: dict[str, str] | None = None,
    stdin_pipe: bool = False,
    event_id: str = "",
) -> ManagedProcess:
    log_handle = log_path.open("x", encoding="utf-8", buffering=1)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
    except BaseException:
        log_handle.close()
        raise
    return ManagedProcess(name, process, log_handle, event_id)


def wait_for_power_ready(
    process: ManagedProcess,
    output_csv: Path,
    *,
    timeout_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        return_code = process.process.poll()
        if return_code is not None:
            raise RuntimeError(
                f"power monitor exited before ready with code {return_code}"
            )
        if output_csv.exists() and output_csv.stat().st_size > 0:
            return
        time.sleep(0.1)
    raise TimeoutError("power monitor did not create its CSV before startup timeout")


def stop_process(
    managed: ManagedProcess,
    *,
    timeout_seconds: float,
    logger: RunEventLogger,
) -> None:
    if managed.process.poll() is None:
        managed.process.terminate()
        try:
            managed.process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            logger.record(
                "process_kill",
                "forced",
                event_id=managed.event_id,
                details={"process": managed.name},
            )
            managed.process.kill()
            managed.process.wait(timeout=5)
    managed.close_log()
