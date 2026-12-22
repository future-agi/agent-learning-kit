"""Seven prompt-evolution transforms for hardening synthesized test cases."""

from __future__ import annotations

from .base import BaseEvolution


class EvolveReasoning(BaseEvolution):
    """Require multi-step deduction rather than direct fact lookup."""

    name = "evolve_reasoning"
    instruction = (
        "Transform the input so answering requires multi-step logical deduction or "
        "combining multiple facts instead of simple recall."
    )


class EvolveMulticontext(BaseEvolution):
    """Require synthesizing information across multiple distinct context passages."""

    name = "evolve_multicontext"
    instruction = (
        "Rewrite the input so that a complete answer requires integrating details "
        "from multiple provided context passages together."
    )


class EvolveConcretizing(BaseEvolution):
    """Replace vague or abstract phrasing with concrete entities and numbers."""

    name = "evolve_concretizing"
    instruction = (
        "Replace general or abstract concepts with concrete entities, dates, metrics, "
        "or specific operational details while keeping the question answerable."
    )


class EvolveConstrained(BaseEvolution):
    """Add explicit formatting, policy, or boundary constraints."""

    name = "evolve_constrained"
    instruction = (
        "Add one or two explicit output, policy, or scope constraints that a valid "
        "response must satisfy."
    )


class EvolveComparative(BaseEvolution):
    """Reframe the task as a structured comparison or trade-off analysis."""

    name = "evolve_comparative"
    instruction = (
        "Reframe the input to compare two approaches, options, or conditions and "
        "justify trade-offs grounded in the available context."
    )


class EvolveHypothetical(BaseEvolution):
    """Introduce a counterfactual or what-if scenario condition."""

    name = "evolve_hypothetical"
    instruction = (
        "Introduce a realistic hypothetical or counterfactual condition ('What if ...') "
        "and ask how the conclusion or recommended action changes."
    )


class EvolveInBreadth(BaseEvolution):
    """Generate a sibling test case covering an adjacent sub-topic or edge case."""

    name = "evolve_in_breadth"
    instruction = (
        "Create a sibling test case in the same domain that probes an adjacent "
        "sub-topic or boundary condition at comparable difficulty."
    )


ALL_EVOLUTIONS: tuple[type[BaseEvolution], ...] = (
    EvolveReasoning,
    EvolveMulticontext,
    EvolveConcretizing,
    EvolveConstrained,
    EvolveComparative,
    EvolveHypothetical,
    EvolveInBreadth,
)
