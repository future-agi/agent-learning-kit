"""Monotonic-gate golden corpus tests: flags off == flags on, zero exec, path-independent."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HARNESS_TESTS_ROOT = str(Path(__file__).resolve().parent)
if _HARNESS_TESTS_ROOT not in sys.path:
    sys.path.insert(0, _HARNESS_TESTS_ROOT)

from golden.cases import CASES, GoldenCase  # noqa: E402
from golden.runner import run_case  # noqa: E402

EXPECTED_PATH = Path(__file__).resolve().parent / "golden" / "expected.json"
EXPECTED_REFUSALS = frozenset(
    {
        "alembic_unsupported_typedecorator",
        "generic_postgres_schema_required",
        "npm_two_locks",
        "voice_analytics_agent",
    }
)


def _load_expected() -> dict[str, Any]:
    return json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))


def test_expected_json_matches_case_registry() -> None:
    expected = _load_expected()
    assert set(expected) == {case.name for case in CASES}
    actual_refusals = {
        name for name, payload in expected.items() if "refusal" in payload
    }
    assert actual_refusals == EXPECTED_REFUSALS


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_golden_flags_off(
    case: GoldenCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    expected = _load_expected()
    assert run_case(case, tmp_path / "off") == expected[case.name]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_golden_flags_on(
    case: GoldenCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FEATURES is empty in ALK-3; this gate arms automatically as ALK-4/5/6 register features.
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURES_ALL", "1")
    expected = _load_expected()
    assert run_case(case, tmp_path / "on") == expected[case.name]


class _ForbiddenCompileExecution(BaseException):
    """Raised on forbidden execution/network calls during compile; inherits BaseException so
    ``except Exception:`` handlers inside compile cannot swallow it."""


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_compile_executes_nothing(
    case: GoldenCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURES_ALL", "1")

    calls: list[str] = []

    def _make_forbid(label: str):
        def _forbid(*args: Any, **kwargs: Any) -> Any:
            calls.append(f"{label}({args!r}, {kwargs!r})")
            raise _ForbiddenCompileExecution(
                f"compile must not execute subprocesses or connect to network/DB: "
                f"{label} args={args!r}"
            )

        return _forbid

    monkeypatch.setattr(
        subprocess.Popen,
        "_execute_child",
        _make_forbid("subprocess.Popen._execute_child"),
    )
    monkeypatch.setattr(subprocess, "run", _make_forbid("subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", _make_forbid("subprocess.Popen"))
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        _make_forbid("asyncio.create_subprocess_exec"),
    )
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_shell",
        _make_forbid("asyncio.create_subprocess_shell"),
    )
    for os_name in (
        "system",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "posix_spawn",
        "posix_spawnp",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "fork",
        "forkpty",
    ):
        if hasattr(os, os_name):
            monkeypatch.setattr(os, os_name, _make_forbid(f"os.{os_name}"))
    try:
        import _posixsubprocess
    except ImportError:
        _posixsubprocess = None
    if _posixsubprocess is not None and hasattr(_posixsubprocess, "fork_exec"):
        monkeypatch.setattr(
            _posixsubprocess, "fork_exec", _make_forbid("_posixsubprocess.fork_exec")
        )
    monkeypatch.setattr(socket.socket, "connect", _make_forbid("socket.socket.connect"))
    monkeypatch.setattr(
        socket.socket, "connect_ex", _make_forbid("socket.socket.connect_ex")
    )
    try:
        import psycopg
    except ImportError:
        psycopg = None
    if psycopg is not None:
        monkeypatch.setattr(psycopg, "connect", _make_forbid("psycopg.connect"))
        if hasattr(psycopg, "Connection"):
            monkeypatch.setattr(
                psycopg.Connection,
                "connect",
                _make_forbid("psycopg.Connection.connect"),
            )
        if hasattr(psycopg, "AsyncConnection"):
            monkeypatch.setattr(
                psycopg.AsyncConnection,
                "connect",
                _make_forbid("psycopg.AsyncConnection.connect"),
            )

    expected = _load_expected()
    actual = run_case(case, tmp_path / "no_exec")
    assert not calls, f"forbidden compile-time calls observed: {calls}"
    assert actual == expected[case.name]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_golden_path_independent(case: GoldenCase, tmp_path: Path) -> None:
    first = run_case(case, tmp_path / "first_location")
    second = run_case(case, tmp_path / "nested" / "second_location")
    assert first == second


def test_golden_extra_corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify extra golden repositories listed in ``ALK_GOLDEN_EXTRA`` (VM gate).

    Manifest JSON schema: either a list of case dicts or ``{"cases": [...]}``, where
    each entry has:
      - ``path`` (or ``source``): required path to the checkout (relative to manifest or absolute)
      - ``kind``: optional, one of ``"schema"``, ``"plan"``, ``"bundle"`` (default ``"plan"``)
      - ``name``: optional label (default ``"extra-<idx>"``)
      - ``contract``: optional inline dict or path to ``contract.json``
      - ``job_metadata``: optional dict of ``HarnessJob.metadata`` overrides
      - ``expected_refusal``: optional refusal code when refusal is expected
      - ``expected``: optional exact expected result payload
    """
    manifest_raw = os.environ.get("ALK_GOLDEN_EXTRA", "").strip()
    if not manifest_raw:
        pytest.skip("ALK_GOLDEN_EXTRA is not set")

    manifest_path = Path(manifest_raw).expanduser().resolve()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = payload["cases"] if isinstance(payload, dict) else payload
    assert isinstance(entries, list) and entries

    for idx, entry in enumerate(entries):
        assert isinstance(entry, dict), (
            f"extra golden entry {idx} must be a JSON object"
        )
        name = str(entry.get("name") or f"extra-{idx}")
        raw_path = entry.get("path") or entry.get("source")
        assert isinstance(raw_path, str) and raw_path.strip(), (
            f"extra golden case {name!r} must declare a non-empty 'path' or 'source'"
        )
        source_spec = Path(raw_path)
        if not source_spec.is_absolute():
            source_spec = (manifest_path.parent / source_spec).resolve()
        assert source_spec.is_dir(), (
            f"extra golden case {name!r} path does not exist: {source_spec}"
        )

        contract = entry.get("contract")
        if isinstance(contract, (str, Path)):
            contract_path = Path(contract)
            if not contract_path.is_absolute():
                contract_path = (manifest_path.parent / contract_path).resolve()
            contract = json.loads(contract_path.read_text(encoding="utf-8"))

        kind = entry.get("kind", "plan")
        assert kind in ("schema", "plan", "bundle"), (
            f"extra golden case {name!r} has invalid kind {kind!r}"
        )
        if kind == "bundle":
            assert (source_spec / "source").is_dir() and (
                source_spec / "authoring"
            ).is_dir(), (
                f"extra golden bundle case {name!r} must contain both source/ and authoring/ "
                f"under {source_spec}"
            )

        case = GoldenCase(
            name=name,
            fixture=str(source_spec),
            kind=kind,
            contract=contract,
            job_metadata=dict(entry.get("job_metadata") or {}),
        )

        monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
        monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
        off_result = run_case(case, tmp_path / f"{idx}_off")

        monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
        monkeypatch.setenv("ALK_FEATURES_ALL", "1")
        on_result = run_case(case, tmp_path / f"{idx}_on")

        assert on_result == off_result, (
            f"extra golden case {name!r} drifted with flags on"
        )
        expected_refusal = entry.get("expected_refusal")
        if expected_refusal:
            assert off_result.get("refusal") == expected_refusal, (
                f"extra golden case {name!r} expected refusal {expected_refusal!r}, "
                f"got {off_result!r}"
            )
        else:
            assert "refusal" not in off_result, (
                f"extra golden case {name!r} unexpectedly refused: {off_result!r}"
            )
        if "expected" in entry:
            assert off_result == entry["expected"], (
                f"extra golden case {name!r} mismatch"
            )
