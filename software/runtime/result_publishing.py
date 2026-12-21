"""Commit a finished run to the conformance-runs Git repository and push it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from software.common.paths import DEFAULT_RESULTS_ROOT


DEFAULT_GIT_PUSH_RETRIES = 5


DEFAULT_GIT_TIMEOUT_SECONDS = 60.0


def _run_git(
    repository: Path,
    arguments: list[str],
    *,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run Git without allowing an unattended test station to prompt."""
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *arguments],
        cwd=repository,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )


def publish_run_results(
    run_directory: Path,
    test_name: str,
    *,
    repository: Path = DEFAULT_RESULTS_ROOT,
    remote: str = "origin",
    branch: str = "main",
    push_retries: int = DEFAULT_GIT_PUSH_RETRIES,
) -> bool:
    """Commit one run and publish it, retrying concurrent station pushes."""
    from software.station.station_identity import station_number

    repository = repository.resolve()
    run_directory = run_directory.resolve()
    try:
        run_path = run_directory.relative_to(repository)
        number = station_number()
    except ValueError as exc:
        print(f"GIT_PUBLISH_ERROR {exc}", file=sys.stderr)
        return False

    pathspec = run_path.as_posix()
    try:
        top_level = _run_git(repository, ["rev-parse", "--show-toplevel"])
        if top_level.returncode != 0:
            raise RuntimeError(top_level.stderr.strip() or top_level.stdout.strip())
        resolved_top_level = Path(top_level.stdout.strip()).resolve()
        if resolved_top_level != repository:
            raise RuntimeError(
                f"{repository} is not the root of the conformance-runs Git repository"
            )

        added = _run_git(repository, ["add", "--", pathspec])
        if added.returncode != 0:
            raise RuntimeError(added.stderr.strip() or added.stdout.strip())

        committed = _run_git(
            repository,
            [
                "commit",
                "--only",
                "-m",
                f"{test_name} run WH-{number}",
                "--",
                pathspec,
            ],
        )
        if committed.returncode != 0:
            output = f"{committed.stdout}\n{committed.stderr}".lower()
            if "nothing to commit" in output:
                print(f"GIT_PUBLISH_SKIPPED no changes in {pathspec}")
                return True
            raise RuntimeError(committed.stderr.strip() or committed.stdout.strip())

        for attempt in range(1, push_retries + 1):
            pulled = _run_git(
                repository,
                ["pull", "--rebase", "--autostash", remote, branch],
            )
            if pulled.returncode != 0:
                raise RuntimeError(pulled.stderr.strip() or pulled.stdout.strip())

            pushed = _run_git(repository, ["push", remote, branch])
            if pushed.returncode == 0:
                print(f"GIT_PUBLISH_COMPLETE {pathspec}")
                return True
            if attempt < push_retries:
                print(
                    f"GIT_PUSH_RETRY attempt {attempt + 1} of {push_retries}",
                    file=sys.stderr,
                )

        raise RuntimeError(pushed.stderr.strip() or pushed.stdout.strip())
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        print(
            f"GIT_PUBLISH_ERROR results remain saved locally: {exc}",
            file=sys.stderr,
        )
        return False
