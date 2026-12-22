"""Base abstractions and pure LLM/JSON helpers for synthesis."""

from __future__ import annotations

import hashlib
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

from .types import LLMCallable, LLMClient, SynthesizedCase

_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


def derive_case_id(source: str, seed: str, index: int) -> str:
    digest = hashlib.sha256(f"{source}\x1f{seed}\x1f{index}".encode("utf-8")).hexdigest()[:16]
    return f"synth_{digest}"


def invoke_llm(llm: LLMCallable, prompt: str, *, system: str | None = None) -> str:
    if isinstance(llm, LLMClient):
        raw = llm.generate(prompt, system=system)
    elif callable(llm):
        raw = llm(prompt)
    else:
        raise TypeError("llm must implement .generate(prompt, system=...) or be callable")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("LLM returned an empty response")
    return raw.strip()


def parse_json_payload(raw: str) -> Any:
    text = raw.strip()
    match = _FENCE_RE.match(text)
    if match:
        text = match.group(1).strip()
    return json.loads(text)


def extract_case_dicts(raw: str) -> list[dict[str, Any]]:
    """Parse a JSON list or dict from LLM output, falling back to plain-text input."""
    try:
        parsed = parse_json_payload(raw)
    except ValueError:
        return [{"input": raw.strip()}]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("cases"), list):
            return [item for item in parsed["cases"] if isinstance(item, dict)]
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return [{"input": str(parsed)}]


class BaseSource(ABC):
    """Produces initial synthesized evaluation cases from an input seed."""

    name: str

    @abstractmethod
    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        """Synthesize up to ``count`` test cases using ``llm``."""


class BaseEvolution(ABC):
    """Transforms an existing synthesized case into a harder or more specific variant."""

    name: str
    instruction: str

    def evolve(
        self,
        case: SynthesizedCase,
        llm: LLMCallable,
        *,
        extra_contexts: Sequence[str] = (),
    ) -> SynthesizedCase:
        merged_contexts = tuple(dict.fromkeys([*case.context, *extra_contexts]))
        context_block = "\n\n".join(merged_contexts) if merged_contexts else "(none)"
        prompt = (
            f"Rewrite the evaluation input using the '{self.name}' evolution.\n"
            f"Instruction: {self.instruction}\n\n"
            f"Original input:\n{case.input}\n\n"
            f"Available context:\n{context_block}\n\n"
            'Return JSON: {"input": "...", "expected_output": "..."}'
        )
        raw = invoke_llm(
            llm,
            prompt,
            system="You evolve evaluation test cases. Respond with valid JSON only.",
        )
        items = extract_case_dicts(raw)
        first = items[0] if items else {}
        evolved_input = str(first.get("input") or "").strip() or raw.strip()
        expected = first.get("expected_output")
        evolved_expected = (
            str(expected).strip()
            if isinstance(expected, str) and expected.strip()
            else case.expected_output
        )
        new_evolutions = (*case.evolutions, self.name)
        return SynthesizedCase(
            id=derive_case_id(case.source, f"{case.id}:{self.name}", len(new_evolutions)),
            input=evolved_input,
            expected_output=evolved_expected,
            context=merged_contexts,
            conversation=case.conversation,
            source=case.source,
            evolutions=new_evolutions,
            metadata={**case.metadata, "parent_id": case.id, "last_evolution": self.name},
        )
