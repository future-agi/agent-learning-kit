"""The failure a build leaves for the platform before it exits non-zero."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .job import FailureDomain, HarnessFailure, HarnessStage

FAILURE_FILE = "failure.json"


def _write_in_place(path: Path, body: str) -> None:
    """For a disk with no hard links: still first-wins, but a reader could catch it part-written.

    A disk that refuses ``chmod`` keeps the umask's mode: a whole file beats none.
    """
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(body)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def write_failure_file(failure: HarnessFailure, output: Path) -> Path:
    """Write ``failure``. The first failure of a build stands.

    Whole, in one step, on a disk with hard links. On one without, it's written in place, where a
    reader could catch it part-written.
    """
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    path = output / FAILURE_FILE
    body = json.dumps(failure.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    temporary = tempfile.NamedTemporaryFile(
        "w", dir=output, prefix=".failure-", suffix=".tmp", encoding="utf-8", delete=False
    )
    try:
        with temporary:
            temporary.write(body)
        try:
            os.chmod(temporary.name, 0o644)
            os.link(temporary.name, path)
        except FileExistsError:
            pass
        except OSError:
            # No file reads as a crash, which pays for another full run to reach this same failure.
            _write_in_place(path, body)
    finally:
        os.unlink(temporary.name)
    return path


def load_saved_contract_failure(
    folder: Path,
    check: Callable[[Any], HarnessFailure | None],
) -> HarnessFailure | None:
    """Run ``check`` on the contract saved in ``folder``, returning its refusal or None."""
    from .understand import load

    try:
        contract = load(folder)
    except (OSError, ValueError):
        return None
    return None if contract is None else check(contract)


def refuse_saved_contract_with(
    folder: Path,
    check: Callable[[Any], HarnessFailure | None],
) -> str | None:
    """Run ``check`` on the contract saved in ``folder``, writing ``failure.json`` if refused."""
    failure = load_saved_contract_failure(folder, check)
    if failure is None:
        return None
    write_failure_file(failure, folder)
    return failure.code


def write_retryable_timeout_failure(
    output: Path,
    *,
    code: str,
    message: str,
    stage: HarnessStage = HarnessStage.GENERATING_ENVIRONMENT,
) -> Path:
    """Write a retryable artifact failure file for a timed-out or abandoned step."""
    return write_failure_file(
        HarnessFailure(
            domain=FailureDomain.ARTIFACT,
            stage=stage,
            code=code,
            message=message,
            retryable=True,
        ),
        output,
    )
