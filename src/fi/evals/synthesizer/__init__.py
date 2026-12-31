"""Test Data Synthesizer package for generating and evolving evaluation cases."""

from __future__ import annotations

from .base import BaseEvolution, BaseSource, derive_case_id, invoke_llm, parse_json_payload
from .evolutions import (
    ALL_EVOLUTIONS,
    EvolveComparative,
    EvolveConcretizing,
    EvolveConstrained,
    EvolveHypothetical,
    EvolveInBreadth,
    EvolveMulticontext,
    EvolveReasoning,
)
from .pipeline import SynthesisPipeline
from .ragas_style import (
    MultiHopAbstractSynthesizer,
    MultiHopSpecificSynthesizer,
    SingleHopSpecificSynthesizer,
    build_knowledge_graph,
    extract_key_terms,
)
from .sources import (
    SynthConversationalMultiturn,
    SynthFromContexts,
    SynthFromDocs,
    SynthFromGoldens,
    SynthFromScratch,
    chunk_document,
)
from .types import (
    KnowledgeEdge,
    KnowledgeGraph,
    KnowledgeNode,
    LLMCallable,
    LLMClient,
    SynthesisResult,
    SynthesizedCase,
)

__all__ = [
    "ALL_EVOLUTIONS",
    "BaseEvolution",
    "BaseSource",
    "EvolveComparative",
    "EvolveConcretizing",
    "EvolveConstrained",
    "EvolveHypothetical",
    "EvolveInBreadth",
    "EvolveMulticontext",
    "EvolveReasoning",
    "KnowledgeEdge",
    "KnowledgeGraph",
    "KnowledgeNode",
    "LLMCallable",
    "LLMClient",
    "MultiHopAbstractSynthesizer",
    "MultiHopSpecificSynthesizer",
    "SingleHopSpecificSynthesizer",
    "SynthConversationalMultiturn",
    "SynthFromContexts",
    "SynthFromDocs",
    "SynthFromGoldens",
    "SynthFromScratch",
    "SynthesisPipeline",
    "SynthesisResult",
    "SynthesizedCase",
    "build_knowledge_graph",
    "chunk_document",
    "derive_case_id",
    "extract_key_terms",
    "invoke_llm",
    "parse_json_payload",
]
