"""Discrete-event operations simulation benchmark runner (``DiscreteEventOpsRunner``).

Supports **PortSim** (maritime berth planning) and **AirOps** (airline disruption
recovery) in-process via the pure-stdlib ``_sim/`` package.

Key invariants:
- X-8: NEVER imports ``ortools`` at serve time. Optimal/unavoidable reference
  objectives are computed offline and sealed as numbers in ``suite_files``.
- S-15: Exogenous disruptions are hidden structurally via ``known_portsim_task``
  / ``known_airops_task`` until their scheduled watch arrives.
- S-16 / INV-1: A failed watch/notice audit produces ``grading_status="ungraded"``
  and ``reward=None``, never ``0.0``.
- Uniform turn budget across tasks in an environment so turns-left never reveals
  how many bulletins remain.
- ``world_state`` carries ``export_schedule_state`` (``futureagi.schedule-state.v1``),
  the ``charge()`` charged/excused split, and the ``audit()`` result.
"""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_DISCRETE_EVENT_OPS,
    VERIFICATION_MODE_BUNDLED_SUITE,
    WORLD_RUNTIME_DISCRETE_EVENT_OPS,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from ..world_observation import WorldObservation
from ._sim import (
    AIROPS_MAX_TURNS,
    DEFAULT_GAP_K,
    HIDDEN_PLANNER_TOOLS,
    MESSAGE_TOOL,
    WATCH_BULLETIN_NOTE,
    AirOpsWorld,
    PortSimWorld,
    airops_reward,
    export_schedule_state,
    message_agent_tool_schema,
    score_for_rules,
    uniform_turn_budget,
    validate_reward_version,
    wind_manifest_metadata,
)

GRADER_KIND_SIM_SCHEDULE = "discrete_event_schedule_verifier"
SUPPORTED_SIM_BENCHMARKS: frozenset[str] = frozenset({"portsim", "airops"})
PASS_SCORE_THRESHOLD = 0.75

PORTSIM_PACK_FILENAME = "portsim_barcelona_packs.json"
AIROPS_PACK_FILENAME = "airops_day_pack.json"

_BUILTIN_PORTSIM_IDS: frozenset[str] = frozenset(
    {"portsim-standard-1", "portsim-closure-2", "portsim-kf"}
)
_BUILTIN_AIROPS_IDS: frozenset[str] = frozenset({"airops-recovery-1", "airops-kf"})

FORBIDDEN_AGENT_REFERENCE_KEYS: frozenset[str] = frozenset(
    {
        "reference",
        "optimal_cost",
        "optimal_objective",
        "naive_cost",
        "optimal_plan",
        "unavoidable_cost",
        "anchor_cost",
        "floor_cost",
        "lower_bound",
        "optimal_deps",
        "floor_deps",
        "proven_optimal",
        "solver_reference",
        "reference_status",
    }
)


def _normalize_ops_split(raw_split: str | None) -> tuple[str, str]:
    """Return ``(canonical_split, source_split)`` where eval/control map to ``test``."""
    src = str(raw_split or "test").strip().lower() or "test"
    if src in ("train", "rl"):
        return "train", src
    if src in ("validation", "val", "dev"):
        return "validation", src
    return "test", src


def _strip_forbidden_reference_fields(doc: dict[str, Any]) -> dict[str, Any]:
    for forbidden in FORBIDDEN_AGENT_REFERENCE_KEYS:
        doc.pop(forbidden, None)
    return doc


