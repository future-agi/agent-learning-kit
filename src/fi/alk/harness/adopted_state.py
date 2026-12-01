"""Scenarios a world that keeps its data in the agent's own state cannot be graded on yet.

A builder that adopts the agent's in-memory state freezes it as ``state.json`` beside the world. A
hosted run reads the world back from its database as lists of rows, so a check written against
the adopted collections (mappings keyed by id) cannot be trusted there. Until such checks can be
proved on the hosted world, a scenario with any code check is left out of the validated set and
says so; scenarios judged on the call itself are unaffected.

Kept free of heavy imports: the scenario index, the hosted run and the build all read it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# What the agent's own state is frozen as, in an authoring folder.
STATE_FILE = "state.json"
# The scenarios left out, in a built bundle (sealed with it) and, beside the generic-harness
# artifacts, in the authoring folder the scenario index is written from.
EXCLUDED_FILE = "excluded-scenarios.json"

CHECK_UNSUPPORTED = "adopted_state_check_unsupported"
NOT_HOSTED = "adopted_state_not_hosted"
INVALID = "adopted_state_invalid"

UNSUPPORTED_TEXT = "code-checked scenarios are not supported on adopted-state worlds yet"

# The largest frozen state a build will carry into the hosted seed, and the most it will hold.
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_STATE_ROWS = 100_000
MAX_COLLECTIONS = 256
MAX_COLUMNS = 128
MAX_DEPTH = 64

_log = logging.getLogger(__name__)


class AdoptedStateError(ValueError):
    """Frozen state or the scenario set cannot be carried honestly; ``code`` is the typed reason."""

    def __init__(self, message: str, code: str = INVALID) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Exclusion:
    """One scenario left out of the validated set, with the code checks that put it there."""

    scenario_key: str
    name: str
    checks: tuple[str, ...]

    @property
    def message(self) -> str:
        return (
            f"{self.scenario_key} is excluded: its checks ({', '.join(self.checks)}) read the world's "
            f"state; {UNSUPPORTED_TEXT}"
        )

    @property
    def limitation(self) -> str:
        return f"{CHECK_UNSUPPORTED}: {self.message}"

    def notice(self) -> dict[str, Any]:
        return {
            "code": CHECK_UNSUPPORTED,
            "scenario": self.scenario_key,
            "checks": list(self.checks),
            "message": self.message,
        }

    def document(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "name": self.name,
            "checks": list(self.checks),
            "code": CHECK_UNSUPPORTED,
            "message": self.message,
        }


def is_adopted(authoring: Path) -> bool:
    """Whether this world's data lives in the agent's own state rather than in its database."""
    return (Path(authoring) / STATE_FILE).is_file()


def excluded_scenarios(root: Path) -> list[Exclusion]:
    """Every scenario under ``root`` with a code check, in folder order.

    The definition of judged-only is the proof's own (`prove.judged_only`): a scenario with no
    deterministic check. Any code check counts as a world-state check here. Fails closed: a
    scenario that cannot be read, or a missing catalogue, is an error rather than a judged-only
    scenario nobody looked at.
    """
    from .catalogue import CATALOGUE, load_catalogue
    from .folder import SCENARIOS, read_folder
    from .prove import checks_for, judged_only

    root = Path(root)
    folders = root / SCENARIOS
    named = sorted(path for path in folders.iterdir() if path.is_dir()) if folders.is_dir() else []
    if not named:
        return []
    if not (root / CATALOGUE).is_file():
        raise AdoptedStateError(f"{CATALOGUE} is missing, so no scenario's checks can be told")
    try:
        catalogue = load_catalogue(root)
    except (OSError, ValueError) as exc:
        raise AdoptedStateError(f"{CATALOGUE} cannot be read: {type(exc).__name__}") from exc
    found: list[Exclusion] = []
    for folder in named:
        try:
            scenario = read_folder(root, folder.name)
        except Exception as exc:  # noqa: BLE001 - every reason a scenario cannot be read
            raise AdoptedStateError(f"scenario {folder.name} cannot be read: {type(exc).__name__}") from exc
        if scenario is None:
            raise AdoptedStateError(f"scenario {folder.name} has no scenario.json")
        if judged_only(scenario, catalogue):
            # A run grades every `checks/<goal>.py` it finds, whatever the catalogue says: a check file the catalogue
            # does not settle in code would be graded on a scenario counted as judged-only.
            stray = sorted(
                name for name in scenario.sub_goals if (folder / "checks" / f"{name}.py").is_file()
            )
            if stray:
                raise AdoptedStateError(
                    f"scenario {folder.name} has check files the catalogue does not settle in code "
                    f"({', '.join(stray)}); save the scenario again"
                )
            continue
        found.append(
            Exclusion(
                scenario_key=scenario.scenario_key or folder.name,
                name=scenario.name,
                checks=tuple(name for name, _source in checks_for(scenario, catalogue)),
            )
        )
    return found


def write_excluded(root: Path, items: Sequence[Exclusion]) -> Path:
    # Whole or not at all: the scenario index reads it while other writers run beside it.
    from .json_file import write_json_atomic

    path = Path(root) / EXCLUDED_FILE
    write_json_atomic(path, {"scenarios": [item.document() for item in items]})
    return path


def read_excluded(root: Path, *, required: bool = False) -> list[Exclusion]:
    """The scenarios left out, from ``root``'s exclusions file. Absent means none, unless ``required``."""
    path = Path(root) / EXCLUDED_FILE
    if not path.is_file():
        if required:
            raise AdoptedStateError(f"{EXCLUDED_FILE} is missing from the adopted-state bundle")
        return []
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        items = body["scenarios"]
        return [
            Exclusion(
                scenario_key=str(item["scenario_key"]),
                name=str(item.get("name") or ""),
                checks=tuple(str(check) for check in item["checks"]),
            )
            for item in items
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdoptedStateError(f"{EXCLUDED_FILE} cannot be read: {type(exc).__name__}") from exc


def exclusion_markers(root: Path) -> dict[str, dict[str, Any]]:
    """What the scenario index adds to an excluded scenario's entry, by key and by name. Empty when
    ``root`` holds no exclusions, so an index for any other world is unchanged."""
    try:
        items = read_excluded(Path(root) / "generic-harness")
    except AdoptedStateError as exc:
        # Every index writer calls this, so the index is still written; the sealed record still refuses the runs.
        _log.warning("scenario index written without exclusion markers: %s", exc)
        return {}
    markers: dict[str, dict[str, Any]] = {}
    for item in items:
        marker = {
            "excluded": True,
            "excluded_reason": CHECK_UNSUPPORTED,
            "excluded_checks": list(item.checks),
            "notice": item.message,
        }
        markers[item.scenario_key] = marker
        if item.name:
            markers.setdefault(item.name, marker)
    return markers


def key_of(scenario: Any) -> str:
    """The key a hosted run's manifest names a scenario by."""
    return str(getattr(scenario, "source_scenario_key", None) or scenario.scenario_key)


def split(scenarios: Iterable[Any], excluded: Sequence[Exclusion]) -> tuple[list[Any], list[Any]]:
    """``(active, left_out)``. An exclusion naming no scenario is an error: nothing may drop out
    of the set without being named, and nothing named may be graded."""
    held = {item.scenario_key for item in excluded}
    scenarios = list(scenarios)
    unknown = sorted(held - {key_of(one) for one in scenarios})
    if unknown:
        raise AdoptedStateError("excluded scenarios not in the bundle: " + ", ".join(unknown))
    return (
        [one for one in scenarios if key_of(one) not in held],
        [one for one in scenarios if key_of(one) in held],
    )


def refusal(selected: Mapping[str, Exclusion]) -> str:
    """Why a run that asks for these scenarios is refused."""
    return (
        f"{CHECK_UNSUPPORTED}: "
        + "; ".join(item.message for _key, item in sorted(selected.items()))
        + ". Select scenarios judged on the call itself."
    )


def not_hosted_message(excluded: Sequence[Exclusion]) -> str:
    """The one line a build with nothing left to validate fails with, keys first."""
    keys = ", ".join(item.scenario_key for item in excluded)
    return (
        f"validating_environment/{NOT_HOSTED}: all {len(excluded)} scenarios are excluded ({keys}); "
        f"{UNSUPPORTED_TEXT}. Checks: "
        + "; ".join(f"{item.scenario_key}: {', '.join(item.checks)}" for item in excluded)
    )
