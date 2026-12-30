"""Bounded, ownership-aware policy engine for harness repair attempts."""

from __future__ import annotations

import os
import random
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from .diagnostics import HarnessDiagnostic, RepairOwner
from .failure_reasons import FailureReason, ReasonCode, reason_of
from .input_requests import InputPolicy, InputRequest, InputType, question_id
from .job import HarnessStage


SETUP_INVESTIGATION = "investigate source-declared runtime setup; cause unproven"


def is_chat_setup_investigation(diagnostics) -> bool:
    return (
        bool(diagnostics)
        and {item.code for item in diagnostics}
        in ({"chat_ingress_failed"}, {"credential_missing"}, {"chat_tool_evidence_unverified"})
        and all(
            item.code in {"chat_ingress_failed", "credential_missing", "chat_tool_evidence_unverified"}
            and item.component == "chat_ingress"
            and item.stage is HarnessStage.CONNECTING_AGENT
            and item.owner is RepairOwner.SOURCE
            for item in diagnostics
        )
    )


class RepairAction(str, Enum):
    CERTIFY = "certify"
    ASK = "ask"
    RETRY_INFRASTRUCTURE = "retry_infrastructure"
    RECOMPILE = "recompile"
    PATCH_ENVIRONMENT = "patch_environment"
    PATCH_SCENARIOS = "patch_scenarios"
    REJECT = "reject"


_NON_TERMINAL_ACTIONS = frozenset(
    {
        RepairAction.RETRY_INFRASTRUCTURE,
        RepairAction.RECOMPILE,
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.PATCH_SCENARIOS,
    }
)


class RepairPhase(str, Enum):
    RUNTIME = "runtime"
    ENVIRONMENT = "environment"
    SCENARIOS = "scenarios"


DEFAULT_HELD_CASE_SECONDS = 1200.0
HELD_CASE_MAX_SECONDS = 4 * 3600.0


# Held-case time a build gets for each case it was asked for, above the 20-minute floor: a thousand cases get the cap.
HELD_CASE_SECONDS_PER_CASE = 30.0
DEFAULT_HELD_CASE_ROUNDS = 3
HELD_CASE_MAX_ROUNDS = 10


def held_case_repair_seconds(cases: int = 0) -> float:
    """The held-case repair budget: `ALK_HELD_CASE_REPAIR_SECONDS` when it is a usable number of seconds (0 turns the
    rounds off), else 20 minutes or 30 s for each of the `cases` the build was asked for, whichever is longer, up to
    four hours."""
    scaled = min(HELD_CASE_MAX_SECONDS, max(DEFAULT_HELD_CASE_SECONDS, HELD_CASE_SECONDS_PER_CASE * max(cases, 0)))
    raw = os.getenv("ALK_HELD_CASE_REPAIR_SECONDS", "").strip()
    if not raw:
        return scaled
    try:
        configured = float(raw)
    except ValueError:
        return scaled
    return configured if 0.0 <= configured <= HELD_CASE_MAX_SECONDS else scaled


def held_case_rounds() -> int:
    """How many times held cases go back to the writer: `ALK_HELD_CASE_ROUNDS` (0 to 10), else 3."""
    try:
        configured = int(os.getenv("ALK_HELD_CASE_ROUNDS", "").strip())
    except ValueError:
        return DEFAULT_HELD_CASE_ROUNDS
    return configured if 0 <= configured <= HELD_CASE_MAX_ROUNDS else DEFAULT_HELD_CASE_ROUNDS


