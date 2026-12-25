"""Unit tests for the fi.evals.synthesizer package."""

from __future__ import annotations

import json

import pytest

from fi.evals.synthesizer import (
    ALL_EVOLUTIONS,
    EvolveComparative,
    EvolveConcretizing,
    EvolveConstrained,
    EvolveHypothetical,
    EvolveInBreadth,
    EvolveMulticontext,
    EvolveReasoning,
    MultiHopAbstractSynthesizer,
    MultiHopSpecificSynthesizer,
    SingleHopSpecificSynthesizer,
    SynthConversationalMultiturn,
    SynthFromContexts,
    SynthFromDocs,
    SynthFromGoldens,
    SynthFromScratch,
    SynthesisPipeline,
    SynthesizedCase,
    build_knowledge_graph,
    chunk_document,
    parse_json_payload,
)


class StubLLM:
    def __init__(self, responses: list[str] | None = None) -> None:
        self.responses = list(responses or [])
        self.prompts: list[tuple[str, str | None]] = []

    def generate(self, prompt: str, *, system: str | None = None) -> str:
        idx = len(self.prompts)
        self.prompts.append((prompt, system))
        if idx < len(self.responses):
            return self.responses[idx]
        return json.dumps(
            {
                "input": f"Synthesized input #{idx + 1}",
                "expected_output": f"Expected answer #{idx + 1}",
            }
        )


def test_chunk_document_and_fenced_json_parsing():
    chunks = chunk_document("A" * 100 + "B" * 100, chunk_size=120, overlap=20)
    assert len(chunks) == 2
    assert chunks[0].endswith("B" * 20)
    assert parse_json_payload('```json\n{"ok": true}\n```') == {"ok": True}


def test_all_five_sources_generate_valid_cases():
    llm = StubLLM()

    docs_cases = SynthFromDocs(["Refunds are issued within 14 days for annual plans."]).generate(
        llm, count=2
    )
    assert len(docs_cases) == 2
    assert all(c.source == "synth_from_docs" and len(c.context) == 1 for c in docs_cases)

    ctx_cases = SynthFromContexts(["Context A", "Context B"]).generate(llm, count=2)
    assert len(ctx_cases) == 2
    assert [c.context[0] for c in ctx_cases] == ["Context A", "Context B"]

    scratch_llm = StubLLM(
        [
            json.dumps(
                [
                    {"input": "How do I reset my API key?", "expected_output": "Open Settings."},
                    {"input": "How do I invite a member?", "expected_output": "Open Team."},
                ]
            )
        ]
    )
    scratch_cases = SynthFromScratch("developer-platform", persona="Admin").generate(
        scratch_llm, count=2
    )
    assert len(scratch_cases) == 2
    assert scratch_cases[0].metadata["domain"] == "developer-platform"

    golden_cases = SynthFromGoldens(
        [{"input": "Cancel order 42", "expected_output": "Cancelled", "context": ["Order policy"]}]
    ).generate(llm, count=1)
    assert len(golden_cases) == 1
    assert golden_cases[0].context == ("Order policy",)

    conv_llm = StubLLM(
        [
            json.dumps(
                {
                    "input": "Hi, I need to reschedule.",
                    "expected_output": "Appointment moved to Thursday.",
                    "conversation": [
                        {"role": "user", "content": "Hi, I need to reschedule."},
                        {"role": "assistant", "content": "Which day works best?"},
                        {"role": "user", "content": "Thursday morning."},
                        {"role": "assistant", "content": "Moved to Thursday at 9 AM."},
                    ],
                }
            )
        ]
    )
    conv_cases = SynthConversationalMultiturn("Reschedule appointment", turns=4).generate(
        conv_llm, count=1
    )
    assert len(conv_cases) == 1
    assert len(conv_cases[0].conversation) == 4
    assert conv_cases[0].source == "synth_conversational_multiturn"