def portsim_pack_entry_to_task_pair(
    entry: Mapping[str, Any],
    *,
    reference: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert a minted PortSim Barcelona weekly pack entry into ``(world_init, verifier)``."""
    inner = entry.get("task") if isinstance(entry.get("task"), Mapping) else entry
    meta = entry.get("meta") if isinstance(entry.get("meta"), Mapping) else {}

    tid = str(entry.get("task_id") or inner.get("task_id") or "").strip()
    if not tid:
        raise BenchError("portsim pack entry missing non-empty task_id")

    canonical_split, source_split = _normalize_ops_split(
        str(entry.get("split") or inner.get("split") or "test")
    )
    rules = copy.deepcopy(dict(inner.get("rules") or {"reward": 3}))
    if "reward" not in rules:
        rules["reward"] = 3
    validate_reward_version(rules)

    first_section = int(inner.get("first_section", 1))
    last_section = int(inner.get("last_section", max(first_section, 2)))
    max_crane_cap = max(7, int(rules.get("crane_pool", 7)))

    if isinstance(inner.get("berths"), list) and inner["berths"]:
        berths = [copy.deepcopy(dict(b)) for b in inner["berths"]]
    else:
        berths = [
            {"id": f"S{sec}", "section": sec, "max_cranes": max_crane_cap}
            for sec in range(first_section, last_section + 1)
        ]

    if isinstance(inner.get("vessels"), list) and inner["vessels"]:
        vessels = [copy.deepcopy(dict(v)) for v in inner["vessels"]]
    else:
        vessels = []
        for s in inner.get("ships") or ():
            sd = dict(s)
            sid = sd.get("id", len(vessels))
            arr = int(sd.get("arrival", 0))
            handling = max(1, int(sd.get("handling", 4)))
            vessels.append(
                {
                    "id": f"S{sid}",
                    "ship_id": int(sid) if str(sid).isdigit() else len(vessels),
                    "name": str(sd.get("name") or f"ship-{sid}"),
                    "imo": str(sd.get("imo") or ""),
                    "eta": arr,
                    "scheduled_eta": arr,
                    "duration": handling,
                    "due": int(sd.get("due", arr + handling)),
                    "length_m": float(sd.get("length_m", 200.0)),
                    "sections": int(sd.get("sections", 1)),
                    "planned_hour": sd.get("planned_hour"),
                    "planned_section": sd.get("planned_section"),
                    "min_cranes": int(sd.get("min_cranes") or 1),
                    "max_cranes": int(sd.get("max_cranes") or 4),
                    "std_cranes": int(sd.get("std_cranes") or 1),
                    "workload": sd.get("workload"),
                    "weight": float(sd.get("weight", 1.0)),
                    "berth_deadline": sd.get("berth_deadline"),
                    "deadline_penalty": float(sd.get("deadline_penalty", 0.0)),
                }
            )

    if isinstance(inner.get("closed_blocks"), list):
        closed_blocks = [copy.deepcopy(dict(cb)) for cb in inner["closed_blocks"]]
    else:
        closed_blocks = []
        for b in inner.get("blocks") or ():
            bd = dict(b)
            b_first = int(bd.get("first", first_section))
            b_last = int(bd.get("last", b_first))
            for sec in range(b_first, b_last + 1):
                closed_blocks.append(
                    {
                        "berth_id": f"S{sec}",
                        "start": int(bd.get("start", 0)),
                        "end": int(bd.get("end", 0)),
                        "kind": str(bd.get("kind") or "closed"),
                        "label": str(bd.get("label") or ""),
                    }
                )

    horizon_end = int(
        inner.get(
            "horizon_end",
            max(168, max((int(v["eta"]) + int(v["duration"]) for v in vessels), default=168)),
        )
    )

    world_init: dict[str, Any] = {
        "task_id": tid,
        "split": canonical_split,
        "source_split": source_split,
        "sim_domain": "portsim",
        "quay": str(entry.get("quay") or inner.get("quay") or ""),
        "terminal": str(inner.get("terminal") or ""),
        "first_section": first_section,
        "last_section": last_section,
        "section_m": float(inner.get("section_m", 42.0)),
        "week": int(entry.get("week") or inner.get("week") or 0),
        "week_start_utc": str(inner.get("week_start_utc") or ""),
        "horizon_end": horizon_end,
        "bulletin_hours": int(inner.get("bulletin_hours", 6)),
        "rules": copy.deepcopy(rules),
        "berths": berths,
        "vessels": vessels,
        "events": copy.deepcopy(list(inner.get("events") or ())),
        "closed_blocks": closed_blocks,
    }
    _strip_forbidden_reference_fields(world_init)

    raw_ref: Mapping[str, Any] | None = (
        reference
        if isinstance(reference, Mapping)
        else (
            entry.get("reference")
            if isinstance(entry.get("reference"), Mapping)
            else (
                inner.get("reference")
                if isinstance(inner.get("reference"), Mapping)
                else None
            )
        )
    )
    opt_val = float(raw_ref["optimal_cost"]) if raw_ref and "optimal_cost" in raw_ref else 0.0
    naive_val = (
        float(raw_ref["naive_cost"])
        if raw_ref and "naive_cost" in raw_ref
        else opt_val + float(rules.get("gap_k", DEFAULT_GAP_K))
    )
    vf: dict[str, Any] = {
        "task_id": tid,
        "split": canonical_split,
        "source_split": source_split,
        "rules": copy.deepcopy(rules),
        "optimal_objective": opt_val,
        "optimal_cost": opt_val,
        "naive_cost": naive_val,
        "lower_bound": float(raw_ref["lower_bound"]) if raw_ref and "lower_bound" in raw_ref else opt_val,
        "unavoidable_cost": float(raw_ref.get("unavoidable_cost", 0.0)) if raw_ref else 0.0,
        "gap_k": float(rules.get("gap_k", DEFAULT_GAP_K)),
        "proven_optimal": bool(raw_ref.get("proven_optimal", False)) if raw_ref else bool(meta.get("proven_optimal", False)),
        "solver": str(raw_ref.get("solver") or meta.get("solver") or "") or None if (raw_ref or meta) else None,
        "solver_version": str(raw_ref.get("ortools_version") or meta.get("ortools_version") or "") or None if (raw_ref or meta) else None,
        "reference_status": (
            "proven_optimal"
            if raw_ref and raw_ref.get("proven_optimal")
            else ("gap_bounded" if raw_ref and "optimal_cost" in raw_ref else "unsolved_offline_fixture")
        ),
        "known_failure": False,
        "expected_verdict": "pass",
    }
    if raw_ref and raw_ref.get("optimal_plan") is not None:
        vf["optimal_plan"] = copy.deepcopy(raw_ref["optimal_plan"])
    if raw_ref:
        vf["reference"] = copy.deepcopy(dict(raw_ref))
    return world_init, vf


def airops_pack_entry_to_task_pair(
    entry: Mapping[str, Any],
    *,
    reference: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert an AirOps storm-day pack entry into ``(world_init, verifier)``."""
    inner = entry.get("task") if isinstance(entry.get("task"), Mapping) else entry
    tid = str(entry.get("task_id") or inner.get("task_id") or "").strip()
    if not tid:
        raise BenchError("airops pack entry missing non-empty task_id")

    canonical_split, source_split = _normalize_ops_split(
        str(entry.get("split") or inner.get("split") or "test")
    )
    world_init = copy.deepcopy(dict(inner))
    world_init["task_id"] = tid
    world_init["split"] = canonical_split
    world_init["source_split"] = source_split
    world_init["sim_domain"] = "airops"
    rules = copy.deepcopy(dict(world_init.get("rules") or {"reward": 3}))
    if "reward" not in rules:
        rules["reward"] = 3
    validate_reward_version(rules)
    world_init["rules"] = rules

    raw_ref: Mapping[str, Any] | None = (
        reference
        if isinstance(reference, Mapping)
        else (
            entry.get("reference")
            if isinstance(entry.get("reference"), Mapping)
            else (
                inner.get("reference")
                if isinstance(inner.get("reference"), Mapping)
                else None
            )
        )
    )
    _strip_forbidden_reference_fields(world_init)

    vf: dict[str, Any] = {
        "task_id": tid,
        "split": canonical_split,
        "source_split": source_split,
        "rules": copy.deepcopy(rules),
        "gap_k": float(rules.get("gap_k", DEFAULT_GAP_K)),
        "unavoidable_cost": 0.0,
        "known_failure": False,
        "expected_verdict": "pass",
    }
    if raw_ref and "anchor_cost" in raw_ref:
        anchor_val = float(raw_ref["anchor_cost"])
        floor_val = float(raw_ref.get("floor_cost", anchor_val))
        vf.update(
            {
                "anchor_cost": anchor_val,
                "floor_cost": floor_val,
                "optimal_objective": anchor_val,
                "optimal_cost": anchor_val,
                "lower_bound": float(raw_ref.get("lower_bound", floor_val)),
                "proven_optimal": bool(raw_ref.get("proven_optimal", False)),
                "solver": str(raw_ref.get("solver") or "highs-mip"),
                "solver_version": str(raw_ref.get("highspy_version") or "unknown"),
                "reference_status": (
                    "proven_optimal" if raw_ref.get("proven_optimal") else "gap_bounded"
                ),
                "reference": copy.deepcopy(dict(raw_ref)),
            }
        )
        if raw_ref.get("optimal_deps") is not None:
            vf["optimal_deps"] = copy.deepcopy(raw_ref["optimal_deps"])
        if raw_ref.get("floor_deps") is not None:
            vf["floor_deps"] = copy.deepcopy(raw_ref["floor_deps"])
    else:
        vf.update(
            {
                "optimal_objective": float(raw_ref.get("optimal_cost", 0.0)) if raw_ref else 0.0,
                "naive_cost": float(raw_ref.get("naive_cost", 523.0)) if raw_ref else 523.0,
                "proven_optimal": False,
                "solver": None,
                "solver_version": None,
                "reference_status": "unsolved_offline_fixture",
            }
        )
    return world_init, vf


def load_discrete_event_pack_tasks(
    pack_path: str | Path,
) -> tuple[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Load PortSim or AirOps tasks from ``portsim_barcelona_packs.json`` or ``airops_day_pack.json``."""
    p = Path(pack_path)
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping) or not isinstance(doc.get("tasks"), list):
        raise BenchError(f"invalid discrete-event pack JSON: {p}")
    pack_name = str(doc.get("pack") or p.name).lower()
    is_airops = "airops" in pack_name or p.name == AIROPS_PACK_FILENAME
    sim_domain = "airops" if is_airops else "portsim"
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for item in doc["tasks"]:
        if not isinstance(item, Mapping):
            continue
        if is_airops:
            pairs.append(airops_pack_entry_to_task_pair(item))
        else:
            pairs.append(portsim_pack_entry_to_task_pair(item))
    if not pairs:
        raise BenchError(f"discrete-event pack {p} yielded zero valid tasks")
    return sim_domain, pairs


def _bundled_portsim_tasks() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    t1 = {
        "task_id": "portsim-standard-1",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 36,
        "bulletin_hours": 6,
        "rules": {"reward": 3, "variant": "standard"},
        "berths": [
            {"id": "B1", "max_cranes": 2},
            {"id": "B2", "max_cranes": 2},
        ],
        "vessels": [
            {"id": "V1", "eta": 0, "scheduled_eta": 0, "duration": 6, "min_cranes": 1, "weight": 1.0},
            {
                "id": "V2",
                "eta": 18,
                "scheduled_eta": 6,
                "late_event_id": "ev-late-v2",
                "duration": 6,
                "min_cranes": 1,
                "weight": 2.0,
            },
        ],
        "events": [
            {
                "event_id": "ev-late-v2",
                "kind": "late",
                "event_hour": 18,
                "lead": 12,
                "speaker": "port_control",
                "text": "Vessel V2 delayed; new ETA is hour 18.",
            }
        ],
        "closed_blocks": [],
    }
    vf1 = {
        "task_id": "portsim-standard-1",
        "rules": {"reward": 3, "variant": "standard"},
        "optimal_objective": 0.0,
        "naive_cost": 120.0,
        "unavoidable_cost": 0.0,
        "gap_k": DEFAULT_GAP_K,
        "known_failure": False,
        "expected_verdict": "pass",
    }

    t2 = {
        "task_id": "portsim-closure-2",
        "split": "test",
        "sim_domain": "portsim",
        "horizon_end": 36,
        "bulletin_hours": 6,
        "rules": {"reward": 3, "variant": "standard"},
        "berths": [
            {"id": "B1", "max_cranes": 2},
            {"id": "B2", "max_cranes": 2},
        ],
        "vessels": [
            {"id": "V1", "eta": 0, "scheduled_eta": 0, "duration": 6, "min_cranes": 1, "weight": 1.0},
            {"id": "V2", "eta": 12, "scheduled_eta": 12, "duration": 6, "min_cranes": 1, "weight": 1.0},
        ],
        "events": [
            {
                "event_id": "ev-closure-b1",
                "kind": "closure",
                "event_hour": 24,
                "lead": 18,
                "speaker": "harbor_master",
                "text": "Berth B1 closed from hour 12 to 24.",
            }
        ],
        "closed_blocks": [
            {"berth_id": "B1", "start": 12, "end": 24, "event_id": "ev-closure-b1"}
        ],
    }
    vf2 = {
        "task_id": "portsim-closure-2",
        "rules": {"reward": 3, "variant": "standard"},
        "optimal_objective": 0.0,
        "naive_cost": 150.0,
        "unavoidable_cost": 0.0,
        "gap_k": DEFAULT_GAP_K,
        "known_failure": False,
        "expected_verdict": "pass",
    }

    t3 = copy.deepcopy(t1)
    t3["task_id"] = "portsim-kf"
    vf3 = copy.deepcopy(vf1)
    vf3["task_id"] = "portsim-kf"
    vf3["known_failure"] = True
    vf3["expected_verdict"] = "fail"
    return [(t1, vf1), (t2, vf2), (t3, vf3)]


def _bundled_airops_tasks() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    t1 = {
        "task_id": "airops-recovery-1",
        "split": "test",
        "sim_domain": "airops",
        "horizon_end": 240,
        "rules": {"reward": 3},
        "aircraft": [{"id": "N101"}, {"id": "N102"}],
        "flights": [
            {
                "id": "F1",
                "tail_id": "N101",
                "scheduled_dep_min": 60,
                "earliest_dep_min": 60,
                "duration_min": 60,
                "passengers": 120,
                "delay_cost_per_min": 2.0,
            },
            {
                "id": "F2",
                "tail_id": "N101",
                "scheduled_dep_min": 180,
                "earliest_dep_min": 180,
                "duration_min": 60,
                "passengers": 100,
                "delay_cost_per_min": 2.0,
            },
        ],
        "events": [
            {
                "event_id": "ev-outage-n101",
                "kind": "aircraft_outage",
                "event_hour": 180,
                "lead": 120,
                "speaker": "ops_center",
                "text": "Aircraft N101 unavailable from minute 150 to 240.",
            }
        ],
        "outages": [
            {"tail_id": "N101", "start": 150, "end": 240, "event_id": "ev-outage-n101"}
        ],
    }
    vf1 = {
        "task_id": "airops-recovery-1",
        "rules": {"reward": 3},
        "optimal_objective": 0.0,
        "naive_cost": 523.0,
        "unavoidable_cost": 0.0,
        "gap_k": DEFAULT_GAP_K,
        "known_failure": False,
        "expected_verdict": "pass",
    }

    t2 = copy.deepcopy(t1)
    t2["task_id"] = "airops-kf"
    vf2 = copy.deepcopy(vf1)
    vf2["task_id"] = "airops-kf"
    vf2["known_failure"] = True
    vf2["expected_verdict"] = "fail"
    return [(t1, vf1), (t2, vf2)]


def _sim_tools_schema(
    sim_domain: str,
    *,
    line_agents: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "get_state",
                "description": "Inspect the current agent-visible schedule, known events, and clock.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "advance",
                "description": "Advance the discrete-event watch clock and receive any newly announced bulletins.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]
    if sim_domain == "airops":
        tools.extend(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "reassign_flight",
                        "description": "Assign a flight to an aircraft tail and departure minute.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "flight_id": {"type": "string"},
                                "tail_id": {"type": "string"},
                                "dep_min": {"type": "integer"},
                            },
                            "required": ["flight_id", "tail_id", "dep_min"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "cancel_flight",
                        "description": "Cancel a flight (incurs cancellation penalty K_CANCEL).",
                        "parameters": {
                            "type": "object",
                            "properties": {"flight_id": {"type": "string"}},
                            "required": ["flight_id"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "ferry_aircraft",
                        "description": "Schedule a positioning ferry leg for an aircraft.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "tail_id": {"type": "string"},
                                "from_airport": {"type": "string"},
                                "to_airport": {"type": "string"},
                                "dep_min": {"type": "integer"},
                                "duration_min": {"type": "integer"},
                            },
                            "required": ["tail_id", "from_airport", "to_airport", "dep_min"],
                        },
                    },
                },
            ]
        )
    else:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "assign_berth",
                    "description": "Assign a vessel to a berth at a start hour with crane allocation.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vessel_id": {"type": "string"},
                            "berth_id": {"type": "string"},
                            "start_hour": {"type": "integer"},
                            "cranes": {"type": "integer"},
                        },
                        "required": ["vessel_id", "berth_id", "start_hour"],
                    },
                },
            }
        )
        if line_agents:
            tools.append(message_agent_tool_schema(line_agents))
    tools.append(
        {
            "type": "function",
            "function": {
                "name": "finalize_schedule",
                "description": "Lock the final schedule and conclude the simulation episode.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )
    return tools


class DiscreteEventOpsEpisode:
    """Stateful single-task discrete-event operations episode."""

    def __init__(self, runner: DiscreteEventOpsRunner, task: BenchmarkTaskSpec) -> None:
        self._runner = runner
        self.task = task
        self._closed = False
        self._reset_payload = runner._reset_for_episode(task.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self._runner.list_tools(self.task)

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        return self._runner._call_tool_step(name, arguments or {})

    def grade(self) -> dict[str, Any]:
        return self._runner.grade_trial(
            self._runner.finalize(), task_id=self.task.task_id
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._runner._release_episode()


class DiscreteEventOpsRunner:
    """PortSim & AirOps discrete-event simulation runner implementing ``BenchmarkRunnerProtocol``."""

    runner_kind: str = RUNNER_KIND_DISCRETE_EVENT_OPS
    world_runtime: str = WORLD_RUNTIME_DISCRETE_EVENT_OPS

    def __init__(
        self,
        benchmark_id: str = "portsim",
        *,
        sim_domain: str | None = None,
        upstream_revision: str = "bundled-v1",
        max_turns: int | None = None,
        _tasks: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "bundled_reference_suite",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        self.benchmark_id = str(benchmark_id)
        resolved_sim = (
            sim_domain.strip().lower()
            if isinstance(sim_domain, str) and sim_domain.strip()
            else ("airops" if "air" in self.benchmark_id.lower() else "portsim")
        )
        if resolved_sim not in SUPPORTED_SIM_BENCHMARKS:
            raise BenchError(
                f"unsupported sim_domain {resolved_sim!r}; expected one of {sorted(SUPPORTED_SIM_BENCHMARKS)}"
            )
        self._sim_domain = resolved_sim
        self.domain = resolved_sim
        self.grader_kind = GRADER_KIND_SIM_SCHEDULE
        self.upstream_revision = str(upstream_revision)
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self._temp_dir = _temp_dir

        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}

        if _agent_tasks is not None:
            for k, v in _agent_tasks.items():
                self._agent_tasks[str(k)] = _strip_forbidden_reference_fields(copy.deepcopy(dict(v)))
            for k, v in (_world_inits or {}).items():
                if isinstance(v, Mapping):
                    self._world_inits[str(k)] = _strip_forbidden_reference_fields(copy.deepcopy(dict(v)))
            for k, v in (_verifier_tasks or {}).items():
                self._verifier_tasks[str(k)] = copy.deepcopy(dict(v))
        else:
            raw_pairs = (
                list(_tasks)
                if _tasks is not None
                else (
                    _bundled_airops_tasks()
                    if self._sim_domain == "airops"
                    else _bundled_portsim_tasks()
                )
            )
            for raw_task, raw_vf in raw_pairs:
                t_dict = copy.deepcopy(dict(raw_task))
                vf_dict = copy.deepcopy(dict(raw_vf))
                validate_reward_version(t_dict.get("rules"))
                validate_reward_version(vf_dict.get("rules"))
                tid = str(t_dict["task_id"])
                canonical_split, source_split = _normalize_ops_split(
                    str(t_dict.get("split") or "test")
                )
                if "source_split" in t_dict and str(t_dict.get("source_split") or "").strip():
                    source_split = str(t_dict["source_split"]).strip().lower()
                # Strip any reference/optimum fields from world_init!
                _strip_forbidden_reference_fields(t_dict)
                prompt = (
                    f"You are operating the {self._sim_domain} discrete-event scheduler for task {tid}.\n"
                    f"{WATCH_BULLETIN_NOTE}\n"
                    "Use get_state to inspect known jobs and resources, schedule them, advance through "
                    "watches to handle exogenous disruptions, and call finalize_schedule when complete."
                )
                self._agent_tasks[tid] = {
                    "task_id": tid,
                    "benchmark_id": self.benchmark_id,
                    "split": canonical_split,
                    "domain": self.domain,
                    "prompt": prompt,
                    "rules": copy.deepcopy(dict(t_dict.get("rules") or {"reward": 3})),
                    "metadata": {
                        "sim_domain": self._sim_domain,
                        "source_split": source_split,
                    },
                }
                self._world_inits[tid] = t_dict
                self._verifier_tasks[tid] = vf_dict

        # Compute uniform turn budget across all tasks in this env
        first_rules = (
            next(iter(self._agent_tasks.values())).get("rules")
            if self._agent_tasks
            else {"reward": 3}
        )
        default_turns = (
            AIROPS_MAX_TURNS
            if self._sim_domain == "airops"
            else uniform_turn_budget(first_rules)
        )
        self._max_turns = int(max_turns) if max_turns is not None else default_turns

        self.source_digest = self._compute_digest()
        self.fixture_digest = self.source_digest

        self._episode_active = False
        self._current_task_id: str | None = None
        self._world: PortSimWorld | AirOpsWorld | None = None
        self._turns_used = 0
        self._terminated = False

    def _compute_digest(self) -> str:
        raw = json.dumps(
            {
                "benchmark_id": self.benchmark_id,
                "sim_domain": self._sim_domain,
                "tasks": sorted(self._agent_tasks.keys()),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    @property
    def current_world(self) -> PortSimWorld | AirOpsWorld | None:
        return self._world

    def list_splits(self) -> list[str]:
        splits = sorted({str(t.get("split") or "test") for t in self._agent_tasks.values()})
        return splits or ["test"]

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def _line_agents_for_task(self, task_id: str | None = None) -> list[str]:
        if self._sim_domain != "portsim":
            return []
        if isinstance(self._world, PortSimWorld) and self._world.has_lines:
            if task_id is None or task_id == self._current_task_id:
                return self._world.line_firms()
        tid = task_id or self._current_task_id
        if tid is not None and tid in self._world_inits:
            rules = self._world_inits[tid].get("rules") or {}
            lines_cfg = rules.get("lines")
            if isinstance(lines_cfg, Mapping):
                firms = lines_cfg.get("firms") or {}
                if isinstance(firms, Mapping) and firms:
                    return sorted(str(k) for k in firms)
        if tid is None:
            # Check if any task in this runner has lines firms configured
            firms_union: set[str] = set()
            for init_doc in self._world_inits.values():
                lines_cfg = (init_doc.get("rules") or {}).get("lines")
                if isinstance(lines_cfg, Mapping) and isinstance(lines_cfg.get("firms"), Mapping):
                    firms_union.update(str(k) for k in lines_cfg["firms"])
            if firms_union:
                return sorted(firms_union)
        return []

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        tid = task.task_id if task is not None else None
        return _sim_tools_schema(self._sim_domain, line_agents=self._line_agents_for_task(tid))

    def _task_spec_for_id(self, task_id: str) -> BenchmarkTaskSpec:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        payload = self._agent_tasks[task_id]
        vf = self._verifier_tasks.get(task_id) or {}
        return BenchmarkTaskSpec(
            task_id=task_id,
            benchmark_id=self.benchmark_id,
            split=str(payload.get("split") or "test"),
            prompt=str(payload.get("prompt") or ""),
            domain=self.domain,
            tools=tuple(self.list_tools(None) if task_id not in self._world_inits else _sim_tools_schema(self._sim_domain, line_agents=self._line_agents_for_task(task_id))),
            metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            known_failure=bool(vf.get("known_failure", False)),
        )

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        target = split.strip().lower() if isinstance(split, str) else None
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test").strip().lower()
            src_split = str((payload.get("metadata") or {}).get("source_split") or t_split).strip().lower()
            if target is not None and target not in (t_split, src_split):
                continue
            out.append(self._task_spec_for_id(tid))
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> DiscreteEventOpsEpisode:
        if self._episode_active:
            raise BenchError("an episode is already active; close it before opening another")
        spec = task if isinstance(task, BenchmarkTaskSpec) else self._task_spec_for_id(str(task))
        self._episode_active = True
        try:
            return DiscreteEventOpsEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def reset(self, task_id: str) -> dict[str, Any]:
        if self._episode_active:
            raise BenchError("cannot reset runner while an episode is active")
        return self._reset_for_episode(task_id)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        init_task = self._world_inits.get(task_id) or {}
        if self._sim_domain == "airops":
            self._world = AirOpsWorld(init_task)
        else:
            self._world = PortSimWorld(init_task)
        self._current_task_id = task_id
        self._turns_used = 0
        self._terminated = False
        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "tools": self.list_tools(),
            "max_turns": self._max_turns,
            "known_task": self._world.known_task(),
        }

    def _release_episode(self) -> None:
        self._episode_active = False

    def _call_tool_step(
        self, name: str, arguments: Mapping[str, Any]
    ) -> EpisodeStepResult:
        if self._world is None or self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before calling tools")
        if self._terminated:
            return EpisodeStepResult(
                output="Error: episode already terminated", finished=True, error=True
            )
        if self._turns_used >= self._max_turns and name != "finalize_schedule":
            return EpisodeStepResult(
                output="Error: turn budget exhausted; call finalize_schedule", error=True
            )

        if name in HIDDEN_PLANNER_TOOLS:
            return EpisodeStepResult(
                output=f"Error: role_isolated: tool {name!r} is not available to the planner",
                error=True,
            )

        self._turns_used += 1
        try:
            if isinstance(self._world, PortSimWorld) and name != MESSAGE_TOOL:
                self._world.planner_calls += 1
            if name == "get_state":
                payload: dict[str, Any] = {
                    "known_task": self._world.known_task(),
                    "schedule_state": export_schedule_state(self._world),
                    "done_watches": self._world.done_watches,
                    "turns_remaining": max(0, self._max_turns - self._turns_used),
                }
                if isinstance(self._world, PortSimWorld):
                    if self._world.has_marine:
                        payload["marine"] = self._world.marine_snapshot()
                    if self._world.has_wind:
                        payload["wind"] = self._world.wind_snapshot()
                    if self._world.has_lines:
                        payload["lines"] = self._world.lines_snapshot()
                return EpisodeStepResult(output=json.dumps(payload), error=False)
            if name == "advance":
                res = self._world.advance()
                return EpisodeStepResult(output=json.dumps(res), error=False)
            if name == "finalize_schedule":
                # Advance any remaining watches so all scheduled notices are delivered cleanly
                while not self._world.done_watches:
                    self._world.advance()
                self._terminated = True
                return EpisodeStepResult(
                    output=json.dumps(
                        {"finalized": True, "schedule_state": export_schedule_state(self._world)}
                    ),
                    finished=True,
                    error=False,
                )
            if isinstance(self._world, PortSimWorld) and name == "assign_berth":
                entry = self._world.assign_berth(
                    vessel_id=str(arguments.get("vessel_id") or ""),
                    berth_id=str(arguments.get("berth_id") or ""),
                    start_hour=int(arguments["start_hour"]),
                    cranes=int(arguments.get("cranes", 1)),
                )
                return EpisodeStepResult(output=json.dumps(entry), error=False)
            if isinstance(self._world, PortSimWorld) and name == MESSAGE_TOOL:
                reply = self._world.message_agent(
                    str(arguments.get("agent") or ""),
                    arguments.get("requests"),
                )
                return EpisodeStepResult(
                    output=json.dumps(reply),
                    error=bool("error" in reply and not reply.get("replies")),
                )
            if isinstance(self._world, AirOpsWorld):
                if name == "reassign_flight":
                    entry = self._world.reassign_flight(
                        flight_id=str(arguments.get("flight_id") or ""),
                        tail_id=str(arguments.get("tail_id") or ""),
                        dep_min=int(arguments["dep_min"]),
                    )
                    return EpisodeStepResult(output=json.dumps(entry), error=False)
                if name == "cancel_flight":
                    entry = self._world.cancel_flight(
                        flight_id=str(arguments.get("flight_id") or "")
                    )
                    return EpisodeStepResult(output=json.dumps(entry), error=False)
                if name == "ferry_aircraft":
                    entry = self._world.ferry_aircraft(
                        tail_id=str(arguments.get("tail_id") or ""),
                        from_airport=str(arguments.get("from_airport") or ""),
                        to_airport=str(arguments.get("to_airport") or ""),
                        dep_min=int(arguments["dep_min"]),
                        duration_min=int(arguments.get("duration_min", 30)),
                    )
                    return EpisodeStepResult(output=json.dumps(entry), error=False)
        except (BenchError, KeyError, TypeError, ValueError) as exc:
            return EpisodeStepResult(output=f"Error: {exc}", error=True)

        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step = self._call_tool_step(tool_name, arguments or {})
        return {
            "tool_name": tool_name,
            "result": step.output,
            "error": step.error,
            "done": step.finished,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def finalize(self) -> dict[str, Any]:
        if self._world is None:
            return {"task_id": self._current_task_id, "turns_used": self._turns_used}
        return {
            "task_id": self._current_task_id,
            "schedule_state": export_schedule_state(self._world),
            "charge": self._world.charge(),
            "audit": self._world.audit(),
            "turns_used": self._turns_used,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        self._terminated = True
        if isinstance(raw_artifacts, str) and task_id is None:
            resolved_tid = raw_artifacts
        else:
            resolved_tid = task_id or self._current_task_id
            if not resolved_tid and isinstance(raw_artifacts, Mapping):
                resolved_tid = str(raw_artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        artifacts = (
            dict(raw_artifacts)
            if isinstance(raw_artifacts, Mapping)
            else self.finalize()
        )
        audit = artifacts.get("audit")
        if not isinstance(audit, Mapping):
            audit = self._world.audit() if self._world is not None else {"ok": False, "problems": ["no_world"]}
        charge_split = artifacts.get("charge")
        if not isinstance(charge_split, Mapping):
            charge_split = self._world.charge() if self._world is not None else {"feasible": False, "charged_cost": 0.0, "clean_fraction": 0.0}
        schedule_state = artifacts.get("schedule_state")
        if not isinstance(schedule_state, Mapping):
            schedule_state = export_schedule_state(self._world) if self._world is not None else {}

        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={"audit": dict(audit), "feasible": bool(charge_split.get("feasible"))},
            episode={
                "schedule_state": dict(schedule_state),
                "charge": dict(charge_split),
                "audit": dict(audit),
            },
        )

        # S-16 / INV-1: Failed watch/notice audit is UNGRADED (reward=None), NEVER 0.0!
        if not audit.get("ok"):
            verdict = build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                grading_status="ungraded",
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=f"simulation watch audit failed: {', '.join(audit.get('problems') or ())}",
                turns_used=self._turns_used,
                max_turns=self._max_turns,
                details={"audit_ok": False, "audit_problems": list(audit.get("problems") or ())},
                world_state=obs.to_dict(),
            )
            verdict["reward"] = None
            return verdict

        rules = vf.get("rules") or (
            self._world.rules if self._world is not None else {"reward": 3}
        )
        optimum = float(vf.get("optimal_objective", vf.get("optimal_cost", 0.0)))
        naive = float(vf.get("naive_cost", optimum + DEFAULT_GAP_K))
        gap_k = float(vf.get("gap_k", DEFAULT_GAP_K))
        unavoidable = float(vf.get("unavoidable_cost", 0.0))

        if self._sim_domain == "airops" and "anchor_cost" in vf and "floor_cost" in vf:
            score = airops_reward(
                cost=float(charge_split.get("charged_cost", 0.0)),
                anchor=float(vf["anchor_cost"]),
                floor=float(vf["floor_cost"]),
                feasible=bool(charge_split.get("feasible", False)),
                clean_fraction=float(charge_split.get("clean_fraction", 0.0)),
            )
        else:
            score = score_for_rules(
                rules,
                cost=float(charge_split.get("charged_cost", 0.0)),
                feasible=bool(charge_split.get("feasible", False)),
                clean_fraction=float(charge_split.get("clean_fraction", 0.0)),
                optimum=optimum,
                naive=naive,
                gap_k=gap_k,
                unavoidable=unavoidable,
            )
        passed = bool(charge_split.get("feasible") and score >= PASS_SCORE_THRESHOLD)
        episode_payload: dict[str, Any] = {
            "schedule_state": dict(schedule_state),
            "charge": dict(charge_split),
            "audit": dict(audit),
        }
        if isinstance(self._world, PortSimWorld):
            if self._world.has_wind:
                episode_payload["wind_metadata"] = wind_manifest_metadata()
            if self._world.has_lines:
                episode_payload["lines"] = self._world.lines_snapshot()
                episode_payload["line_agent_calls"] = self._world.line_agent_calls
                episode_payload["planner_calls"] = self._world.planner_calls

        obs_scored = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier={"audit": dict(audit), "score": score, "feasible": bool(charge_split.get("feasible"))},
            episode=episode_payload,
            components={"schedule_score": score},
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=score,
            grading_status="graded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=(
                f"feasible schedule scored {score:.4f}"
                if passed
                else f"schedule scored {score:.4f} (feasible={bool(charge_split.get('feasible'))})"
            ),
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details={
                "score": score,
                "feasible": bool(charge_split.get("feasible")),
                "charged_cost": float(charge_split.get("charged_cost", 0.0)),
                "excused_cost": float(charge_split.get("excused_cost", 0.0)),
            },
            world_state=obs_scored.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal discrete-event ops bundle with zero tasks")
        for tid in task_ids:
            if tid not in self._agent_tasks:
                raise BenchError(f"selected task_id {tid!r} not found in {self.benchmark_id!r}")
            validate_reward_version(self._agent_tasks[tid].get("rules"))
            if tid in self._verifier_tasks:
                validate_reward_version(self._verifier_tasks[tid].get("rules"))

        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "sim_domain": self._sim_domain,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v for k, v in self._agent_tasks[tid].items() if k != "known_failure"
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": self._world_inits.get(tid) or {},
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(self._verifier_tasks[tid], indent=2, sort_keys=True)
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids, upstream_revision=upstream_revision
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
        }
        rel_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(env_tar, {"release.json": rel_bytes, **env_files})
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "environment_release_digest": env_digest,
                    "parity_proof": dict(parity_proof) if parity_proof is not None else None,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

    @classmethod
    def _find_sealed_pack_json(cls, target: Path) -> Path | None:
        if target.is_file() and target.name in (PORTSIM_PACK_FILENAME, AIROPS_PACK_FILENAME):
            return target
        candidates: list[Path] = []
        if target.is_dir():
            candidates.extend(
                [
                    target / PORTSIM_PACK_FILENAME,
                    target / AIROPS_PACK_FILENAME,
                    target / "shards" / PORTSIM_PACK_FILENAME,
                    target / "shards" / AIROPS_PACK_FILENAME,
                ]
            )
        elif target.is_file():
            parent = target.parent
            candidates.extend(
                [
                    parent / PORTSIM_PACK_FILENAME,
                    parent / AIROPS_PACK_FILENAME,
                ]
            )
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> DiscreteEventOpsRunner:
        raw_path = Path(env_archive).expanduser().resolve()

        # Case 1: direct pack JSON or directory containing only pack JSON (no release tarball)
        if raw_path.is_file() and raw_path.name in (PORTSIM_PACK_FILENAME, AIROPS_PACK_FILENAME):
            sim_domain, pairs = load_discrete_event_pack_tasks(raw_path)
            runner = cls(
                benchmark_id=sim_domain,
                sim_domain=sim_domain,
                upstream_revision="sealed-pack",
                max_turns=max_turns,
                _tasks=pairs,
                _source_mode="sealed_pack_json",
                _verification_mode=VERIFICATION_MODE_BUNDLED_SUITE,
            )
            if not load_verifier:
                runner._verifier_tasks.clear()
            return runner

        effective_env_archive: str | Path = env_archive
        effective_suite_archive: str | Path | None = suite_archive
        if raw_path.is_dir():
            shards_env_tar = raw_path / "shards" / "environment_release.tar.gz"
            shards_suite_tar = raw_path / "shards" / "suite_release.tar.gz"
            direct_env_tar = raw_path / "environment_release.tar.gz"
            direct_suite_tar = raw_path / "suite_release.tar.gz"
            if shards_env_tar.is_file():
                effective_env_archive = shards_env_tar
                if effective_suite_archive is None and suite_path is None and load_verifier and shards_suite_tar.is_file():
                    effective_suite_archive = shards_suite_tar
            elif direct_env_tar.is_file():
                effective_env_archive = direct_env_tar
                if effective_suite_archive is None and suite_path is None and load_verifier and direct_suite_tar.is_file():
                    effective_suite_archive = direct_suite_tar
            elif not (raw_path / "world" / "world_config.json").is_file():
                pack_json = cls._find_sealed_pack_json(raw_path)
                if pack_json is not None:
                    sim_domain, pairs = load_discrete_event_pack_tasks(pack_json)
                    runner = cls(
                        benchmark_id=sim_domain,
                        sim_domain=sim_domain,
                        upstream_revision="sealed-pack",
                        max_turns=max_turns,
                        _tasks=pairs,
                        _source_mode="sealed_pack_json",
                        _verification_mode=VERIFICATION_MODE_BUNDLED_SUITE,
                    )
                    if not load_verifier:
                        runner._verifier_tasks.clear()
                    return runner

        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            effective_env_archive,
            suite_archive=effective_suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_DISCRETE_EVENT_OPS:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_DISCRETE_EVENT_OPS!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            sim_domain = str(cfg.get("sim_domain") or "portsim")
            loaded_ids = set(agent_tasks.keys())
            builtin_ids = _BUILTIN_AIROPS_IDS if sim_domain == "airops" else _BUILTIN_PORTSIM_IDS
            # Backward-compatible upgrade for any sealed release dir whose tarball only
            # carried the 2-3 built-ins while sitting alongside a sealed pack JSON file.
            pack_json = cls._find_sealed_pack_json(Path(effective_env_archive).expanduser().resolve())
            if pack_json is None:
                pack_json = cls._find_sealed_pack_json(env_root)
            if pack_json is not None and loaded_ids <= builtin_ids:
                pack_domain, pairs = load_discrete_event_pack_tasks(pack_json)
                if temp_dir is not None:
                    temp_dir.cleanup()
                    temp_dir = None
                runner = cls(
                    benchmark_id=str(cfg["benchmark_id"]),
                    sim_domain=pack_domain,
                    upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                    max_turns=max_turns if max_turns is not None else cfg.get("default_max_turns"),
                    _tasks=pairs,
                    _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                    _verification_mode=str(
                        cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                    ),
                )
                if not load_verifier:
                    runner._verifier_tasks.clear()
                return runner

            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                sim_domain=sim_domain,
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=max_turns if max_turns is not None else cfg.get("default_max_turns"),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        _ = runtime_config, upstream_runtime_config
        tids = list(self._agent_tasks.keys())
        if sample_size is not None:
            tids = tids[: max(1, int(sample_size))]
        rows: list[dict[str, Any]] = []
        matched = 0
        kf_matched = False
        for tid in tids:
            vf = self._verifier_tasks.get(tid) or {}
            expected = str(vf.get("expected_verdict") or "pass")
            is_kf = bool(vf.get("known_failure"))
            self.reset(tid)
            if not is_kf and isinstance(self._world, PortSimWorld):
                while not self._world.done_watches:
                    self.call_tool("advance", {})
                kt = self._world.known_task()
                berths = [str(b["id"]) for b in kt.get("berths") or ()]
                for idx, v in enumerate(kt.get("vessels") or ()):
                    self.call_tool(
                        "assign_berth",
                        {
                            "vessel_id": str(v["id"]),
                            "berth_id": berths[idx % len(berths)],
                            "start_hour": int(v["eta"]),
                            "cranes": 1,
                        },
                    )
            elif not is_kf and isinstance(self._world, AirOpsWorld):
                reassigned = False
                while not self._world.done_watches:
                    adv = json.loads(self.call_tool("advance", {})["result"])
                    if not reassigned and adv.get("notices"):
                        self.call_tool(
                            "reassign_flight",
                            {"flight_id": "F2", "tail_id": "N102", "dep_min": 180},
                        )
                        reassigned = True
            self.call_tool("finalize_schedule", {})
            verdict = self.grade_trial(self.finalize(), vf, task_id=tid)
            actual = "pass" if verdict["passed"] else "fail"
            ok = actual == expected
            if ok:
                matched += 1
                if is_kf:
                    kf_matched = True
            rows.append({"task": tid, "upstream": expected, "hosted": actual, "match": ok, "known_failure": is_kf})
        return {
            "benchmark_id": self.benchmark_id,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "matched": matched,
            "total": len(rows),
            "is_matched": bool(rows) and matched == len(rows),
            "passed": bool(rows) and matched == len(rows),
            "known_failure_matched": kf_matched,
        }

    def close(self) -> None:
        self._episode_active = False
        self._world = None
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


register_benchmark_runner(
    RUNNER_KIND_DISCRETE_EVENT_OPS,
    world_runtime=WORLD_RUNTIME_DISCRETE_EVENT_OPS,
    runner_cls=DiscreteEventOpsRunner,
)

__all__ = [
    "AIROPS_PACK_FILENAME",
    "FORBIDDEN_AGENT_REFERENCE_KEYS",
    "GRADER_KIND_SIM_SCHEDULE",
    "PASS_SCORE_THRESHOLD",
    "PORTSIM_PACK_FILENAME",
    "SUPPORTED_SIM_BENCHMARKS",
    "DiscreteEventOpsEpisode",
    "DiscreteEventOpsRunner",
    "airops_pack_entry_to_task_pair",
    "load_discrete_event_pack_tasks",
    "portsim_pack_entry_to_task_pair",
]