class RepairBudgets(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    compiler_candidates: int = Field(default=3, ge=0, le=10)
    runtime_patches: int = Field(default=8, ge=0, le=10)
    environment_patches: int = Field(default=4, ge=0, le=10)
    scenario_patches: int = Field(default=2, ge=0, le=10)
    # Wall time, from the first round, that handing held cases back to the writer may add to a validation: its
    # rewrites and the validations they cause. When it runs out the cases stay held with their reason; the build never
    # fails for it. Generous by default (`ALK_HELD_CASE_REPAIR_SECONDS`, 20 minutes).
    held_case_seconds: float = Field(default_factory=lambda: held_case_repair_seconds(), ge=0, le=HELD_CASE_MAX_SECONDS)
    # Rounds of handing held cases back (`ALK_HELD_CASE_ROUNDS`); each round is followed by a full live validation.
    held_case_rounds: int = Field(default_factory=held_case_rounds, ge=0, le=HELD_CASE_MAX_ROUNDS)
    infrastructure_retries_per_candidate: int = Field(default=2, ge=0, le=5)
    # Max environment/runtime patches allowed for the exact same infrastructure diagnostic
    # fingerprint set across distinct candidate hashes (alternating sets remain capped by
    # runtime_patches / environment_patches).
    infrastructure_stagnation_patches: int = Field(default=2, ge=1, le=10)
    infrastructure_initial_backoff_seconds: float = Field(default=1.0, ge=0, le=60)
    infrastructure_max_backoff_seconds: float = Field(default=30.0, ge=0, le=300)
    infrastructure_jitter_ratio: float = Field(default=0.2, ge=0, le=1)


class CandidateObservation(BaseModel):
    """Value-free result of validating one immutable candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_hash: str
    phase: RepairPhase
    diagnostics: tuple[HarnessDiagnostic, ...] = ()


class RepairDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence: int
    candidate_hash: str
    action: RepairAction
    reason: str
    diagnostic_fingerprints: tuple[str, ...]
    repair_strategies: tuple[str, ...] = ()
    retry_after_seconds: float | None = Field(default=None, ge=0)
    request: InputRequest | None = None


class RepairOutcome(str, Enum):
    APPLIED = "applied"
    FAILED = "failed"
    NO_MATERIAL_CHANGE = "no_material_change"


class RepairAttemptResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_sequence: int
    action: RepairAction
    before_candidate_hash: str
    after_candidate_hash: str | None = None
    outcome: RepairOutcome
    diagnostic_fingerprints: tuple[str, ...]


class RepairHistory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decisions: tuple[RepairDecision, ...]
    results: tuple[RepairAttemptResult, ...]
    compiler_candidates_used: int
    runtime_patches_used: int = 0
    environment_patches_used: int
    scenario_patches_used: int

    @model_serializer(mode="wrap")
    def _without_unrecorded_runtime_patches(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        data = handler(self)
        if "runtime_patches_used" not in self.model_fields_set:
            data.pop("runtime_patches_used", None)
        return data


class RepairController:
    """Select exactly one bounded action for each complete diagnostic set."""

    def __init__(
        self,
        budgets: RepairBudgets | None = None,
        *,
        rng: random.Random | None = None,
        input_policy: InputPolicy | None = None,
    ) -> None:
        self.budgets = budgets or RepairBudgets()
        self.input_policy = input_policy
        self._rng = rng or random.Random()
        self._compiler_candidates = 0
        self._runtime_patches = 0
        self._environment_patches = 0
        self._scenario_patches = 0
        self._infrastructure_retries: dict[str, int] = {}
        self._infrastructure_stagnation: dict[tuple[str, ...], int] = {}
        self._repair_signatures: set[tuple[str, tuple[str, ...]]] = set()
        self._history: list[RepairDecision] = []
        self._results: list[RepairAttemptResult] = []
        self._reopened: set[int] = set()

    @property
    def history(self) -> RepairHistory:
        return RepairHistory(
            decisions=tuple(self._history),
            results=tuple(self._results),
            compiler_candidates_used=self._compiler_candidates,
            runtime_patches_used=self._runtime_patches,
            environment_patches_used=self._environment_patches,
            scenario_patches_used=self._scenario_patches,
        )

    def _decision(
        self,
        observation: CandidateObservation,
        action: RepairAction,
        reason: str,
        diagnostics: tuple[HarnessDiagnostic, ...],
        retry_after_seconds: float | None = None,
        request: InputRequest | None = None,
    ) -> RepairDecision:
        decision = RepairDecision(
            sequence=len(self._history) + 1,
            candidate_hash=observation.candidate_hash,
            action=action,
            reason=reason,
            diagnostic_fingerprints=tuple(
                sorted({diagnostic.fingerprint for diagnostic in diagnostics})
            ),
            repair_strategies=tuple(
                sorted(
                    {
                        diagnostic.repair_strategy
                        for diagnostic in diagnostics
                        if diagnostic.repair_strategy
                    }
                )
            ),
            retry_after_seconds=retry_after_seconds,
            request=request,
        )
        self._history.append(decision)
        return decision

    def reopen(self, sequence: int) -> None:
        """Allow a terminal non-CERTIFY decision without a result yet to record a kit-adaptation result."""
        if sequence < 1:
            raise ValueError("repair_decision_sequence_unknown")
        try:
            decision = self._history[sequence - 1]
        except IndexError as exc:
            raise ValueError("repair_decision_sequence_unknown") from exc
        if decision.sequence != sequence:
            raise ValueError("repair_decision_sequence_unknown")
        if (
            decision.action is RepairAction.CERTIFY
            or decision.action in _NON_TERMINAL_ACTIONS
        ):
            raise ValueError("only_terminal_decision_can_be_reopened")
        if any(item.decision_sequence == sequence for item in self._results):
            raise ValueError("repair_decision_result_already_recorded")
        self._reopened.add(sequence)

    def record_result(
        self,
        decision_sequence: int,
        *,
        after_candidate_hash: str | None,
        outcome: RepairOutcome,
    ) -> RepairAttemptResult:
        """Attach the immutable result of executing one selected repair action."""

        if decision_sequence < 1:
            raise ValueError("repair_decision_sequence_unknown")
        try:
            decision = self._history[decision_sequence - 1]
        except IndexError as exc:
            raise ValueError("repair_decision_sequence_unknown") from exc
        if decision.sequence != decision_sequence:
            raise ValueError("repair_decision_sequence_unknown")
        if any(item.decision_sequence == decision_sequence for item in self._results):
            raise ValueError("repair_decision_result_already_recorded")
        if decision.action is RepairAction.CERTIFY or (
            decision.action is RepairAction.REJECT
            and decision_sequence not in self._reopened
        ):
            raise ValueError("terminal_repair_decision_has_no_execution_result")
        if (
            outcome is RepairOutcome.APPLIED
            and after_candidate_hash == decision.candidate_hash
            and (
                decision.action
                in {
                    RepairAction.RECOMPILE,
                    RepairAction.PATCH_ENVIRONMENT,
                    RepairAction.PATCH_SCENARIOS,
                }
                or decision_sequence in self._reopened
            )
        ):
            outcome = RepairOutcome.NO_MATERIAL_CHANGE
        result = RepairAttemptResult(
            decision_sequence=decision.sequence,
            action=decision.action,
            before_candidate_hash=decision.candidate_hash,
            after_candidate_hash=after_candidate_hash,
            outcome=outcome,
            diagnostic_fingerprints=decision.diagnostic_fingerprints,
        )
        self._results.append(result)
        return result

    def decide(
        self,
        observation: CandidateObservation,
        *,
        error: BaseException | None = None,
        reason: FailureReason | None = None,
        source: Path | None = None,
    ) -> RepairDecision:
        diagnostics = tuple(
            sorted(
                observation.diagnostics,
                key=lambda item: (item.owner.value, item.code, item.fingerprint),
            )
        )
        if not diagnostics:
            return self._decision(
                observation,
                RepairAction.CERTIFY,
                "candidate passed validation",
                diagnostics,
            )

        resolved_reason = (
            reason
            if reason is not None
            else (reason_of(error) if error is not None else None)
        )
        if self.input_policy is not None and resolved_reason is not None:
            req = self.input_policy.question_for(resolved_reason, source=source)
            if req is not None:
                return self._decision(
                    observation,
                    RepairAction.ASK,
                    f"awaiting typed user input: {req.question_id}",
                    diagnostics,
                    request=req,
                )
            if (
                self.input_policy.enabled
                and resolved_reason.code is ReasonCode.RUNTIME_ENV_VAR_MISSING
                and resolved_reason.candidates
                and question_id(
                    InputType.SUPPLY_MISSING_ENV_VAR, resolved_reason.candidates[0]
                )
                in self.input_policy.answered
            ):
                return self._decision(
                    observation,
                    RepairAction.REJECT,
                    "supplied environment variable is still missing at runtime",
                    diagnostics,
                )

        if (
            observation.phase is RepairPhase.ENVIRONMENT
            and is_chat_setup_investigation(diagnostics)
            and self._environment_patches < self.budgets.environment_patches
            and (
                observation.candidate_hash,
                tuple(sorted({d.fingerprint for d in diagnostics})),
            )
            not in self._repair_signatures
        ):
            self._environment_patches += 1
            self._repair_signatures.add(
                (
                    observation.candidate_hash,
                    tuple(sorted({d.fingerprint for d in diagnostics})),
                )
            )
            return self._decision(
                observation,
                RepairAction.PATCH_ENVIRONMENT,
                SETUP_INVESTIGATION,
                diagnostics,
            )

        blocking = tuple(
            diagnostic
            for diagnostic in diagnostics
            if diagnostic.owner
            in {RepairOwner.AGENT, RepairOwner.SOURCE, RepairOwner.UNSUPPORTED}
        )
        if blocking:
            return self._decision(
                observation,
                RepairAction.REJECT,
                "diagnostic ownership forbids harness repair",
                blocking,
            )

        infrastructure = tuple(
            diagnostic
            for diagnostic in diagnostics
            if diagnostic.owner is RepairOwner.INFRASTRUCTURE
        )
        if infrastructure:
            if any(not diagnostic.retryable for diagnostic in infrastructure):
                return self._decision(
                    observation,
                    RepairAction.REJECT,
                    "non-retryable infrastructure failure",
                    infrastructure,
                )
            used = self._infrastructure_retries.get(observation.candidate_hash, 0)
            if used >= self.budgets.infrastructure_retries_per_candidate:
                runtime_repairable = all(
                    diagnostic.code
                    in {"process_dependency_timeout", "tool_endpoint_unreachable"}
                    or (
                        diagnostic.code
                        in {
                            "chat_ingress_timeout",
                            "local_companion_service_unavailable",
                        }
                        and diagnostic.component == "chat_ingress"
                        and diagnostic.stage is HarnessStage.CONNECTING_AGENT
                    )
                    for diagnostic in infrastructure
                )
                if runtime_repairable and (
                    (
                        observation.phase is RepairPhase.RUNTIME
                        and self._runtime_patches < self.budgets.runtime_patches
                    )
                    or (
                        observation.phase is RepairPhase.ENVIRONMENT
                        and self._environment_patches < self.budgets.environment_patches
                    )
                ):
                    fingerprints = tuple(
                        sorted({item.fingerprint for item in infrastructure})
                    )
                    if (
                        self._infrastructure_stagnation.get(fingerprints, 0)
                        >= self.budgets.infrastructure_stagnation_patches
                    ):
                        return self._decision(
                            observation,
                            RepairAction.REJECT,
                            "infrastructure patches did not move the failure",
                            infrastructure,
                        )
                    signature = (observation.candidate_hash, fingerprints)
                    if signature not in self._repair_signatures:
                        self._repair_signatures.add(signature)
                        self._infrastructure_stagnation[fingerprints] = (
                            self._infrastructure_stagnation.get(fingerprints, 0) + 1
                        )
                        if observation.phase is RepairPhase.RUNTIME:
                            self._runtime_patches += 1
                        else:
                            self._environment_patches += 1
                        return self._decision(
                            observation,
                            RepairAction.PATCH_ENVIRONMENT,
                            "transient retries exhausted; inspect and revise the generated "
                            "runtime plan",
                            infrastructure,
                        )
                return self._decision(
                    observation,
                    RepairAction.REJECT,
                    "infrastructure retry budget exhausted for candidate",
                    infrastructure,
                )
            self._infrastructure_retries[observation.candidate_hash] = used + 1
            base = min(
                self.budgets.infrastructure_max_backoff_seconds,
                self.budgets.infrastructure_initial_backoff_seconds * (2**used),
            )
            jitter = self.budgets.infrastructure_jitter_ratio
            retry_after = base * self._rng.uniform(1 - jitter, 1 + jitter)
            return self._decision(
                observation,
                RepairAction.RETRY_INFRASTRUCTURE,
                "retry transient infrastructure failure with fresh runtime",
                infrastructure,
                retry_after_seconds=retry_after,
            )

        fingerprints = tuple(sorted({item.fingerprint for item in diagnostics}))
        signature = (observation.candidate_hash, fingerprints)
        if signature in self._repair_signatures:
            return self._decision(
                observation,
                RepairAction.REJECT,
                "repeated diagnostics without a materially changed candidate",
                diagnostics,
            )

        compiler = tuple(
            diagnostic
            for diagnostic in diagnostics
            if diagnostic.owner is RepairOwner.COMPILER
        )
        if compiler:
            if self._compiler_candidates >= self.budgets.compiler_candidates:
                return self._decision(
                    observation,
                    RepairAction.REJECT,
                    "compiler candidate budget exhausted",
                    compiler,
                )
            self._repair_signatures.add(signature)
            self._compiler_candidates += 1
            return self._decision(
                observation,
                RepairAction.RECOMPILE,
                "apply deterministic compiler strategies in one fresh candidate",
                compiler,
            )

        authoring = tuple(
            diagnostic
            for diagnostic in diagnostics
            if diagnostic.owner is RepairOwner.AUTHORING
        )
        if authoring:
            if observation.phase is RepairPhase.SCENARIOS:
                if self._scenario_patches >= self.budgets.scenario_patches:
                    return self._decision(
                        observation,
                        RepairAction.REJECT,
                        "scenario patch budget exhausted",
                        authoring,
                    )
                self._scenario_patches += 1
                action = RepairAction.PATCH_SCENARIOS
            elif observation.phase is RepairPhase.RUNTIME:
                if self._runtime_patches >= self.budgets.runtime_patches:
                    return self._decision(
                        observation,
                        RepairAction.REJECT,
                        "runtime patch budget exhausted",
                        authoring,
                    )
                self._runtime_patches += 1
                action = RepairAction.PATCH_ENVIRONMENT
            else:
                if self._environment_patches >= self.budgets.environment_patches:
                    return self._decision(
                        observation,
                        RepairAction.REJECT,
                        "environment patch budget exhausted",
                        authoring,
                    )
                self._environment_patches += 1
                action = RepairAction.PATCH_ENVIRONMENT
            self._repair_signatures.add(signature)
            return self._decision(
                observation,
                action,
                "request one constrained evidence-backed authoring patch",
                authoring,
            )

        return self._decision(
            observation,
            RepairAction.REJECT,
            "diagnostic set has no permitted repair policy",
            diagnostics,
        )


__all__ = [
    "CandidateObservation",
    "RepairAction",
    "RepairAttemptResult",
    "RepairBudgets",
    "RepairController",
    "RepairDecision",
    "RepairHistory",
    "RepairOutcome",
    "RepairPhase",
]
