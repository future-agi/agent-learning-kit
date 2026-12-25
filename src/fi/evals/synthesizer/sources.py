"""Built-in synthesis sources (docs, contexts, scratch, goldens, multi-turn)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .base import BaseSource, derive_case_id, extract_case_dicts, invoke_llm
from .types import LLMCallable, SynthesizedCase


def chunk_document(text: str, *, chunk_size: int = 800, overlap: int = 100) -> list[str]:
    """Split ``text`` into deterministic overlapping character chunks."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must satisfy 0 <= overlap < chunk_size")
    step = chunk_size - overlap
    chunks: list[str] = []
    start = 0
    while start < len(cleaned):
        chunk = cleaned[start : start + chunk_size].strip()
        if chunk:
            chunks.append(chunk)
        if start + chunk_size >= len(cleaned):
            break
        start += step
    return chunks


class SynthFromDocs(BaseSource):
    """Synthesize test cases by chunking raw documents."""

    name = "synth_from_docs"

    def __init__(
        self,
        documents: Sequence[str],
        *,
        chunk_size: int = 800,
        overlap: int = 100,
    ) -> None:
        self.documents = tuple(doc for doc in documents if isinstance(doc, str) and doc.strip())
        self.chunk_size = chunk_size
        self.overlap = overlap

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        chunks: list[tuple[int, str]] = []
        for doc_idx, doc in enumerate(self.documents):
            for chunk in chunk_document(doc, chunk_size=self.chunk_size, overlap=self.overlap):
                chunks.append((doc_idx, chunk))
        if not chunks or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            doc_idx, chunk = chunks[idx % len(chunks)]
            prompt = (
                "Generate one grounded evaluation test case from this document excerpt.\n"
                f"Excerpt:\n{chunk}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(llm, prompt, system="Generate grounded QA test cases in JSON.")
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, chunk, idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=(chunk,),
                    source=self.name,
                    metadata={"document_index": doc_idx},
                )
            )
        return cases


class SynthFromContexts(BaseSource):
    """Synthesize test cases directly from pre-chunked context passages."""

    name = "synth_from_contexts"

    def __init__(self, contexts: Sequence[str]) -> None:
        self.contexts = tuple(
            ctx.strip() for ctx in contexts if isinstance(ctx, str) and ctx.strip()
        )

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        if not self.contexts or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            ctx = self.contexts[idx % len(self.contexts)]
            prompt = (
                "Generate one evaluation test case answerable from the context below.\n"
                f"Context:\n{ctx}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(llm, prompt, system="Generate context-grounded test cases in JSON.")
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, ctx, idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=(ctx,),
                    source=self.name,
                    metadata={"context_index": idx % len(self.contexts)},
                )
            )
        return cases


class SynthFromScratch(BaseSource):
    """Synthesize test cases from a domain/task specification without seed documents."""

    name = "synth_from_scratch"

    def __init__(
        self,
        domain: str,
        *,
        task_description: str = "",
        persona: str = "",
    ) -> None:
        if not isinstance(domain, str) or not domain.strip():
            raise ValueError("domain must be a non-empty string")
        self.domain = domain.strip()
        self.task_description = task_description.strip()
        self.persona = persona.strip()

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        if count <= 0:
            return []
        prompt = (
            f"Generate {count} diverse evaluation test cases for the domain '{self.domain}'.\n"
            f"Task: {self.task_description or 'General domain evaluation'}\n"
            f"Persona: {self.persona or 'End user'}\n\n"
            'Return a JSON list of objects: [{"input": "...", "expected_output": "..."}]'
        )
        raw = invoke_llm(llm, prompt, system="Generate realistic evaluation test cases in JSON.")
        items = extract_case_dicts(raw)[:count]
        cases: list[SynthesizedCase] = []
        for idx, item in enumerate(items):
            inp = str(item.get("input") or "").strip()
            if not inp:
                continue
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, f"{self.domain}:{inp}", idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    source=self.name,
                    metadata={"domain": self.domain, "persona": self.persona or None},
                )
            )
        return cases


class SynthFromGoldens(BaseSource):
    """Synthesize diverse variations derived from existing golden examples."""

    name = "synth_from_goldens"

    def __init__(self, goldens: Sequence[Mapping[str, Any]]) -> None:
        self.goldens = tuple(dict(g) for g in goldens if isinstance(g, Mapping) and g.get("input"))

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        if not self.goldens or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            golden = self.goldens[idx % len(self.goldens)]
            prompt = (
                "Generate one fresh evaluation test case inspired by this golden example, "
                "preserving format and difficulty while changing the specifics.\n"
                f"Golden:\n{json.dumps(golden, sort_keys=True)}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(
                llm, prompt, system="Generate golden-derived test variations in JSON."
            )
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            ctx_raw = golden.get("context")
            ctx = (
                tuple(str(c) for c in ctx_raw if str(c).strip())
                if isinstance(ctx_raw, (list, tuple))
                else ((str(ctx_raw),) if isinstance(ctx_raw, str) and ctx_raw.strip() else ())
            )
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, str(golden.get("input")), idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=ctx,
                    source=self.name,
                    metadata={"golden_index": idx % len(self.goldens)},
                )
            )
        return cases


class SynthConversationalMultiturn(BaseSource):
    """Synthesize multi-turn user/assistant conversation test cases."""

    name = "synth_conversational_multiturn"

    def __init__(
        self,
        goal: str,
        *,
        turns: int = 4,
        persona: str = "Customer",
        context: Sequence[str] = (),
    ) -> None:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        if turns < 2:
            raise ValueError("turns must be >= 2")
        self.goal = goal.strip()
        self.turns = turns
        self.persona = persona.strip() or "Customer"
        self.context = tuple(c.strip() for c in context if isinstance(c, str) and c.strip())

    def generate(
        self, llm: LLMCallable, *, count: int = 2, **kwargs: Any
    ) -> list[SynthesizedCase]:
        if count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            prompt = (
                f"Generate a {self.turns}-turn conversation between '{self.persona}' (role=user) "
                f"and an assistant (role=assistant) pursuing goal: {self.goal}.\n"
                'Return JSON: {"input": "opening user turn", "expected_output": "final goal outcome", '
                '"conversation": [{"role": "user", "content": "..."}, '
                '{"role": "assistant", "content": "..."}]}'
            )
            raw = invoke_llm(
                llm, prompt, system="Generate realistic multi-turn dialogues in JSON."
            )
            item = extract_case_dicts(raw)[0]
            conv_raw = item.get("conversation")
            conversation: list[dict[str, str]] = []
            if isinstance(conv_raw, list):
                for turn in conv_raw:
                    if isinstance(turn, Mapping) and turn.get("content"):
                        role = str(turn.get("role") or "user").strip()
                        conversation.append({"role": role, "content": str(turn["content"]).strip()})
            inp = str(item.get("input") or "").strip()
            if not inp and conversation:
                inp = conversation[0]["content"]
            if not inp:
                inp = self.goal
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, f"{self.goal}:{inp}", idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=self.context,
                    conversation=tuple(conversation),
                    source=self.name,
                    metadata={
                        "goal": self.goal,
                        "persona": self.persona,
                        "requested_turns": self.turns,
                    },
                )
            )
        return cases
