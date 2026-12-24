"""Lightweight knowledge graph and Ragas-style single/multi-hop synthesizers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from .base import BaseSource, derive_case_id, extract_case_dicts, invoke_llm
from .sources import chunk_document
from .types import KnowledgeEdge, KnowledgeGraph, KnowledgeNode, LLMCallable, SynthesizedCase

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "also",
        "because",
        "before",
        "between",
        "could",
        "from",
        "have",
        "into",
        "more",
        "other",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "using",
        "very",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "would",
    }
)


def extract_key_terms(text: str, *, max_terms: int = 24) -> tuple[str, ...]:
    """Extract deterministic lowercase domain terms without external NLP dependencies."""
    counts: dict[str, int] = {}
    for match in _WORD_RE.findall(text):
        token = match.lower()
        if token in _STOPWORDS:
            continue
        counts[token] = counts.get(token, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return tuple(term for term, _ in ranked[:max_terms])


def build_knowledge_graph(
    documents: Sequence[str],
    *,
    chunk_size: int = 800,
    overlap: int = 100,
    min_shared_terms: int = 1,
) -> KnowledgeGraph:
    """Build a lightweight KnowledgeGraph linking chunks that share domain terms."""
    graph = KnowledgeGraph()
    nodes: list[KnowledgeNode] = []
    node_idx = 0
    for doc_idx, doc in enumerate(documents):
        if not isinstance(doc, str) or not doc.strip():
            continue
        for chunk_idx, chunk in enumerate(
            chunk_document(doc, chunk_size=chunk_size, overlap=overlap)
        ):
            node = KnowledgeNode(
                id=f"node_{node_idx}",
                text=chunk,
                terms=extract_key_terms(chunk),
                metadata={"document_index": doc_idx, "chunk_index": chunk_idx},
            )
            graph.add_node(node)
            nodes.append(node)
            node_idx += 1

    for i, left in enumerate(nodes):
        left_set = set(left.terms)
        if not left_set:
            continue
        for right in nodes[i + 1 :]:
            shared = sorted(left_set.intersection(right.terms))
            if len(shared) >= min_shared_terms:
                denom = max(len(left_set), len(right.terms), 1)
                weight = round(len(shared) / denom, 4)
                graph.add_edge(
                    KnowledgeEdge(
                        source_id=left.id,
                        target_id=right.id,
                        shared_terms=tuple(shared),
                        weight=weight,
                    )
                )
    return graph


class SingleHopSpecificSynthesizer(BaseSource):
    """Synthesize concrete single-hop questions grounded in one knowledge node."""

    name = "single_hop_specific"

    def __init__(self, graph: KnowledgeGraph) -> None:
        self.graph = graph

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        nodes = self.graph.nodes
        if not nodes or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            node = nodes[idx % len(nodes)]
            focus = ", ".join(node.terms[:5]) or "key facts"
            prompt = (
                "Generate one specific single-hop factual question grounded in this passage.\n"
                f"Focus terms: {focus}\n"
                f"Passage:\n{node.text}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(llm, prompt, system="Generate single-hop specific QA in JSON.")
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, node.id, idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=(node.text,),
                    source=self.name,
                    metadata={"node_ids": [node.id], "hop_count": 1, "style": "specific"},
                )
            )
        return cases


class MultiHopAbstractSynthesizer(BaseSource):
    """Synthesize abstract multi-hop questions across connected knowledge-graph paths."""

    name = "multi_hop_abstract"

    def __init__(self, graph: KnowledgeGraph, *, hops: int = 2) -> None:
        self.graph = graph
        self.hops = hops

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        paths = self.graph.find_multi_hop_paths(hops=self.hops, max_paths=max(count * 2, 10))
        if not paths or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            path = paths[idx % len(paths)]
            passages = "\n\n---\n\n".join(node.text for node in path)
            prompt = (
                "Generate one abstract, high-level reasoning question that requires combining "
                "concepts across all connected passages below.\n"
                f"Passages:\n{passages}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(llm, prompt, system="Generate multi-hop abstract QA in JSON.")
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, "+".join(n.id for n in path), idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=tuple(n.text for n in path),
                    source=self.name,
                    metadata={
                        "node_ids": [n.id for n in path],
                        "hop_count": len(path),
                        "style": "abstract",
                    },
                )
            )
        return cases


class MultiHopSpecificSynthesizer(BaseSource):
    """Synthesize concrete multi-hop questions linking specific entities across nodes."""

    name = "multi_hop_specific"

    def __init__(self, graph: KnowledgeGraph, *, hops: int = 2) -> None:
        self.graph = graph
        self.hops = hops

    def generate(
        self, llm: LLMCallable, *, count: int = 3, **kwargs: Any
    ) -> list[SynthesizedCase]:
        paths = self.graph.find_multi_hop_paths(hops=self.hops, max_paths=max(count * 2, 10))
        if not paths or count <= 0:
            return []
        cases: list[SynthesizedCase] = []
        for idx in range(count):
            path = paths[idx % len(paths)]
            passages = "\n\n---\n\n".join(node.text for node in path)
            prompt = (
                "Generate one specific, detail-oriented question that requires linking "
                "concrete facts from every connected passage below.\n"
                f"Passages:\n{passages}\n\n"
                'Return JSON: {"input": "...", "expected_output": "..."}'
            )
            raw = invoke_llm(llm, prompt, system="Generate multi-hop specific QA in JSON.")
            item = extract_case_dicts(raw)[0]
            inp = str(item.get("input") or "").strip() or raw.strip()
            exp = item.get("expected_output")
            cases.append(
                SynthesizedCase(
                    id=derive_case_id(self.name, "+".join(n.id for n in path), idx),
                    input=inp,
                    expected_output=(
                        str(exp).strip() if isinstance(exp, str) and exp.strip() else None
                    ),
                    context=tuple(n.text for n in path),
                    source=self.name,
                    metadata={
                        "node_ids": [n.id for n in path],
                        "hop_count": len(path),
                        "style": "specific",
                    },
                )
            )
        return cases
