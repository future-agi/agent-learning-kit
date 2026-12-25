"""Data models for the evaluation test-data synthesizer."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


@runtime_checkable
class LLMClient(Protocol):
    """Minimal synchronous text-generation interface for synthesizer backends."""

    def generate(self, prompt: str, *, system: str | None = None) -> str: ...


LLMCallable = LLMClient | Callable[[str], str]


class SynthesizedCase(BaseModel):
    """One synthesized evaluation test case."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    input: str = Field(min_length=1)
    expected_output: str | None = None
    context: tuple[str, ...] = ()
    conversation: tuple[dict[str, str], ...] = ()
    source: str = Field(min_length=1)
    evolutions: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


class SynthesisResult(BaseModel):
    """Aggregate output of a synthesis pipeline run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cases: tuple[SynthesizedCase, ...] = ()
    source_counts: dict[str, int] = Field(default_factory=dict)
    evolution_counts: dict[str, int] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()


class KnowledgeNode(BaseModel):
    """One document chunk node in a lightweight synthesis knowledge graph."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    terms: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeEdge(BaseModel):
    """Undirected semantic overlap edge between two knowledge nodes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    shared_terms: tuple[str, ...] = ()
    weight: float = Field(ge=0.0)


class KnowledgeGraph:
    """Pure-Python lightweight graph connecting document nodes by shared terms."""

    def __init__(self) -> None:
        self._nodes: dict[str, KnowledgeNode] = {}
        self._edges: list[KnowledgeEdge] = []
        self._adjacency: dict[str, list[KnowledgeEdge]] = {}

    @property
    def nodes(self) -> tuple[KnowledgeNode, ...]:
        return tuple(self._nodes.values())

    @property
    def edges(self) -> tuple[KnowledgeEdge, ...]:
        return tuple(self._edges)

    def add_node(self, node: KnowledgeNode) -> None:
        self._nodes[node.id] = node
        self._adjacency.setdefault(node.id, [])

    def get_node(self, node_id: str) -> KnowledgeNode | None:
        return self._nodes.get(node_id)

    def add_edge(self, edge: KnowledgeEdge) -> None:
        if edge.source_id not in self._nodes or edge.target_id not in self._nodes:
            raise ValueError("both edge endpoints must exist in the graph")
        self._edges.append(edge)
        self._adjacency[edge.source_id].append(edge)
        reverse = KnowledgeEdge(
            source_id=edge.target_id,
            target_id=edge.source_id,
            shared_terms=edge.shared_terms,
            weight=edge.weight,
        )
        self._adjacency[edge.target_id].append(reverse)

    def neighbors(self, node_id: str) -> tuple[KnowledgeNode, ...]:
        edges = self._adjacency.get(node_id, [])
        ordered = sorted(edges, key=lambda e: (-e.weight, e.target_id))
        return tuple(self._nodes[e.target_id] for e in ordered if e.target_id in self._nodes)

    def find_multi_hop_paths(
        self, *, hops: int = 2, max_paths: int = 20
    ) -> list[tuple[KnowledgeNode, ...]]:
        """Return deterministic distinct node paths of length ``hops`` (``hops >= 2``)."""
        if hops < 2:
            raise ValueError("hops must be >= 2")
        paths: list[tuple[KnowledgeNode, ...]] = []
        seen_sets: set[frozenset[str]] = set()
        for start_id in sorted(self._nodes):
            stack: list[list[str]] = [[start_id]]
            while stack and len(paths) < max_paths:
                current = stack.pop(0)
                if len(current) == hops:
                    key = frozenset(current)
                    if key not in seen_sets:
                        seen_sets.add(key)
                        paths.append(tuple(self._nodes[nid] for nid in current))
                    continue
                for nb in self.neighbors(current[-1]):
                    if nb.id not in current:
                        stack.append([*current, nb.id])
            if len(paths) >= max_paths:
                break
        return paths
