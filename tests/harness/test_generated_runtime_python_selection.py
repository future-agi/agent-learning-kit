"""Unit tests for native Python interpreter selection in generated_runtime."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.failure_reasons import ReasonCode
from fi.alk.harness.generated_runtime import (
    _NATIVE_PYTHONS,
    GeneratedRuntimeError,
    _python_language_version,
)


@pytest.mark.parametrize(
    ("patch_pin", "requires", "expected"),
    [
        ("3.11.9", ">=3.11", "==3.11.*,>=3.11"),
        ("3.11.9", "", "==3.11.*"),
        ("3.12.4", ">=3.12", "==3.12.*,>=3.12"),
        ("3.13.1", ">=3.11,<3.14", "<3.14,==3.13.*,>=3.11"),
    ],
)
def test_exact_native_patch_pin_normalizes_to_shipped_minor(
    tmp_path: Path, patch_pin: str, requires: str, expected: str
) -> None:
    """Exact patch pins whose major.minor is shipped normalize to the native minor."""
    (tmp_path / ".python-version").write_text(f"{patch_pin}\n", encoding="utf-8")
    if requires:
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
            encoding="utf-8",
        )
    selected = _python_language_version(
        tmp_path, patch_pin, interpreter_selector=True
    )
    assert selected == expected


def test_unshipped_minor_pin_with_compatible_floor_selects_shipped_native_minor(
    tmp_path: Path,
) -> None:
    """A 3.10 pin with requires-python >=3.10 selects a shipped native minor."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    selected = _python_language_version(tmp_path, "3.10", interpreter_selector=True)
    assert selected == f"=={_NATIVE_PYTHONS[0]}.*,>=3.10"


@pytest.mark.parametrize("spec", [">=3.9,<3.11", ">=3.9,<3.10", "==3.10.*"])
def test_range_only_satisfied_by_unshipped_pythons_is_refused(
    tmp_path: Path, spec: str
) -> None:
    """Ranges satisfied only by unshipped 3.9/3.10 never select them for native runs."""
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{spec}"\n',
        encoding="utf-8",
    )
    with pytest.raises(GeneratedRuntimeError) as exc_info:
        _python_language_version(tmp_path, spec, interpreter_selector=True)
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code == ReasonCode.PYTHON_VERSION_UNSUPPORTED


@pytest.mark.parametrize("minor", ["3.12", "3.13", "3.11", "3.14"])
def test_existing_native_minor_pins_stay_intact(tmp_path: Path, minor: str) -> None:
    """Declared native minor pins keep their ==3.<minor>.* interpreter selector."""
    assert (
        _python_language_version(tmp_path, minor, interpreter_selector=True)
        == f"=={minor}.*"
    )


@pytest.mark.parametrize(
    ("declared", "requires", "expect_source_refusal"),
    [
        ("3.15", "==3.15.*", True),
        ("3.12", "==3.15.*", True),
        ("3.15.3", "==3.15.*", True),
        ("3.10", ">=3.10,<3.11", True),
        ("3.12", ">=3.13", False),
        ("3.10", ">=3.11", False),
    ],
)
def test_unshipped_or_contradictory_minor_with_requires_python_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    requires: str,
    expect_source_refusal: bool,
) -> None:
    """Bug #36: hosted never emits unshipped ==3.15.* or contradictory ==3.12.*,==3.15.* selectors."""
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )
    with pytest.raises(GeneratedRuntimeError) as exc_info:
        _python_language_version(tmp_path, declared, interpreter_selector=True)
    if expect_source_refusal:
        assert exc_info.value.reason is not None
        assert exc_info.value.reason.code == ReasonCode.PYTHON_VERSION_UNSUPPORTED
    else:
        # Compatible repos stay repairable (reason=None) rather than emitting a contradictory selector.
        assert exc_info.value.reason is None


def test_unshipped_315_pin_with_compatible_floor_selects_shipped_native_minor(
    tmp_path: Path,
) -> None:
    """An unshipped 3.15 pin on a >=3.10 project substitutes the shipped native minor."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    assert (
        _python_language_version(tmp_path, "3.15", interpreter_selector=True)
        == f"=={_NATIVE_PYTHONS[0]}.*,>=3.10"
    )


def test_explicit_native_override_beats_incompatible_requires_python(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.8.*"\n',
        encoding="utf-8",
    )
    assert (
        _python_language_version(
            tmp_path, "==3.8.*", interpreter_selector=True, override="3.12"
        )
        == "3.12"
    )
