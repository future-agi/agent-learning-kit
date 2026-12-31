"""Self-contained ALK multi-archetype benchmark runners package.

Exports:
- :class:`FunctionCallingBenchmarkRunner` (Runner 2: BFCL v3 & ToolBench)
- :class:`VerifiableReasoningBenchmarkRunner` (Runner 3: Reasoning Core, GSM8K, MATH-500, HumanEval+, MBPP+)
- :class:`ContainerShellTaskRunner` (Runner 4: Terminal-Bench, OSWorld, Cybench)
- :class:`RepoPatchSWERunner` (Runner 5: SWE-bench Verified & Multilingual)
"""

from __future__ import annotations

import importlib
import importlib.util
from typing import Any

from .function_calling import FunctionCallingBenchmarkRunner
from .verifiable_reasoning import VerifiableReasoningBenchmarkRunner

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CardArithmeticRunner": (
        "fi.alk.bench.runners.card_arithmetic",
        "CardArithmeticRunner",
    ),
    "ContainerShellTaskRunner": (
        "fi.alk.bench.runners.container_shell",
        "ContainerShellTaskRunner",
    ),
    "DiscreteEventOpsRunner": (
        "fi.alk.bench.runners.discrete_event",
        "DiscreteEventOpsRunner",
    ),
    "HarborBundleTaskRunner": (
        "fi.alk.bench.runners.harbor_bundle",
        "HarborBundleTaskRunner",
    ),
    "NotebookCellsRunner": (
        "fi.alk.bench.runners.notebook_cells",
        "NotebookCellsRunner",
    ),
    "RepoPatchSWERunner": ("fi.alk.bench.runners.repo_patch_swe", "RepoPatchSWERunner"),
    "RetroSynthesisRunner": (
        "fi.alk.bench.runners.retro",
        "RetroSynthesisRunner",
    ),
    "StatefulGameRunner": (
        "fi.alk.bench.runners.game",
        "StatefulGameRunner",
    ),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        mod_name, attr_name = _LAZY_EXPORTS[name]
        if importlib.util.find_spec(mod_name) is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        mod = importlib.import_module(mod_name)
        return getattr(mod, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CardArithmeticRunner",
    "ContainerShellTaskRunner",
    "DiscreteEventOpsRunner",
    "FunctionCallingBenchmarkRunner",
    "HarborBundleTaskRunner",
    "NotebookCellsRunner",
    "RepoPatchSWERunner",
    "RetroSynthesisRunner",
    "StatefulGameRunner",
    "VerifiableReasoningBenchmarkRunner",
]
