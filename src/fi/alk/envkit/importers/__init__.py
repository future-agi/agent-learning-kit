"""External RL ecosystem importer registry and lazy CLI hooks."""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from .contracts import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    REPO_RE,
    SHA40_RE,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    Importer,
    ImportResult,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)

__all__ = [
    "IMPORTERS",
    "OCI_DIGEST_RE",
    "PIN_SCHEMA_ID",
    "PIN_SCHEMA_PATH",
    "REPO_RE",
    "SHA40_RE",
    "UPSTREAM_LOCK_FILENAME",
    "Ecosystem",
    "Fetcher",
    "ImportErrorCode",
    "ImportResult",
    "Importer",
    "SourceKind",
    "StorageTier",
    "UpstreamImportError",
    "UpstreamProbe",
    "UpstreamRef",
    "detect_ecosystem",
    "dispatch_cli_subcommand",
    "get_importer",
    "load_builtin_importers",
    "register",
    "register_cli_subcommands",
]

IMPORTERS: dict[Ecosystem, Importer] = {}

_BUILTIN_MODULES: tuple[str, ...] = (
    "harbor",
    "mimo",
    "nemo_gym",
    "verifiers",
    "skyrl_verl",
)

# Deterministic tie-breaker when two detectors return equal scores (higher wins).
_ECOSYSTEM_SPECIFICITY_RANK: dict[Ecosystem, int] = {
    Ecosystem.MIMO: 5,
    Ecosystem.HARBOR: 4,
    Ecosystem.NEMO_GYM: 3,
    Ecosystem.SKYRL_VERL: 2,
    Ecosystem.VERIFIERS: 1,
}


def register(importer: Importer) -> Importer:
    """Register an ecosystem importer instance in the process registry."""
    IMPORTERS[importer.ecosystem] = importer
    return importer


def load_builtin_importers() -> Mapping[Ecosystem, Importer]:
    """Lazily import all built-in ecosystem importer modules if present."""
    for mod_name in _BUILTIN_MODULES:
        try:
            importlib.import_module(f"{__name__}.{mod_name}")
        except ModuleNotFoundError as exc:
            if exc.name == f"{__name__}.{mod_name}":
                continue
            raise
    return MappingProxyType(IMPORTERS)


def get_importer(ecosystem: Ecosystem | str) -> Importer:
    eco = ecosystem if isinstance(ecosystem, Ecosystem) else Ecosystem(ecosystem)
    if eco not in IMPORTERS:
        load_builtin_importers()
    if eco not in IMPORTERS:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"No importer registered for ecosystem {eco.value!r}.",
            "Verify the ecosystem name (harbor, mimo, nemo_gym, verifiers, skyrl_verl).",
        )
    return IMPORTERS[eco]


def detect_ecosystem(probe: UpstreamProbe) -> tuple[Ecosystem, float] | None:
    """Return the highest-scoring ecosystem with score > 0, or None.

    Ties are broken deterministically by specificity rank
    (``MIMO > HARBOR > NEMO_GYM > SKYRL_VERL > VERIFIERS``) rather than
    dict insertion order.
    """
    importers = load_builtin_importers()
    best: tuple[Ecosystem, float] | None = None
    best_rank = -1
    for eco, imp in importers.items():
        score = float(imp.detect(probe))
        if score <= 0.0:
            continue
        rank = _ECOSYSTEM_SPECIFICITY_RANK.get(eco, 0)
        if best is None or (score, rank) > (best[1], best_rank):
            best = (eco, score)
            best_rank = rank
    return best


def register_cli_subcommands(
    subparsers: Any,
    add_local_only: Callable[[argparse.ArgumentParser], None],
) -> None:
    """Delegate CLI subcommand registration to importers.cli once installed."""
    try:
        cli_mod = importlib.import_module(f"{__name__}.cli")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.cli":
            return
        raise
    cli_mod.register_cli_subcommands(subparsers, add_local_only)


def dispatch_cli_subcommand(
    subcommand: str,
    parsed: argparse.Namespace,
) -> int | None:
    """Delegate CLI dispatch to importers.cli once installed."""
    try:
        cli_mod = importlib.import_module(f"{__name__}.cli")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.cli":
            return None
        raise
    return cli_mod.dispatch_cli_subcommand(subcommand, parsed)
