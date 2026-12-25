"""Composable synthesis pipeline chaining sources, deduplication, and evolutions."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .base import BaseEvolution, BaseSource
from .types import LLMCallable, SynthesisResult, SynthesizedCase


class SynthesisPipeline:
    """Orchestrate one or more sources followed by optional evolution rounds."""

    def __init__(
        self,
        sources: Sequence[BaseSource],
        *,
        evolutions: Sequence[BaseEvolution] = (),
        evolution_rounds: int = 1,
        deduplicate: bool = True,
        fail_fast: bool = False,
    ) -> None:
        if evolution_rounds < 0:
            raise ValueError("evolution_rounds must be >= 0")
        self.sources = tuple(sources)
        self.evolutions = tuple(evolutions)
        self.evolution_rounds = evolution_rounds
        self.deduplicate = deduplicate
        self.fail_fast = fail_fast

    def run(
        self,
        llm: LLMCallable,
        *,
        count_per_source: int = 3,
        source_kwargs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> SynthesisResult:
        cases: list[SynthesizedCase] = []
        source_counts: dict[str, int] = {}
        evolution_counts: dict[str, int] = {}
        errors: list[str] = []
        seen_inputs: set[str] = set()

        for source in self.sources:
            extra = dict((source_kwargs or {}).get(source.name, {}))
            try:
                produced = source.generate(llm, count=count_per_source, **extra)
            except Exception as exc:
                if self.fail_fast:
                    raise
                errors.append(f"source:{source.name}:{type(exc).__name__}")
                continue

            added = 0
            for case in produced:
                norm = case.input.strip().lower()
                if self.deduplicate and norm in seen_inputs:
                    continue
                seen_inputs.add(norm)
                cases.append(case)
                added += 1
            source_counts[source.name] = source_counts.get(source.name, 0) + added

        all_contexts = tuple(
            dict.fromkeys(ctx for case in cases for ctx in case.context if ctx.strip())
        )

        if self.evolutions and self.evolution_rounds > 0:
            for _ in range(self.evolution_rounds):
                next_cases: list[SynthesizedCase] = []
                for idx, case in enumerate(cases):
                    evo = self.evolutions[idx % len(self.evolutions)]
                    extra_ctx = tuple(c for c in all_contexts if c not in case.context)[:2]
                    try:
                        evolved = evo.evolve(case, llm, extra_contexts=extra_ctx)
                    except Exception as exc:
                        if self.fail_fast:
                            raise
                        errors.append(f"evolution:{evo.name}:{type(exc).__name__}")
                        next_cases.append(case)
                        continue
                    evolution_counts[evo.name] = evolution_counts.get(evo.name, 0) + 1
                    next_cases.append(evolved)
                cases = next_cases

        return SynthesisResult(
            cases=tuple(cases),
            source_counts=source_counts,
            evolution_counts=evolution_counts,
            errors=tuple(errors),
        )

    @staticmethod
    def export_jsonl(result: SynthesisResult) -> str:
        """Serialize synthesized cases to newline-delimited JSON."""
        return "\n".join(
            json.dumps(case.model_dump(mode="json"), sort_keys=True) for case in result.cases
        )