@pytest.mark.parametrize(
    "evo_cls",
    [
        EvolveReasoning,
        EvolveMulticontext,
        EvolveConcretizing,
        EvolveConstrained,
        EvolveComparative,
        EvolveHypothetical,
        EvolveInBreadth,
    ],
)
def test_all_seven_evolutions_preserve_lineage_and_transform_case(evo_cls):
    assert len(ALL_EVOLUTIONS) == 7
    base = SynthesizedCase(
        id="base_1",
        input="What is the refund policy?",
        expected_output="14 days.",
        context=("Annual plans allow refunds within 14 days.",),
        source="synth_from_docs",
    )
    evo = evo_cls()
    evolved = evo.evolve(
        base,
        lambda _prompt: json.dumps(
            {"input": f"Evolved via {evo.name}", "expected_output": "Updated answer"}
        ),
        extra_contexts=("Enterprise contracts require account-manager approval.",),
    )
    assert evolved.input == f"Evolved via {evo.name}"
    assert evolved.evolutions == (evo.name,)
    assert evolved.metadata["parent_id"] == "base_1"
    assert len(evolved.context) == 2


def test_knowledge_graph_and_ragas_style_synthesizers():
    docs = [
        "Billing service computes invoice totals using workspace usage meters and pricing tiers.",
        "Pricing tiers map workspace usage meters to monthly credit limits and overage alerts.",
        "Overage alerts notify workspace owners through Slack webhooks when credit limits trigger.",
    ]
    graph = build_knowledge_graph(docs, min_shared_terms=2)
    assert len(graph.nodes) == 3
    assert len(graph.edges) >= 2
    paths = graph.find_multi_hop_paths(hops=2)
    assert len(paths) >= 2

    llm = StubLLM()
    single = SingleHopSpecificSynthesizer(graph).generate(llm, count=2)
    abstract = MultiHopAbstractSynthesizer(graph, hops=2).generate(llm, count=2)
    specific = MultiHopSpecificSynthesizer(graph, hops=2).generate(llm, count=2)

    assert all(c.metadata["hop_count"] == 1 for c in single)
    assert all(c.metadata["hop_count"] == 2 and c.metadata["style"] == "abstract" for c in abstract)
    assert all(c.metadata["hop_count"] == 2 and c.metadata["style"] == "specific" for c in specific)
    assert all(len(c.context) == 2 for c in abstract + specific)


def test_pipeline_deduplicates_evolves_handles_errors_and_exports_jsonl():
    dup_llm = StubLLM(
        [
            json.dumps({"input": "Duplicate question?", "expected_output": "Yes"}),
            json.dumps({"input": "Duplicate question?", "expected_output": "Yes"}),
            json.dumps({"input": "Evolved question?", "expected_output": "Yes, with proof."}),
        ]
    )
    pipeline = SynthesisPipeline(
        sources=[SynthFromContexts(["Passage 1", "Passage 2"])],
        evolutions=[EvolveReasoning(), EvolveConstrained()],
        evolution_rounds=1,
        deduplicate=True,
    )
    result = pipeline.run(dup_llm, count_per_source=2)
    assert result.source_counts == {"synth_from_contexts": 1}
    assert result.evolution_counts == {"evolve_reasoning": 1}
    assert len(result.cases) == 1
    assert result.cases[0].evolutions == ("evolve_reasoning",)
    jsonl = SynthesisPipeline.export_jsonl(result)
    assert json.loads(jsonl)["input"] == "Evolved question?"

    def failing_llm(_prompt: str) -> str:
        raise RuntimeError("provider unavailable")

    tolerant = SynthesisPipeline(sources=[SynthFromContexts(["Passage 1"])], fail_fast=False)
    res_err = tolerant.run(failing_llm, count_per_source=1)
    assert res_err.cases == ()
    assert res_err.errors == ("source:synth_from_contexts:RuntimeError",)

    strict = SynthesisPipeline(sources=[SynthFromContexts(["Passage 1"])], fail_fast=True)
    with pytest.raises(RuntimeError, match="provider unavailable"):
        strict.run(failing_llm, count_per_source=1)
