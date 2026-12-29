"""The design's own tools: the proposal the person approves, the environment's tools and rules,
and the gates that seal it.

Each tool changes the design view and checks the change before it answers. Nothing is built
before the person approves the proposal: until then the build tools refuse. The world they
change is the session's own in-memory world (the world server's while the world is being built,
a restored copy once the scenarios are), and every change is written straight back to the
workspace, so a checkpoint holds the schema, the rows and the handlers.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import CancelledError
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

if TYPE_CHECKING:
    from ..container_image.models import ContainerImageInspection

from pydantic import ValidationError

from ..backends import ToolServer, tool, tool_server
from ..catalogue import load_catalogue
from ..contract import SYNTHETIC_MODALITIES, AgentContract
from ..folder import read_all
from ..releases import (
    ATTACHED,
    POLICY,
    POLICY_TABLE,
    SERVERS,
    TOOLS,
    WORLD_IMPLEMENTATION,
    AttachedServer,
    Policy,
    PolicyRule,
    ReleaseError,
    RuleClass,
    ToolDefinition,
    attached_tool_names,
    load_policy,
    load_servers,
    load_tools,
    server_problems,
    world_tool_specs,
)
from ..tools import schema
from ..world.runtime import GeneratedWorld
from ..world.snapshot import DATABASE, HANDLERS, WORLD_MODULE, read_manifest, save, saved
from ..world.tools import DRAFT
from .contract import write_contract
from .documents import _CHILD_ENV, _limits, parsed_root
from .edits import Answer, DesignEditError, apply_edits, describe_changes
from .handlers import ALLOWED_IMPORTS, behaviour_problems, source_problems
from .materialization import (
    MATERIALIZATION_CONFIG,
    configure_materialization_workspace,
    materialize_batch_in_workspace,
    materialize_scenario_in_workspace,
    preview_materialization_in_workspace,
)
from .parse import part_name
from .proof import ViewProof
from ..run.vision_client import Unmeasured, resolve_vision_model, vision_chat
from ..source_grounding import INDEPENDENT_SCENARIO_GUIDANCE, SOURCE_OUTCOME_GUIDANCE, action_code_guidance, record_role_problem, reveals_source_answer
from .reviewed_sources import EVIDENCE, REVIEW_REQUIRED, load_evidence
from .workspace import (
    AUDIO_SUFFIXES,
    IMAGE_SUFFIXES,
    RESULT,
    Design,
    DocumentRecord,
    Modality,
    Proposal,
    load_design,
    marker_matches,
    save_design,
    seal_design,
)

logger = logging.getLogger(__name__)

_INSPECT_IMAGE_SUFFIXES = frozenset({*IMAGE_SUFFIXES, ".webp", ".bmp", ".tif", ".tiff"})
_INSPECT_AUDIO_SUFFIXES = frozenset({*AUDIO_SUFFIXES, ".wave"})
_INSPECT_MODEL_ALLOWED_MODES = frozenset({"none", "keep"})
_SUPPORTED_INPUT_AUDIO_FORMATS = frozenset({"wav", "mp3"})
_SANDBOX_SAMPLE_TIMEOUT_S = 30

_SANDBOXED_SAMPLE_ANALYZER = """
import base64, json, sys, wave
from pathlib import Path

kind = sys.argv[1]
path = Path(sys.argv[2])
out = {}
if kind == "image":
    from fi.alk.synth.infer import analyze_image_sample
    stats = analyze_image_sample(path)
    out = {
        "width": stats.width,
        "height": stats.height,
        "color_mode": stats.color_mode,
        "estimated_noise_sigma": stats.estimated_noise_sigma,
        "brightness": stats.brightness,
        "contrast": stats.contrast,
        "recommended_profile": stats.recommended_profile,
    }
elif kind == "pdf":
    from pypdf import PdfReader
    out = {"page_count": len(PdfReader(path).pages)}
elif kind == "pdf_raster":
    import fitz
    with fitz.open(path) as doc:
        if len(doc) > 0:
            raw = doc[0].get_pixmap(dpi=150).tobytes("png")
            out = {"png_b64": base64.b64encode(raw).decode("ascii")}
elif kind == "audio_wav":
    from fi.alk.synth.infer import analyze_audio_sample
    stats = analyze_audio_sample(path)
    channels = None
    try:
        with wave.open(str(path), "rb") as wf:
            channels = int(wf.getnchannels())
    except (wave.Error, EOFError, OSError):
        channels = 1
    out = {
        "sample_rate": stats.sample_rate,
        "duration_s": stats.duration_s,
        "rms_dbfs": stats.rms_dbfs,
        "estimated_snr_db": stats.estimated_snr_db,
        "recommended_profile": stats.recommended_profile,
        "channels": channels,
    }
print(json.dumps(out))
""".strip()


def _sandboxed_child_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in _CHILD_ENV if name in os.environ}
    if "PYTHONPATH" not in env:
        src_root = str(Path(__file__).resolve().parents[4])
        if Path(src_root).is_dir():
            env["PYTHONPATH"] = src_root
    return env


def _analyze_sample_in_sandboxed_child(sample_path: Path, *, kind: str) -> dict[str, Any]:
    """Decode untrusted media bytes inside a resource-limited child with no credentials."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", _SANDBOXED_SAMPLE_ANALYZER, kind, str(sample_path)],
            env=_sandboxed_child_env(),
            preexec_fn=_limits,
            capture_output=True,
            text=True,
            timeout=_SANDBOX_SAMPLE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if done.returncode != 0 or not done.stdout.strip():
        return {}
    try:
        parsed = json.loads(done.stdout.strip().splitlines()[-1])
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _transcode_audio_to_wav_in_sandbox(sample_path: Path) -> bytes | None:
    """Best-effort sandboxed ffmpeg transcode (e.g. .m4a -> PCM WAV) for input_audio."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    try:
        done = subprocess.run(
            [
                ffmpeg_bin,
                "-v",
                "error",
                "-i",
                str(sample_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                "pipe:1",
            ],
            env=_sandboxed_child_env(),
            preexec_fn=_limits,
            capture_output=True,
            timeout=_SANDBOX_SAMPLE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode == 0 and len(done.stdout) >= 12 and done.stdout[:4] == b"RIFF":
        return done.stdout
    return None

_PII_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PII_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PII_ACCOUNT_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_PII_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
)
_PII_PATH_RE = re.compile(
    r"(?:file://[^\s\"']+|/(?:Users|home|work|tmp|var|etc|opt|private)/[^\s\"']+)",
    re.IGNORECASE,
)
_PII_DATA_URI_RE = re.compile(
    r"data:(?:image|audio)/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+",
    re.IGNORECASE,
)

_IMAGE_INSPECT_SYSTEM_PROMPT = (
    "You inspect sample documents/images solely to describe their STRUCTURE for synthetic "
    "benchmark generation. NEVER return real personal data, names, emails, phone numbers, "
    "street addresses, account/tax/invoice numbers, or exact monetary amounts from the image. "
    "Replace every real value with a typed placeholder such as <redacted:name>, "
    "<redacted:organization>, <redacted:email>, <redacted:phone>, <redacted:date>, "
    "<redacted:currency>, <redacted:id>, or <redacted:address>. "
    "Return a JSON object with keys: layout_regions (list of strings), field_labels (list of strings), "
    "table_columns (list of strings), language (string), script (string), currency (string or null), "
    "visual_cues (object with booleans/strings for stamps, handwriting, skew, blur), and "
    "redacted_field_examples (object mapping field_label -> '<redacted:type>')."
)

_AUDIO_TRANSCRIPT_SYSTEM_PROMPT = (
    "Transcribe the audio sample solely to summarize spoken style and slot structure for synthetic "
    "ASR generation. Replace EVERY real person name, email, phone number, address, account/ID number, "
    "or date of birth with typed placeholders (<redacted:name>, <redacted:phone>, <redacted:email>, "
    "<redacted:id>, <redacted:address>, <redacted:date>). Return a JSON object with keys: "
    "language (string), redacted_transcript (string), and spoken_cues (list of strings)."
)


def _redact_pii_text(text: str) -> str:
    """Scrub raw PII patterns, local filesystem paths, and embedded base64 media URIs."""
    cleaned = _PII_DATA_URI_RE.sub("<redacted:media>", text)
    cleaned = _PII_PATH_RE.sub("<redacted:path>", cleaned)
    cleaned = _PII_EMAIL_RE.sub("<redacted:email>", cleaned)
    cleaned = _PII_SSN_RE.sub("<redacted:ssn>", cleaned)
    cleaned = _PII_ACCOUNT_RE.sub("<redacted:account>", cleaned)
    cleaned = _PII_PHONE_RE.sub("<redacted:phone>", cleaned)
    return cleaned


def _redact_pii_structure(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_pii_text(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_pii_structure(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_pii_structure(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_pii_structure(item) for item in value]
    return value


def _sanitize_redacted_examples(raw: Any) -> dict[str, str]:
    """Ensure example value map only ever emits `<redacted:type>` placeholders."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, val in raw.items():
        label = _redact_pii_text(str(key)).strip()
        if not label:
            continue
        text = str(val or "").strip()
        if re.fullmatch(r"<redacted:[a-z0-9_.-]+>", text, re.IGNORECASE):
            out[label] = text.lower()
        else:
            out[label] = "<redacted:value>"
    return out

DESIGN_SERVER = "design"
FINISHED_MARKER = ".futureagi-build-finished.json"
# The question the person has not answered yet, written by whoever asked it; while it is there the
# design is waiting (or parked), and nothing changes.
PENDING_QUESTION = ".futureagi-pending-question.json"
PARKED = (
    "The person has not answered yet, so the design is parked until they do. End your turn now: "
    "say nothing more and call nothing else."
)
# Writers and the judge read only the first 14 hard constraints.
MOST_AGENT_RULES = 14
# A file the design writes under attached/: text an attached server reads, kept small.
ATTACHED_SUFFIXES = (".md", ".txt", ".csv", ".json")
MOST_ATTACHED_BYTES = 200_000
APPROVE, CHANGE = "approve", "change"
APPROVAL_OPTIONS = [
    {
        "id": APPROVE,
        "label": "Build this",
        "description": "Approve the design and start building",
    },
    {
        "id": CHANGE,
        "label": "Change something",
        "description": "Say what to change first",
    },
]

# Asked in place of APPROVAL_OPTIONS while the type is open: "Build this" must never be offered
# for a design that cannot be built yet.
MODALITY_OPTIONS = [
    {"id": "chat", "label": "Chat", "description": "People type to the agent"},
    {"id": "voice", "label": "Voice call", "description": "People speak to the agent on a call"},
    {
        "id": "ocr_document",
        "label": "OCR / Document",
        "description": "Synthetic document images for OCR and field extraction",
    },
    {
        "id": "speech_asr",
        "label": "Speech / ASR",
        "description": "Synthetic spoken audio for speech recognition and transcription",
    },
    {
        "id": "multimodal_vqa",
        "label": "Multimodal VQA",
        "description": "Synthetic charts, UI screens, and visual reasoning tasks",
    },
    {
        "id": "procedural_sim",
        "label": "Procedural simulation",
        "description": "Solver-verified procedural planning and reasoning environments",
    },
]

_MODALITY_LABELS: dict[str, str] = {
    option["id"]: option["label"] for option in MODALITY_OPTIONS
}

Approve = Callable[[str, list[dict[str, str]]], Awaitable[str | Answer]]


def chosen_option(answer: str, options: list[dict[str, str]]) -> str | None:
    """The id of the option the person picked: its id, its label, or the card's flattened
    `label: description`."""
    said = answer.strip()
    for option in options:
        flattened = (
            f"{option['label']}: {option['description']}"
            if option.get("description")
            else option["label"]
        )
        if said in {option["id"], option["label"], flattened}:
            return option["id"]
    return None


def audio_names(design: Design) -> list[str]:
    """Reviewed sources leave audio out, so these names are the builder's only cue that the agent
    takes calls."""
    return [one.name for one in design.documents if one.is_audio]


def approval_question(name: str, proposal: Proposal) -> str:
    question = (
        f"Approve this design for {name}?\n\n{proposal.one_liner}\n\n{proposal.summary}"
        "\n\nUse cases:\n- " + "\n- ".join(proposal.use_cases)
    )
    if proposal.modality:
        label = _MODALITY_LABELS.get(proposal.modality, proposal.modality)
        question += f"\n\nAgent type: {label}"
        if proposal.modality_reason:
            question += f" - {proposal.modality_reason}"
    else:
        options_text = ", ".join(option["label"] for option in MODALITY_OPTIONS)
        question += f"\n\nWhat kind of environment is this? {options_text}"
    for section in ("records", "tools", "rules", "people", "dependencies"):
        items = getattr(proposal, section)
        if items:
            question += f"\n\n{section.capitalize()}:\n- " + "\n- ".join(items)
    return question


BUILD_IT_NOW = (
    "Build it now: the schema and seed rows, each tool with define_tool (change_tool for "
    "tools already in tools.json), the rules with add_policy_rule, sequences, world checks, "
    "sub-goals and the simulator prompt, then save_world."
)
BUILD_MATERIALIZED_NOW = (
    "Configure the materialization backend with configure_materialization (domain, families/voices/solver, "
    "mutations), then plan diverse named edge-case scenarios covering every approved use case and "
    "materialize them with materialize_scenario or materialize_batch. For EVERY scenario: "
    "(1) write `brief` as a concise 1–2 sentence description of the edge case being tested (NEVER "
    "prefix it with 'Held-out evaluation...' or 'Test split...' since the UI already displays the "
    "Held out split badge), "
    "(2) pass a unique, domain-authentic, scenario-specific top-level `prompt` (varying operational "
    "framing, role, and extraction/triage/reconciliation instructions — NEVER repeat one identical "
    "boilerplate prompt across scenarios), and "
    "(3) pass a concise, testable top-level `passes_when` distinct from `brief` describing what the "
    "agent must produce or do to pass (never duplicating `brief`, never leaking `test`-split ground "
    "truth). Verify with check_design, seal with finish_design, and in your final chat summary use "
    "plain Unicode (e.g. μ-law, WER ≤ 0.10 — NEVER raw LaTeX like `$\\mu$`) and proper newline-separated "
    "Markdown headings and bullets."
)


def _build_instruction(modality: str | None) -> str:
    return BUILD_MATERIALIZED_NOW if modality in SYNTHETIC_MODALITIES else BUILD_IT_NOW


def approved_with_changes(
    name: str, asked: Proposal, built: Proposal, edits: dict[str, Any]
) -> str:
    return (
        "Approved with the person's changes. Build the design below, not the one you "
        "proposed. They changed:\n"
        + describe_changes(asked, edits)
        + "\nDrop anything that depended on what they removed (use cases, tools, rules, "
        "people and the summary that mention it) so the design stays consistent.\n\n"
        + approval_question(name, built).split("\n\n", 1)[1]
        + "\n\n"
        + _build_instruction(built.modality)
    )


def edits_not_applied(refused: DesignEditError) -> str:
    return (
        "Not approved. The person approved with changes that could not be applied: "
        f"{refused.message}\nPropose the design again as it is, so they can review it again."
    )


def _approves(proposal: Proposal | None, answer: str) -> bool:
    return (
        proposal is not None
        and not proposal.dependencies
        and proposal.modality is not None
        and chosen_option(answer, APPROVAL_OPTIONS) == APPROVE
    )


def _edited(
    workspace: Path, design: Design, proposal: Proposal, edits: dict[str, Any]
) -> Proposal:
    evidence = load_evidence(workspace, design) if design.reviewed_source else None
    return apply_edits(proposal, edits, evidence)


def _pending(design: Design) -> Proposal | None:
    """The pending proposal, typed with the design's preset type when it has none: a proposal
    stored before proposals carried a type must still be approvable."""
    proposal = design.pending_proposal
    if proposal is not None and proposal.modality is None and design.modality:
        return proposal.model_copy(update={"modality": design.modality})
    return proposal


def edits_refusal(
    workspace: Path, answer: str, edits: dict[str, Any]
) -> DesignEditError | None:
    design = load_design(workspace)
    proposal = _pending(design)
    if proposal is None or not _approves(proposal, answer):
        return None
    try:
        _edited(workspace, design, proposal, edits)
    except DesignEditError as exc:
        return exc
    return None


def settle_proposal(workspace: Path, answer: str, edits: dict[str, Any] | None = None) -> bool:
    """Settle the pending proposal with the person's answer; whether they approved it. Changes
    sent with an approval are applied first; changes that do not apply raise DesignEditError
    and leave the proposal pending."""
    design = load_design(workspace)
    proposal = _pending(design)
    approved = _approves(proposal, answer)
    if approved and proposal is not None and edits is not None:
        proposal = _edited(workspace, design, proposal, edits)
    update: dict[str, Any] = {"pending_proposal": None}
    if approved:
        update.update(
            proposal=proposal,
            modality=proposal.modality,
            stage="world" if design.stage == "interview" else design.stage,
        )
    design = design.model_copy(update=update)
    save_design(workspace, design)
    if approved:
        write_contract(workspace, design)
    return approved


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text[:4000]}], "is_error": True}


def _safe(handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> Any:
    """A tool's failure reported to the model as an error; raised, it would end the turn."""

    async def run(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await handler(args)
        except Exception as exc:  # noqa: BLE001 - reported to the model, never swallowed
            traceback.print_exc()
            return _err(f"The tool failed: {type(exc).__name__}: {exc}")

    return run


_POLICY_TABLE_NAMED = re.compile(rf"\b{POLICY_TABLE}\b", re.IGNORECASE)
_OWN_POLICY_TABLE = (
    f"{POLICY_TABLE} belongs to the policy: add_policy_rule makes it from each configurable "
    "rule's parameters, one row per parameter (name TEXT PRIMARY KEY, value TEXT NOT NULL, the "
    "value JSON). Read it in handlers; never create or fill it yourself."
)


def _json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


class DesignTools:
    """The design tools over one workspace, one world and the contract the session reads."""

    def __init__(
        self,
        workspace: Path,
        world: GeneratedWorld,
        contract: AgentContract,
        *,
        approve: Approve,
        postgres_dsn: Callable[[], str],
        output: Path,
        view_proof: ViewProof,
        attempt_id: str | None = None,
        before_validation: Callable[[], Awaitable[Any]] | None = None,
        validation_update: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        container_image: ContainerImageInspection | None = None,
        documents_dir: Path | None = None,
        personal_data_mode: str | None = None,
        vision_evaluator: Any = None,
    ) -> None:
        self.workspace = workspace
        self.world = world
        self.contract = contract
        self.approve = approve
        self.postgres_dsn = postgres_dsn
        self.output = output
        self.attempt_id = attempt_id
        self.container_image = container_image
        self.documents_dir = Path(documents_dir) if documents_dir is not None else None
        self.personal_data_mode = personal_data_mode
        self.vision_evaluator = vision_evaluator
        # Proves scenarios that call attached servers' tools on PostgreSQL, and reads what a
        # server offers; the caller owns it across reopenings and closes it.
        self.view_proof = view_proof
        self.done = False
        # Held across a finish or stop: two concurrent calls would both seal into one output.
        self._finishing = asyncio.Lock()
        self.before_validation = before_validation
        self.validation_update = validation_update
        self.last_seal_progress = 0.0
        self._seal_task: asyncio.Task[Any] | None = None
        # Set when the session has to be opened again: the world was saved (the scenario tools
        # open), or the contract the writers were given changed.
        self.reopen = False
        # Consecutive check_design failure tracking so a stuck builder cannot loop indefinitely.
        self._last_check_failure: tuple[str, str, str] | None = None
        self._same_check_failures = 0
        self._consecutive_check_failures = 0

    # --- state --------------------------------------------------------------------------------

    def design(self) -> Design:
        return load_design(self.workspace)

    def _unapproved(self) -> str:
        if (self.workspace / PENDING_QUESTION).is_file():
            return PARKED
        design = self.design()
        if design.reviewable_documents and design.reviewed_source is None:
            return REVIEW_REQUIRED
        if design.stage == "interview":
            return (
                "Nothing is built before the person approves the design. Ask what you need, then "
                "call propose_design."
            )
        return ""

    def _tools(self) -> list[ToolDefinition]:
        return load_tools(self.workspace) if (self.workspace / TOOLS).is_file() else []

    def _policy(self) -> Policy:
        return (
            load_policy(self.workspace)
            if (self.workspace / POLICY).is_file()
            else Policy(rules=[])
        )

    def refresh_contract(self) -> None:
        """The contract the session's tools hold, rebuilt from the design view in place, and
        written to `contract.json`."""
        fresh = write_contract(self.workspace, self.design())
        # The channels the world's tools offer come from the modality when the session opens.
        if fresh.modality != self.contract.modality:
            self.reopen = True
        for field in ("modality", "one_liner", "tools", "hard_constraints", "real_use_cases"):
            setattr(self.contract, field, getattr(fresh, field))

    def snapshot(self) -> None:
        """The world written back to the workspace, ungated, with the sequences and world checks
        the world server holds (its draft while one is open)."""
        draft_path = self.workspace / DRAFT
        recorded = read_manifest(self.workspace) if saved(self.workspace) else {}
        draft = (
            json.loads(draft_path.read_text(encoding="utf-8"))
            if draft_path.is_file()
            else {}
        )
        self.world.tools = world_tool_specs(self.workspace) if self._tools() else []
        save(
            self.world,
            self.workspace,
            notes=str(recorded.get("notes") or ""),
            sequences=list(draft.get("sequences", recorded.get("sequences")) or []),
            world_checks=dict(
                draft.get("world_checks", recorded.get("world_checks")) or {}
            ),
            implementation=WORLD_IMPLEMENTATION,
        )

    def _changed(self) -> None:
        self.refresh_contract()
        self.snapshot()
        if self.design().stage == "suite":
            self.reopen = True

    def _using(self, name: str) -> list[str]:
        return sorted(
            scenario.name
            for scenario in read_all(self.workspace)
            if any(step.tool == name for step in scenario.solution)
        )

    def brief(self) -> str:
        design = self.design()
        lines = [
            f"Design: {design.name} ({design.modality or 'agent type not set'}), stage {design.stage}.",
        ]
        if design.template is not None:
            lines.append(
                f"Customizing the template {design.template.environment.name} "
                f"({design.template.environment.digest[:19]}): its environment and suite are "
                "unpacked here. The result is a new environment, not a change to the template."
            )
        else:
            lines.append("Built from scratch: there is no template.")
        if audio := audio_names(design):
            lines.append("Audio files attached: " + ", ".join(audio) + ".")
        if design.inherited_schema:
            lines.append(
                "Inherited schema that PostgreSQL runs do not enforce (the handlers do): "
                + "; ".join(design.inherited_schema)
            )
        lines.append(
            f"\nThe person's requirements:\n{design.requirements or '(none given)'}"
        )
        if design.proposal is not None:
            lines.append(
                f"\nThe approved design:\n{design.proposal.one_liner}\n\n{design.proposal.summary}"
                "\n\nUse cases:\n- " + "\n- ".join(design.proposal.use_cases)
            )
        tools = self._tools()
        lines.append(
            f"\nTools: {', '.join(tool.name for tool in tools) or 'none yet'}. "
            f"Policy rules: {', '.join(rule.id for rule in self._policy().rules) or 'none yet'}. "
            f"Scenarios: {len(read_all(self.workspace))} (target: {design.scenario_count})."
        )
        if design.modality in SYNTHETIC_MODALITIES:
            mat_cfg = self.workspace / MATERIALIZATION_CONFIG
            lines.append(
                f"Materialization backend ({design.modality}): "
                + (
                    "configured (materialization_config.json present). Use materialize_scenario / "
                    "materialize_batch / preview_materialization to generate edge-case scenarios."
                    if mat_cfg.is_file()
                    else "not configured yet. Call configure_materialization first, then materialize "
                    "named edge-case scenarios with materialize_scenario or materialize_batch."
                )
            )
        if evidence := load_evidence(self.workspace, design):
            lines.append(SOURCE_OUTCOME_GUIDANCE + action_code_guidance(evidence["cases"]) + INDEPENDENT_SCENARIO_GUIDANCE)
            lines.append(
                "Approved source evidence is available through read_source: "
                + ", ".join(
                    f"{len(evidence[section])} {section}" for section in ("documents", "records", "cases")
                )
                + ". Use only the approved projection."
            )
        servers = load_servers(self.workspace)
        lines.append(
            "Attached servers: "
            + (
                "; ".join(
                    f"{one.id} ({one.server}: {', '.join(one.tool_names())})"
                    for one in servers
                )
                or "none"
            )
            + "."
        )
        return "\n".join(lines)

    # --- tools --------------------------------------------------------------------------------

    async def propose_design(self, args: dict[str, Any]) -> dict[str, Any]:
        design = self.design()
        if design.reviewable_documents and design.reviewed_source is None:
            return _err(REVIEW_REQUIRED)
        try:
            proposal = Proposal.model_validate(args)
        except ValidationError as exc:
            return _err(f"Not proposed: {exc}")
        fixed = ""
        if design.modality and proposal.modality != design.modality:
            # A design's type, once set, is never changed by a proposal; the reason given for
            # another type would contradict the type on the card.
            proposal = proposal.model_copy(update={"modality": design.modality, "modality_reason": ""})
            fixed = f"This design's agent type is fixed as {design.modality}: design it for {design.modality}.\n"
        proposal_text = "\n".join(
            [
                proposal.one_liner,
                proposal.summary,
                *proposal.use_cases,
                *proposal.records,
                *proposal.tools,
                *proposal.rules,
                *proposal.people,
                *proposal.dependencies,
            ]
        )
        headings = "\n".join(proposal.use_cases)
        for case in load_evidence(self.workspace, design).get("cases", []):
            if reveals_source_answer(headings, case):
                return _err("Revise the use-case headings before requesting approval. Describe the situation "
                            "without disclosing the expected code, queue, priority, or score in the heading; "
                            "retain the complete approved policy and its outcomes in the rules.")
            if problem := record_role_problem(proposal_text, case):
                return _err(
                    "Revise the proposal before requesting approval. " + problem
                )
        save_design(
            self.workspace, design.model_copy(update={"pending_proposal": proposal})
        )
        answer = await self.approve(
            approval_question(design.name, proposal),
            APPROVAL_OPTIONS if proposal.modality else MODALITY_OPTIONS,
        )
        if (self.workspace / PENDING_QUESTION).is_file():
            return _err(PARKED)
        said, edits = (answer.text, answer.edits) if isinstance(answer, Answer) else (answer, None)
        try:
            approved = self.answer_proposal(said, edits)
        except DesignEditError as exc:
            return _ok(fixed + edits_not_applied(exc))
        if not approved:
            return _ok(
                fixed + f"Not approved. The person said: {said or '(nothing)'}\n"
                "Change the design accordingly and propose it again; ask if it is unclear."
                + ("" if proposal.modality else self._type_answer(said))
            )
        if edits and edits.get("edits"):
            built = self.design().proposal or proposal
            return _ok(fixed + approved_with_changes(design.name, proposal, built, edits))
        approved_modality = self.design().modality or proposal.modality
        return _ok(fixed + "Approved. " + _build_instruction(approved_modality))

    @staticmethod
    def _type_answer(answer: str) -> str:
        if chosen := chosen_option(answer, MODALITY_OPTIONS):
            return (
                f"\nThe person's answer is the agent type: {chosen}. Propose again with "
                f"modality {chosen}."
            )
        modality_names = ", ".join(get_args(Modality))
        return (
            f"\nThe agent type ({modality_names}) is not set: ask which modality this "
            "environment targets, then propose again with modality."
        )

    def answer_proposal(self, answer: str, edits: dict[str, Any] | None = None) -> bool:
        approved = settle_proposal(self.workspace, answer, edits)
        if approved:
            self.refresh_contract()
        return approved

    async def _put_tool(self, args: dict[str, Any], *, new: bool) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        name = str(args.get("name") or "")
        tools = self._tools()
        exists = any(tool.name == name for tool in tools)
        if new and exists:
            return _err(f"{name} already exists; use change_tool")
        if not new and not exists:
            return _err(
                f"there is no tool {name}; tools: "
                f"{', '.join(tool.name for tool in tools) or 'none'}"
            )
        if "__" in name or name in attached_tool_names(self.workspace):
            return _err(f"{name} is an attached server's tool name; choose another")
        try:
            definition = ToolDefinition.model_validate(
                {
                    "name": name,
                    "description": args.get("description"),
                    "parameters": args.get("parameters"),
                    "mutates_state": args.get("mutates_state"),
                    "returns": args.get("returns"),
                }
            )
        except ValidationError as exc:
            return _err(f"Not saved: {exc}")
        source = str(args.get("handler") or "")
        if problems := source_problems(source):
            return _err(
                "Not saved. The handler "
                + "; ".join(problems)
                + ". It runs against the world alone: define handle(args, db), raise "
                "ToolError(message, category=...) to refuse, and import only "
                + ", ".join(sorted(ALLOWED_IMPORTS))
                + "."
            )
        sample = args.get("sample_arguments")
        if not isinstance(sample, dict):
            return _err(
                "sample_arguments must be an object of arguments the tool accepts"
            )
        if problems := behaviour_problems(self.world, definition, source, sample):
            return _err("Not saved:\n- " + "\n- ".join(problems))
        (self.workspace / HANDLERS).mkdir(exist_ok=True)
        (self.workspace / HANDLERS / f"{name}.py").write_text(source, encoding="utf-8")
        self.world.handlers[name] = source
        kept = [tool for tool in tools if tool.name != name]
        _json(
            self.workspace / TOOLS,
            [
                tool.model_dump(mode="json", exclude_none=True)
                for tool in (
                    [*kept, definition]
                    if new
                    else [definition if tool.name == name else tool for tool in tools]
                )
            ],
        )
        self._changed()
        using = self._using(name)
        return _ok(
            f"{name} {'defined' if new else 'changed'}; the sample call holds."
            + (
                f" Re-prove the scenarios that call it: {', '.join(using)}."
                if using and not new
                else ""
            )
        )

    async def define_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._put_tool(args, new=True)

    async def change_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._put_tool(args, new=False)

    async def drop_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        name = str(args.get("name") or "")
        tools = self._tools()
        if not any(tool.name == name for tool in tools):
            return _err(f"there is no tool {name}")
        # The design decides and the suite follows: scenarios that call a dropped tool no longer
        # prove, so nothing seals until they are rewritten or dropped.
        using = self._using(name)
        _json(
            self.workspace / TOOLS,
            [
                tool.model_dump(mode="json", exclude_none=True)
                for tool in tools
                if tool.name != name
            ],
        )
        (self.workspace / HANDLERS / f"{name}.py").unlink(missing_ok=True)
        self.world.handlers.pop(name, None)
        self._changed()
        return _ok(
            f"{name} dropped: its definition, handler and contract entry are gone."
            + (
                f" These scenarios call it and must be rewritten or dropped before the design "
                f"seals: {', '.join(using)}."
                if using
                else ""
            )
        )

    def _rows_from_policy(self, policy: Policy) -> None:
        """The world's `environment_policy` holds the parameters' defaults, which the handlers
        read. The design tools own the table: it is made again in its one shape every time."""
        defaults = {
            name: parameter.default for name, parameter in policy.parameters().items()
        }
        if not defaults and POLICY_TABLE not in self.world.state():
            return
        store = self.world.store
        store.execute(f"DROP TABLE IF EXISTS {POLICY_TABLE}")
        store.execute(
            f"CREATE TABLE {POLICY_TABLE} (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        for name, value in defaults.items():
            store.execute(
                f"INSERT INTO {POLICY_TABLE} (name, value) VALUES (?, ?)",
                (name, json.dumps(value)),
            )

    def _put_policy(
        self, rules: list[PolicyRule], graded: dict[str, list[str] | None]
    ) -> str:
        try:
            policy = Policy(rules=rules)
        except ValidationError as exc:
            return f"Not saved: {exc}"
        agent_rules = policy.rule_ids(RuleClass.AGENT_POLICY)
        if len(agent_rules) > MOST_AGENT_RULES:
            return (
                f"Not saved: {len(agent_rules)} agent rules; writers and the judge read at most "
                f"{MOST_AGENT_RULES}. Merge some."
            )
        catalogue = {one.name for one in load_catalogue(self.workspace).sub_goals}
        design = self.design()
        scored = {
            rule: names
            for rule, names in design.policy_profile.scored_agent_rules.items()
            if rule in agent_rules
        }
        for rule, names in graded.items():
            if names is None:
                continue
            if rule not in agent_rules:
                return f"Not saved: only agent_policy rules are graded, and {rule} is not one"
            if unknown := sorted(set(names) - catalogue):
                return (
                    f"Not saved: {', '.join(unknown)} not in the sub-goal catalogue; add them "
                    "with add_sub_goal first"
                )
            if names:
                scored[rule] = list(names)
            else:
                scored.pop(rule, None)
        # The world first: if its rows cannot be written, nothing else changes.
        self._rows_from_policy(policy)
        _json(
            self.workspace / POLICY,
            {
                "rules": [
                    rule.model_dump(mode="json", by_alias=True, exclude_defaults=True)
                    for rule in policy.rules
                ]
            },
        )
        save_design(
            self.workspace,
            design.model_copy(
                update={
                    "policy_profile": design.policy_profile.model_copy(
                        update={"scored_agent_rules": scored}
                    )
                }
            ),
        )
        self._changed()
        return ""

    @staticmethod
    def _rule(args: dict[str, Any], before: PolicyRule | None = None) -> PolicyRule:
        current = before.model_dump(by_alias=True) if before else {}
        return PolicyRule.model_validate(
            {
                "id": args.get("id"),
                "text": args.get("text") or current.get("text"),
                "class": args.get("rule_class") or current.get("class"),
                "parameters": args.get("parameters")
                if args.get("parameters") is not None
                else current.get("parameters") or {},
            }
        )

    async def add_policy_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        rules = self._policy().rules
        if any(rule.id == args.get("id") for rule in rules):
            return _err(f"{args.get('id')} already exists; use change_policy_rule")
        try:
            rule = self._rule(args)
        except ValidationError as exc:
            return _err(f"Not saved: {exc}")
        if said := self._put_policy([*rules, rule], {rule.id: args.get("graded_by")}):
            return _err(said)
        return _ok(f"{rule.id} added ({rule.rule_class.value}).")

    async def change_policy_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        rules = self._policy().rules
        before = next((rule for rule in rules if rule.id == args.get("id")), None)
        if before is None:
            return _err(f"there is no rule {args.get('id')}")
        try:
            rule = self._rule(args, before)
        except ValidationError as exc:
            return _err(f"Not saved: {exc}")
        replaced = [rule if one.id == rule.id else one for one in rules]
        if said := self._put_policy(replaced, {rule.id: args.get("graded_by")}):
            return _err(said)
        return _ok(f"{rule.id} changed.")

    async def drop_policy_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        rules = self._policy().rules
        if not any(rule.id == args.get("id") for rule in rules):
            return _err(f"there is no rule {args.get('id')}")
        kept = [rule for rule in rules if rule.id != args.get("id")]
        if said := self._put_policy(kept, {}):
            return _err(said)
        return _ok(f"{args.get('id')} dropped.")

    @property
    def validation_running(self) -> bool:
        return self._seal_task is not None and not self._seal_task.done()

    async def _seal(self, out: Path | None) -> tuple[Any, Any]:
        if self.validation_running:
            raise ReleaseError(
                "design_validation_running",
                "Validation is already running or stopping; wait for it to finish before trying again.",
            )
        stopped = threading.Event()
        operation_id = str(uuid.uuid4())
        latest: dict[str, Any] = {"phase": "preparing", "completed": 0, "total": 0}

        sent: dict[str, Any] = {}

        async def publish(state: str = "running") -> None:
            nonlocal sent
            update = {
                **latest,
                "operation_id": operation_id,
                "state": state,
                "tool": "finish_design" if out is not None else "check_design",
            }
            if self.validation_update and update != sent:
                await self.validation_update(update)
                sent = update

        def progress(phase: str = "preparing", completed: int = 0, total: int = 0) -> None:
            nonlocal latest
            if stopped.is_set():
                raise CancelledError("design validation canceled")
            self.last_seal_progress = time.monotonic()
            latest = {"phase": phase, "completed": completed, "total": total}

        def seal(destination: Path) -> tuple[Any, Any]:
            progress()
            return seal_design(
                self.workspace,
                destination,
                postgres_dsn=self.postgres_dsn(),
                on_progress=progress,
                container_image=self.container_image,
            )

        def run() -> tuple[Any, Any]:
            if out is not None:
                return seal(out)
            # The worker owns these files until it exits, including after async cancellation.
            with tempfile.TemporaryDirectory(prefix="design-check-") as scratch:
                return seal(Path(scratch) / "out")

        async def validate() -> tuple[Any, Any]:
            if self.before_validation:
                await self.before_validation()
            return await asyncio.to_thread(run)

        task = self._seal_task = asyncio.create_task(validate())
        # A canceled caller no longer awaits the worker's eventual exception.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            await publish()
            while not task.done():
                await asyncio.wait({task}, timeout=1.0)
                if not task.done():
                    await publish()
            result = task.result()
            await publish("completed")
            return result
        except asyncio.CancelledError:
            stopped.set()
            raise
        except Exception:
            stopped.set()
            await publish("failed")
            raise

    def _finished(self) -> str:
        """Why a design that already finished takes no second finish or stop. Sealing again
        rewrites the output the platform collects, so a later turn could hand it a half-written
        folder (a live design failed that way)."""
        if not marker_matches(self.workspace / FINISHED_MARKER, self.attempt_id):
            return ""
        try:
            result = json.loads((self.output / RESULT).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
        if not isinstance(result, dict) or result.get("attempt_id") != self.attempt_id:
            return ""
        if result.get("status") == "completed":
            return (
                f"Already sealed as {result['environment']['name']} with "
                f"{result['suite']['scenarios']} scenarios; nothing more to do. Tell the person "
                "it is ready."
            )
        return "This design has already stopped; nothing more to do."

    def _not_ready(self) -> str:
        if (self.workspace / PENDING_QUESTION).is_file():
            return PARKED
        design = self.design()
        if design.reviewable_documents and design.reviewed_source is None:
            return REVIEW_REQUIRED
        stage = design.stage
        if stage != "suite":
            return (
                "Not yet: the world is not saved. Build it and call save_world, then write the "
                "scenarios."
                if stage == "world"
                else self._unapproved()
            )
        return ""

    # Deterministic workspace-content errors that cannot resolve unless workspace files change.
    _DETERMINISTIC_CHECK_ERRORS = frozenset(
        {
            "design_check_files_invalid",
            "suite_check_files_invalid",
            "design_suite_incomplete",
            "design_world_missing",
            "design_world_unsafe",
            "design_output_exists",
            "design_materialization_invalid",
            "design_quality_gate_failed",
            "design_media_digest_mismatch",
            "design_ground_truth_digest_mismatch",
            "design_inv1_violation",
            "design_inv2_violation",
            "design_prompt_diversity_failed",
            "suite_scenario_invalid",
            "suite_policy_profile_invalid",
            "suite_release_invalid",
        }
    )

    def _workspace_fingerprint(self) -> str:
        """Content digest of every workspace input that seal_design reads."""
        digest = hashlib.sha256()
        root = self.workspace
        for name in (
            "design.json",
            MATERIALIZATION_CONFIG,
            TOOLS,
            POLICY,
            SERVERS,
            "sub_goals.json",
            "simulator_prompt.md",
            "manifest.json",
            WORLD_MODULE,
            DATABASE,
            f"{DATABASE}-wal",
            f"{DATABASE}-shm",
            EVIDENCE,
        ):
            path = root / name
            if not path.is_file():
                continue
            digest.update(f"F:{name}\0".encode("utf-8"))
            try:
                with path.open("rb") as handle:
                    while chunk := handle.read(65536):
                        digest.update(chunk)
            except OSError:
                digest.update(b"<unreadable>")
            digest.update(b"\0")
        for directory in (HANDLERS, "scenarios", ATTACHED):
            base = root / directory
            if not base.is_dir():
                continue
            for path in sorted(one for one in base.rglob("*") if one.is_file()):
                rel = path.relative_to(root).as_posix()
                digest.update(f"F:{rel}\0".encode("utf-8"))
                try:
                    with path.open("rb") as handle:
                        while chunk := handle.read(65536):
                            digest.update(chunk)
                except OSError:
                    digest.update(b"<unreadable>")
                digest.update(b"\0")
        return digest.hexdigest()

    def _format_check_design_error(
        self, code: str, detail: str, *, unchanged: bool, skipped: bool = False
    ) -> str:
        message = f"Would not seal. {code}: {detail}"
        if code == "design_check_files_invalid":
            message += (
                "\nCheck files under scenarios/*/checks/ are generated from sub_goals.json "
                "and must match it byte-for-byte. Re-submit the affected sub-goal with "
                "add_sub_goal or call save_scenarios to rewrite checks/*.py from "
                "sub_goals.json, then re-prove affected scenarios."
            )
        if skipped and unchanged and self._same_check_failures >= 3:
            message += (
                f"\nThis is refusal {self._same_check_failures} with the exact same error "
                "and no workspace changes; sealing was skipped. Fix the named issue using "
                "the design or scenario tools before calling check_design again, or call "
                "stop_design with the reason."
            )
        elif self._same_check_failures >= 3:
            message += (
                f"\nThis is refusal {self._same_check_failures} for the same error ({code}). "
                "Do not keep calling check_design in a loop: diagnose and fix the failing "
                "scenario or check with try_check/prove_scenarios/add_sub_goal/edit_scenario "
                "first, or call stop_design with the reason."
            )
        elif self._consecutive_check_failures >= 8:
            message += (
                f"\ncheck_design has failed {self._consecutive_check_failures} times in a row. "
                "Stop retrying check_design until you have verified the failing scenarios "
                "with try_check or prove_scenarios, or call stop_design with the reason."
            )
        return message

    async def check_design(self, _args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._not_ready():
            return _err(refused)
        fp_before = self._workspace_fingerprint()
        if (
            self._last_check_failure is not None
            and self._last_check_failure[0] == fp_before
            and self._last_check_failure[1] in self._DETERMINISTIC_CHECK_ERRORS
            and self._same_check_failures >= 3
        ):
            self._same_check_failures += 1
            self._consecutive_check_failures += 1
            _, code, detail = self._last_check_failure
            return _err(
                self._format_check_design_error(
                    code, detail, unchanged=True, skipped=True
                )
            )
        try:
            _environment, suite = await self._seal(None)
        except ReleaseError as exc:
            fp_after = self._workspace_fingerprint()
            same_error = (
                self._last_check_failure is not None
                and self._last_check_failure[1:] == (exc.code, exc.detail)
            )
            unchanged = same_error and self._last_check_failure[0] == fp_before
            self._same_check_failures = (
                self._same_check_failures + 1 if same_error else 1
            )
            self._consecutive_check_failures += 1
            self._last_check_failure = (fp_after, exc.code, exc.detail)
            return _err(
                self._format_check_design_error(
                    exc.code, exc.detail, unchanged=unchanged
                )
            )
        self._last_check_failure = None
        self._same_check_failures = 0
        self._consecutive_check_failures = 0
        unused = sorted(
            {tool.name for tool in self._tools()}
            - {
                step.tool
                for scenario in read_all(self.workspace)
                for step in scenario.solution
            }
        )
        return _ok(
            f"It seals: {len(suite.scenarios)} scenarios proved on SQLite and PostgreSQL, every "
            "agent rule graded and every use case covered."
            + (
                f" No scenario's solution calls {', '.join(unused)}: if the approved design "
                "removed them, drop_tool now; otherwise give them a scenario."
                if unused
                else ""
            )
            + " Call finish_design when the person's requirements are met."
        )

    async def detach_server(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        path = self.workspace / SERVERS
        servers = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        found = next((one for one in servers if one.get("id") == args.get("id")), None)
        if found is None:
            return _err(
                f"no attached server {args.get('id')!r}; attached: "
                f"{', '.join(str(one.get('id')) for one in servers) or 'none'}"
            )
        kept = [one for one in servers if one is not found]
        if kept:
            _json(path, kept)
        else:
            path.unlink()
        folder = str((found.get("attach") or {}).get("directory") or "")
        parts = Path(folder).parts
        removed = False
        # A folder under attached/ that no remaining server reads goes with it: kept only when a
        # remaining server's folder is the same, lies inside it or holds it, however spelled.
        if (
            parts[:1] == (ATTACHED,)
            and ".." not in parts
            and not any(
                other[: len(parts)] == parts or parts[: len(other)] == other
                for other in (
                    Path(str((one.get("attach") or {}).get("directory") or "")).parts
                    for one in kept
                )
                if other
            )
        ):
            shutil.rmtree(self.workspace / folder, ignore_errors=True)
            removed = True
        self._changed()
        prefix = f"{found['id']}__"
        using = sorted(
            scenario.name
            for scenario in read_all(self.workspace)
            if any(step.tool.startswith(prefix) for step in scenario.solution)
        )
        return _ok(
            f"{found['id']} detached"
            + (f", and its folder {folder} removed" if removed else "")
            + "."
            + (
                f" These scenarios call its tools and must be rewritten or dropped: "
                f"{', '.join(using)}."
                if using
                else ""
            )
        )

    async def write_attached_file(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        relative = Path(str(args.get("path") or ""))
        text = str(args.get("text") or "")
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or len(relative.parts) < 3
            or relative.parts[0] != ATTACHED
            or relative.suffix not in ATTACHED_SUFFIXES
        ):
            return _err(
                f"path must be {ATTACHED}/<folder>/<file> ending in {', '.join(ATTACHED_SUFFIXES)}"
            )
        if not text.strip() or len(text.encode("utf-8")) > MOST_ATTACHED_BYTES:
            return _err(
                f"text must be non-empty and at most {MOST_ATTACHED_BYTES} bytes"
            )
        target = self.workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.is_file()
        target.write_text(text, encoding="utf-8")
        self._changed()
        return _ok(
            f"{relative} {'replaced' if existed else 'written'}. An attached server reads it "
            f"once one is attached to {relative.parent}."
        )

    async def attach_server(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        if not saved(self.workspace):
            return _err(
                "Build the world first: a server is attached to a world that exists."
            )
        attach: dict[str, Any] = {}
        if args.get("tables"):
            attach["database_reader"] = {"tables": list(args["tables"])}
        if args.get("directory"):
            attach["directory"] = str(args["directory"])
        try:
            server = AttachedServer.model_validate(
                {
                    "id": args.get("id"),
                    "server": args.get("server"),
                    "tools": args.get("tools"),
                    "attach": attach,
                }
            )
        except ValidationError as exc:
            return _err(f"Not attached: {exc}")
        path = self.workspace / SERVERS
        before = path.read_bytes() if path.is_file() else None
        servers = [one for one in load_servers(self.workspace) if one.id != server.id]
        replaced = len(servers) < len(load_servers(self.workspace))
        servers.append(server)
        # Validated before it is written: a bad entry would break the seed of every scenario.
        if problems := server_problems(
            servers, self.workspace, self._tools(), self.workspace / DATABASE
        ):
            return _err("Not attached: " + "; ".join(problems))
        _json(
            path,
            [one.model_dump(mode="json", exclude_defaults=True) for one in servers],
        )
        try:
            offered = {
                tool.name: tool
                for tool in await asyncio.to_thread(self.view_proof.definitions)
            }
            writes = sorted(
                name for name in server.tool_names() if offered[name].mutates_state
            )
            if writes:
                raise ReleaseError(
                    "design_server_unsafe",
                    f"{', '.join(writes)} may change state; attach read-only tools only",
                )
        except Exception as exc:  # noqa: BLE001 - rolled back and reported to the model
            if before is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(before)
            return _err(f"Not attached: the server did not start as listed. {exc}")
        self._changed()
        listed = "\n".join(
            f"- {name}: {offered[name].description.splitlines()[0][:200]}"
            for name in server.tool_names()
        )
        return _ok(
            f"{server.id} {'replaced' if replaced else 'attached'}; a fresh world offers:\n{listed}"
            "\nScenarios whose solutions call them are proved on PostgreSQL when submitted."
        )

    async def finish_design(self, _args: dict[str, Any]) -> dict[str, Any]:
        async with self._finishing:
            if finished := self._finished():
                return _ok(finished)
            if refused := self._not_ready():
                return _err(refused)
            try:
                environment, suite = await self._seal(self.output)
            except ReleaseError as exc:
                return _err(
                    f"Not finished; nothing was sealed. {exc.code}: {exc.detail}"
                )
            self._finish(
                {
                    "status": "completed",
                    "modality": self.design().modality,
                    "environment": {
                        "digest": environment.digest,
                        "name": environment.name,
                    },
                    "suite": {
                        "digest": suite.digest,
                        "name": suite.name,
                        "scenarios": len(suite.scenarios),
                    },
                }
            )
        return _ok(
            f"Sealed: environment {environment.name} {environment.digest[:19]} and suite "
            f"{suite.name} {suite.digest[:19]} with {len(suite.scenarios)} scenarios. Tell the "
            "person it is ready, in a few lines."
        )

    async def stop_design(self, args: dict[str, Any]) -> dict[str, Any]:
        reason = str(args.get("reason") or "").strip()
        async with self._finishing:
            if finished := self._finished():
                return _ok(finished)
            if not reason:
                return _err("say why the design cannot be finished")
            self._finish(
                {
                    "status": "failed",
                    "failure": {"code": "design_stopped", "message": reason},
                }
            )
        return _ok("Stopped. Tell the person why, in a line or two.")

    def fail_design(self, code: str, message: str) -> bool:
        """Record a terminal runtime failure (spend cap, repeated turn failures, or stall)
        so the hosted design control process exits promptly instead of looping."""
        if self._finished():
            self.done = True
            return False
        self._finish(
            {
                "status": "failed",
                "failure": {"code": code, "message": message},
            }
        )
        return True

    def _finish(self, result: dict[str, Any]) -> None:
        self.output.mkdir(parents=True, exist_ok=True)
        if self.attempt_id is not None:
            result = {**result, "attempt_id": self.attempt_id}
        _json(self.output / RESULT, result)
        _json(
            self.workspace / FINISHED_MARKER,
            {"status": result["status"], "attempt_id": self.attempt_id},
        )
        self.done = True

    # --- synthetic materialization tools ------------------------------------------------------

    def _resolve_documents_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        if self.documents_dir is not None:
            dirs.append(self.documents_dir)
        pointer = parsed_root(self.workspace) / ".documents-dir"
        if pointer.is_file():
            try:
                raw = pointer.read_text(encoding="utf-8").strip()
                if raw:
                    p = Path(raw)
                    if p not in dirs:
                        dirs.append(p)
            except OSError:
                pass
        default_docs = self.workspace.parent / "documents"
        if default_docs not in dirs:
            dirs.append(default_docs)
        return [d for d in dirs if d.is_dir()]

    def _locate_sample(
        self, design: Design, raw_name: str
    ) -> tuple[str, Path | None, DocumentRecord | None]:
        cleaned = raw_name.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(
                "Sample 'name' must be a plain sample filename or logical document name without path separators."
            )
        norm = cleaned.lower()
        norm_part = part_name(Path(cleaned).stem.lower())

        matched_record: DocumentRecord | None = None
        for rec in design.documents:
            candidates = {
                rec.name.lower(),
                rec.file.lower(),
                part_name(Path(rec.file).stem.lower()),
            }
            if norm in candidates or norm_part in candidates:
                matched_record = rec
                break

        matched_path: Path | None = None
        target_names = {norm, norm_part}
        if matched_record is not None:
            target_names.update(
                {
                    matched_record.name.lower(),
                    matched_record.file.lower(),
                    part_name(Path(matched_record.file).stem.lower()),
                }
            )
        for folder in self._resolve_documents_dirs():
            for entry in sorted(folder.iterdir()):
                if not entry.is_file() or entry.is_symlink():
                    continue
                entry_keys = {
                    entry.name.lower(),
                    part_name(entry.stem.lower()),
                }
                if target_names & entry_keys:
                    matched_path = entry
                    break
            if matched_path is not None:
                break

        if matched_path is None and matched_record is None:
            available = sorted(
                {
                    *(rec.file for rec in design.documents),
                    *(
                        entry.name
                        for folder in self._resolve_documents_dirs()
                        for entry in folder.iterdir()
                        if entry.is_file() and not entry.is_symlink()
                    ),
                }
            )
            raise ValueError(
                f"Sample {cleaned!r} not found. Available samples: {', '.join(available) or 'none'}."
            )
        display_name = (
            matched_record.file
            if matched_record is not None
            else (matched_path.name if matched_path is not None else cleaned)
        )
        return display_name, matched_path, matched_record

    def _read_parsed_sample_metadata(self, display_name: str) -> dict[str, Any]:
        stem_key = part_name(Path(display_name).stem.lower())
        meta_path = parsed_root(self.workspace) / stem_key / "metadata.md"
        if not meta_path.is_file():
            return {}
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}

    def _inspect_sample_sync(
        self,
        design: Design,
        *,
        name: str,
        include_transcript: bool,
    ) -> dict[str, Any]:
        display_name, sample_path, record = self._locate_sample(design, name)
        suffix = Path(display_name).suffix.lower()
        if sample_path is not None:
            file_sha256 = hashlib.sha256(sample_path.read_bytes()).hexdigest()
        elif record is not None:
            file_sha256 = record.sha256
        else:
            file_sha256 = hashlib.sha256(display_name.encode("utf-8")).hexdigest()

        effective_mode = (
            self.personal_data_mode
            if self.personal_data_mode is not None
            else design.personal_data_mode
        )
        mode_tag = effective_mode or "unset"
        model_allowed = effective_mode in _INSPECT_MODEL_ALLOWED_MODES

        cache_dir = parsed_root(self.workspace) / "_inspections"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_key = (
            f"{part_name(Path(display_name).stem.lower())}_"
            f"{file_sha256[:16]}_{mode_tag}_{'tx' if include_transcript else 'notx'}.json"
        )
        cache_file = cache_dir / cache_key
        if cache_file.is_file():
            try:
                cached_payload = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached_payload, Mapping):
                    return {**dict(cached_payload), "cached": True}
            except (OSError, ValueError):
                pass

        parsed_meta = self._read_parsed_sample_metadata(display_name)
        is_audio = suffix in _INSPECT_AUDIO_SUFFIXES
        is_pdf = suffix == ".pdf"
        is_image = suffix in _INSPECT_IMAGE_SUFFIXES
        if not (is_audio or is_pdf or is_image):
            raise ValueError(
                f"Sample {display_name!r} has unsupported suffix {suffix!r} for inspect_sample "
                "(supported: PNG, JPG, JPEG, PDF, WAV, MP3, M4A)."
            )

        if is_audio:
            result = self._inspect_audio_sample(
                display_name=display_name,
                sample_path=sample_path,
                parsed_meta=parsed_meta,
                effective_mode=effective_mode,
                model_allowed=model_allowed,
                include_transcript=include_transcript,
            )
        else:
            result = self._inspect_visual_sample(
                display_name=display_name,
                sample_path=sample_path,
                is_pdf=is_pdf,
                parsed_meta=parsed_meta,
                effective_mode=effective_mode,
                model_allowed=model_allowed,
            )

        clean_result = _redact_pii_structure(result)
        clean_result["cached"] = False
        tmp = cache_dir / f".{cache_key}.{uuid.uuid4().hex}.tmp"
        try:
            tmp.write_text(
                json.dumps(clean_result, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )
            tmp.replace(cache_file)
        finally:
            tmp.unlink(missing_ok=True)
        return clean_result

    def _inspect_visual_sample(
        self,
        *,
        display_name: str,
        sample_path: Path | None,
        is_pdf: bool,
        parsed_meta: Mapping[str, Any],
        effective_mode: str | None,
        model_allowed: bool,
    ) -> dict[str, Any]:
        width = parsed_meta.get("width")
        height = parsed_meta.get("height")
        fmt = parsed_meta.get("format") or ("PDF" if is_pdf else Path(display_name).suffix.lstrip(".").upper())
        color_mode = parsed_meta.get("mode") or parsed_meta.get("color_mode")
        recommended_scan_profile = str(
            parsed_meta.get("recommended_scan_profile")
            or parsed_meta.get("recommended_profile")
            or "office_scan"
        )
        noise_sigma: float | None = parsed_meta.get("estimated_noise_sigma")
        brightness: float | None = parsed_meta.get("brightness")
        contrast: float | None = parsed_meta.get("contrast")
        page_count: int | None = parsed_meta.get("page_count")

        needs_image_stats = not is_pdf and (
            width is None
            or height is None
            or noise_sigma is None
            or "recommended_scan_profile" not in parsed_meta
        )
        if needs_image_stats and sample_path is not None and sample_path.is_file():
            child_stats = _analyze_sample_in_sandboxed_child(sample_path, kind="image")
            if child_stats:
                width = child_stats.get("width", width)
                height = child_stats.get("height", height)
                color_mode = child_stats.get("color_mode", color_mode)
                noise_sigma = child_stats.get("estimated_noise_sigma", noise_sigma)
                brightness = child_stats.get("brightness", brightness)
                contrast = child_stats.get("contrast", contrast)
                recommended_scan_profile = str(
                    child_stats.get("recommended_profile") or recommended_scan_profile
                )
        elif is_pdf and page_count is None and sample_path is not None and sample_path.is_file():
            child_pdf = _analyze_sample_in_sandboxed_child(sample_path, kind="pdf")
            if isinstance(child_pdf.get("page_count"), int):
                page_count = child_pdf["page_count"]

        local_visual_cues: dict[str, Any] = {
            "stamps": False,
            "handwriting": False,
            "skew": "unknown",
            "blur": (
                "high"
                if (noise_sigma is not None and noise_sigma >= 10.0)
                else ("low" if noise_sigma is not None else "unknown")
            ),
            "recommended_scan_profile": recommended_scan_profile,
        }
        base: dict[str, Any] = {
            "sample_name": display_name,
            "media_type": "pdf" if is_pdf else "image",
            "format": str(fmt),
            "width": width,
            "height": height,
            "color_mode": color_mode,
            "page_count": page_count,
            "estimated_noise_sigma": noise_sigma,
            "brightness": brightness,
            "contrast": contrast,
            "recommended_scan_profile": recommended_scan_profile,
            "layout_regions": [],
            "field_labels": [],
            "table_columns": [],
            "language": "unknown",
            "script": "unknown",
            "currency": None,
            "visual_cues": local_visual_cues,
            "redacted_field_examples": {},
            "personal_data_mode": effective_mode or "unset",
            "pii_redacted": True,
        }

        if not model_allowed:
            base.update(
                {
                    "inspection_mode": "metadata_only",
                    "model_inspection_gated": True,
                    "model_used": None,
                    "gate_reason": (
                        f"External model inspection is disabled when personal_data_mode="
                        f"{effective_mode or 'unset'!r}; returning local metadata-only structural summary."
                    ),
                }
            )
            return base

        # Model-backed structural inspection (only when personal_data_mode permits).
        chosen_model = resolve_vision_model()
        logger.info(
            "inspect_sample: invoking vision model=%s for sample=%s (personal_data_mode=%s)",
            chosen_model,
            display_name,
            effective_mode,
        )
        image_bytes: bytes | None = None
        mime = "image/png"
        if not is_pdf and sample_path is not None and sample_path.is_file():
            image_bytes = sample_path.read_bytes()
            mime = (
                "image/jpeg"
                if sample_path.suffix.lower() in (".jpg", ".jpeg")
                else "image/png"
            )
        elif is_pdf and sample_path is not None and sample_path.is_file():
            # Best-effort sandboxed page-1 rasterization; never decode untrusted PDFs in control process.
            child_raster = _analyze_sample_in_sandboxed_child(
                sample_path, kind="pdf_raster"
            )
            raw_b64 = child_raster.get("png_b64")
            if isinstance(raw_b64, str) and raw_b64:
                try:
                    image_bytes = base64.b64decode(raw_b64)
                except ValueError:
                    image_bytes = None

        if image_bytes is None:
            base.update(
                {
                    "inspection_mode": "local_metadata_fallback",
                    "model_inspection_gated": False,
                    "model_used": None,
                    "fallback_reason": "no raster image bytes available for vision inspection",
                }
            )
            return base

        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = [
            {"role": "system", "content": _IMAGE_INSPECT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Describe the structural layout of sample '{display_name}' "
                            "(layout regions, field labels, table columns, language, script, "
                            "currency, stamps/handwriting/skew/blur cues). Redact all values as <redacted:type>."
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            },
        ]
        response = vision_chat(
            messages,
            model=chosen_model,
            evaluator=self.vision_evaluator,
        )
        if isinstance(response, Unmeasured):
            base.update(
                {
                    "inspection_mode": "local_metadata_fallback",
                    "model_inspection_gated": False,
                    "model_used": None,
                    "fallback_reason": response.reason,
                }
            )
            return base

        merged_cues = dict(local_visual_cues)
        if isinstance(response.get("visual_cues"), Mapping):
            merged_cues.update(
                {str(k): v for k, v in response["visual_cues"].items()}
            )
        base.update(
            {
                "inspection_mode": "vision_model",
                "model_inspection_gated": False,
                "model_used": chosen_model,
                "layout_regions": [
                    _redact_pii_text(str(item))
                    for item in (response.get("layout_regions") or [])
                    if str(item).strip()
                ],
                "field_labels": [
                    _redact_pii_text(str(item))
                    for item in (response.get("field_labels") or [])
                    if str(item).strip()
                ],
                "table_columns": [
                    _redact_pii_text(str(item))
                    for item in (response.get("table_columns") or [])
                    if str(item).strip()
                ],
                "language": _redact_pii_text(str(response.get("language") or "unknown")),
                "script": _redact_pii_text(str(response.get("script") or "unknown")),
                "currency": (
                    _redact_pii_text(str(response["currency"]))
                    if response.get("currency") is not None
                    else None
                ),
                "visual_cues": _redact_pii_structure(merged_cues),
                "redacted_field_examples": _sanitize_redacted_examples(
                    response.get("redacted_field_examples")
                    or response.get("example_value_types")
                ),
            }
        )
        return base

    def _inspect_audio_sample(
        self,
        *,
        display_name: str,
        sample_path: Path | None,
        parsed_meta: Mapping[str, Any],
        effective_mode: str | None,
        model_allowed: bool,
        include_transcript: bool,
    ) -> dict[str, Any]:
        sample_rate = parsed_meta.get("sample_rate")
        channels = parsed_meta.get("channels")
        duration_seconds = parsed_meta.get("duration_seconds")
        rms_dbfs: float | None = parsed_meta.get("rms_dbfs")
        estimated_snr_db: float | None = parsed_meta.get("estimated_snr_db")
        noise_class = str(parsed_meta.get("noise_class") or "unknown")

        if (
            sample_path is not None
            and sample_path.is_file()
            and sample_path.suffix.lower() in (".wav", ".wave")
        ):
            child_audio = _analyze_sample_in_sandboxed_child(
                sample_path, kind="audio_wav"
            )
            if child_audio:
                sample_rate = child_audio.get("sample_rate", sample_rate)
                duration_seconds = child_audio.get("duration_s", duration_seconds)
                rms_dbfs = child_audio.get("rms_dbfs", rms_dbfs)
                estimated_snr_db = child_audio.get("estimated_snr_db", estimated_snr_db)
                noise_class = str(
                    child_audio.get("recommended_profile") or noise_class
                )
                if channels is None:
                    channels = child_audio.get("channels", 1)

        base: dict[str, Any] = {
            "sample_name": display_name,
            "media_type": "audio",
            "format": str(
                parsed_meta.get("format") or Path(display_name).suffix.lstrip(".").upper()
            ),
            "duration_seconds": duration_seconds,
            "sample_rate": sample_rate,
            "channels": channels,
            "rms_dbfs": rms_dbfs,
            "estimated_snr_db": estimated_snr_db,
            "noise_class": noise_class,
            "recommended_acoustic_profile": noise_class if noise_class != "unknown" else "office",
            "language": "unknown",
            "redacted_transcript": None,
            "personal_data_mode": effective_mode or "unset",
            "pii_redacted": True,
        }

        if not model_allowed:
            base.update(
                {
                    "inspection_mode": "metadata_only",
                    "model_inspection_gated": True,
                    "model_used": None,
                    "gate_reason": (
                        f"External model inspection is disabled when personal_data_mode="
                        f"{effective_mode or 'unset'!r}; returning local acoustic metadata only."
                    ),
                }
            )
            return base

        if not include_transcript:
            base.update(
                {
                    "inspection_mode": "local_acoustic_metadata",
                    "model_inspection_gated": False,
                    "model_used": None,
                }
            )
            return base

        if sample_path is None or not sample_path.is_file():
            base.update(
                {
                    "inspection_mode": "local_metadata_fallback",
                    "model_inspection_gated": False,
                    "model_used": None,
                    "fallback_reason": "audio sample file not available for model transcription",
                }
            )
            return base

        raw_fmt = sample_path.suffix.lstrip(".").lower() or "wav"
        audio_fmt = "wav" if raw_fmt == "wave" else raw_fmt
        audio_bytes: bytes | None = None
        if audio_fmt in _SUPPORTED_INPUT_AUDIO_FORMATS:
            audio_bytes = sample_path.read_bytes()
        else:
            transcoded = _transcode_audio_to_wav_in_sandbox(sample_path)
            if transcoded is not None:
                audio_bytes = transcoded
                audio_fmt = "wav"
            else:
                base.update(
                    {
                        "inspection_mode": "local_metadata_fallback",
                        "model_inspection_gated": False,
                        "model_used": None,
                        "fallback_reason": (
                            f"audio format {raw_fmt!r} is not supported by input_audio "
                            "(supported: wav, mp3) and could not be transcoded"
                        ),
                    }
                )
                return base

        chosen_model = resolve_vision_model()
        logger.info(
            "inspect_sample: invoking audio model=%s for sample=%s (personal_data_mode=%s)",
            chosen_model,
            display_name,
            effective_mode,
        )
        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
        messages = [
            {"role": "system", "content": _AUDIO_TRANSCRIPT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"Identify language and produce a PII-redacted transcript for sample '{display_name}'."
                        ),
                    },
                    {
                        "type": "input_audio",
                        "input_audio": {"data": audio_b64, "format": audio_fmt},
                    },
                ],
            },
        ]
        response = vision_chat(
            messages,
            model=chosen_model,
            evaluator=self.vision_evaluator,
        )
        if isinstance(response, Unmeasured):
            base.update(
                {
                    "inspection_mode": "local_metadata_fallback",
                    "model_inspection_gated": False,
                    "model_used": None,
                    "fallback_reason": response.reason,
                }
            )
            return base

        raw_transcript = response.get("redacted_transcript") or response.get("transcript")
        base.update(
            {
                "inspection_mode": "asr_model",
                "model_inspection_gated": False,
                "model_used": chosen_model,
                "language": _redact_pii_text(str(response.get("language") or "unknown")),
                "redacted_transcript": (
                    _redact_pii_text(str(raw_transcript))
                    if isinstance(raw_transcript, str) and raw_transcript.strip()
                    else None
                ),
            }
        )
        return base

    async def inspect_sample(self, args: dict[str, Any]) -> dict[str, Any]:
        design = self.design()
        if design.modality not in SYNTHETIC_MODALITIES:
            return _err(
                f"inspect_sample is only available for synthetic modalities "
                f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {design.modality!r}."
            )
        name = str(args.get("name") or "").strip()
        if not name:
            return _err("inspect_sample requires a non-empty 'name'.")
        include_transcript = bool(args.get("include_transcript", False))
        try:
            payload = await asyncio.to_thread(
                self._inspect_sample_sync,
                design,
                name=name,
                include_transcript=include_transcript,
            )
        except ValueError as exc:
            return _err(str(exc))
        return _ok(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))

    async def configure_materialization(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        design = self.design()
        if design.modality not in SYNTHETIC_MODALITIES:
            return _err(
                f"configure_materialization is only available for synthetic modalities "
                f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {design.modality!r}."
            )
        explicit_samples: list[Path] | None = None
        if self.documents_dir is not None and self.documents_dir.is_dir():
            explicit_samples = [
                p
                for p in sorted(self.documents_dir.iterdir())
                if p.is_file() and not p.is_symlink()
            ]
        try:
            payload = await asyncio.to_thread(
                configure_materialization_workspace,
                self.workspace,
                design_name=design.name,
                modality=design.modality,
                args=args,
                samples=explicit_samples,
            )
        except ValueError as exc:
            return _err(f"Materialization config rejected: {exc}")
        if design.stage == "world":
            save_design(self.workspace, design.model_copy(update={"stage": "suite"}))
            self.refresh_contract()
            self.reopen = True
            payload["stage"] = "suite"
        else:
            payload["stage"] = design.stage
        return _ok(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))

    async def materialize_scenario(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        design = self.design()
        if design.modality not in SYNTHETIC_MODALITIES:
            return _err(
                f"materialize_scenario is only available for synthetic modalities "
                f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {design.modality!r}."
            )
        try:
            payload, is_error = await asyncio.to_thread(
                materialize_scenario_in_workspace,
                self.workspace,
                design_name=design.name,
                modality=design.modality,
                args=args,
            )
        except ValueError as exc:
            return _err(f"Scenario materialization rejected: {exc}")
        if not is_error and design.stage == "world":
            save_design(self.workspace, design.model_copy(update={"stage": "suite"}))
            self.refresh_contract()
            self.reopen = True
        body = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        return _err(body) if is_error else _ok(body)

    async def materialize_batch(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        design = self.design()
        if design.modality not in SYNTHETIC_MODALITIES:
            return _err(
                f"materialize_batch is only available for synthetic modalities "
                f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {design.modality!r}."
            )
        try:
            payload, is_error = await asyncio.to_thread(
                materialize_batch_in_workspace,
                self.workspace,
                design_name=design.name,
                modality=design.modality,
                args=args,
            )
        except ValueError as exc:
            return _err(f"Batch materialization rejected: {exc}")
        if payload.get("succeeded_count", 0) > 0 and design.stage == "world":
            save_design(self.workspace, design.model_copy(update={"stage": "suite"}))
            self.refresh_contract()
            self.reopen = True
        body = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        return _err(body) if is_error else _ok(body)

    async def preview_materialization(self, args: dict[str, Any]) -> dict[str, Any]:
        if refused := self._unapproved():
            return _err(refused)
        design = self.design()
        if design.modality not in SYNTHETIC_MODALITIES:
            return _err(
                f"preview_materialization is only available for synthetic modalities "
                f"({', '.join(sorted(SYNTHETIC_MODALITIES))}), not {design.modality!r}."
            )
        try:
            payload, is_error = await asyncio.to_thread(
                preview_materialization_in_workspace,
                self.workspace,
                modality=design.modality,
                args=args,
            )
        except ValueError as exc:
            return _err(f"Preview materialization rejected: {exc}")
        body = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        return _err(body) if is_error else _ok(body)

    def guard_world(self, server: ToolServer, left_out: frozenset[str]) -> ToolServer:
        """The world server for a design: without `left_out`, refusing to build before approval,
        writing the world back after every change, and opening the scenario tools on save."""
        building = {"create_schema", "seed", "change_data", "run_tool"}
        drafted = {"declare_sequence", "drop_sequence", "add_world_check"}

        def guarded(spec: Any) -> Any:
            handler = spec.handler

            async def run(args: dict[str, Any]) -> dict[str, Any]:
                if spec.name in building | drafted | {"save_world"} and (
                    refused := self._unapproved()
                ):
                    return _err(refused)
                if (
                    spec.name in {"create_schema", "change_data"}
                    and _POLICY_TABLE_NAMED.search(str(args.get("sql") or ""))
                ) or (
                    spec.name == "seed"
                    and str(args.get("table") or "").lower() == POLICY_TABLE
                ):
                    return _err(_OWN_POLICY_TABLE)
                result = await handler(args)
                if result.get("is_error"):
                    return result
                if spec.name in building | drafted:
                    self.snapshot()
                if spec.name == "save_world":
                    design = self.design()
                    save_design(
                        self.workspace, design.model_copy(update={"stage": "suite"})
                    )
                    self.refresh_contract()
                    self.reopen = True
                return result

            return type(spec)(
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_schema,
                handler=_safe(run),
            )

        return tool_server(
            name=server.name,
            version=server.version,
            tools=[guarded(spec) for spec in server.tools if spec.name not in left_out],
        )

    def server(self) -> ToolServer:
        parameters = {
            "type": "object",
            "description": "JSON Schema of the arguments: type object, properties, required",
        }
        definition = {
            "name": str,
            "description": str,
            "parameters": parameters,
            "mutates_state": bool,
            "returns": {
                "type": "object",
                "description": "JSON Schema of what it returns",
            },
            "handler": str,
            "sample_arguments": {
                "type": "object",
                "description": "arguments the tool accepts and acts on in the world as it stands",
            },
        }
        rule = {
            "id": str,
            "text": str,
            "rule_class": {
                "type": "string",
                "enum": [one.value for one in RuleClass],
            },
            "parameters": {
                "type": "object",
                "description": "configurable_environment_policy only: {name: {type, default, allowed}}",
            },
            "graded_by": {
                "type": "array",
                "items": {"type": "string"},
                "description": "agent_policy only: the sub-goals that grade it",
            },
        }
        mutation_op_schema = {
            "type": "object",
            "description": (
                "Mutation operator object. MUST use key 'op' (NOT 'name'), e.g. "
                "{'op': 'diagonal_stamp', 'text': 'VOID'} or {'op': 'handwritten_overwrite', "
                "'target_field': 'grand_total', 'corrected_text': '12500.00'}."
            ),
            "properties": {
                "op": {
                    "type": "string",
                    "description": "Required mutation operator name from mutation_catalog (use 'op', NOT 'name').",
                },
            },
            "required": ["op"],
        }
        materialization_directive_schema = {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": ["document", "utterance", "dialogue", "visual", "procedural_task"],
                },
                "spec": {
                    "type": "object",
                    "description": (
                        "Typed materialization spec. "
                        "For 'document': use 'family' ('invoice'|'receipt'|'table'|'kyc_form'|"
                        "'bank_statement'|'article'|'latex_sheet'|'indic_letter'|'lab_report'), "
                        "optional 'template_variant' (e.g. 'invoice_gst_tally', 'invoice_gst_zoho', 'invoice_gst_sap_b1'), "
                        "'page_count', 'n_items', 'inter_state', 'state_codes', "
                        "'perturb_profile' ('clean'|'office_scan'|'phone_photo'|'fax'|'thermal_faded'|"
                        "'phone_desk_photo'|'phone_flash_photo'|'whatsapp_forward'|'office_flatbed_scan'|"
                        "'fax_halftone'|'screen_capture_moire'|'thermal_worn'), and 'mutations' with 'op' "
                        "(require explicit 'text' on diagonal_stamp or use verified_stamp/approved_stamp; "
                        "require 'target_field' on handwritten_overwrite). "
                        "For 'utterance' or 'dialogue': use 'domain' ('clinic_intake'|'pharmacy_refill'|"
                        "'banking_ivr'|'logistics'|'hinglish_support'), 'mode' ('utterance'|'dialogue'), "
                        "'speakers', 'turns'/'n_turns', 'hard_content_category', 'include_barge_in', "
                        "'tts_backend' ('auto'|'cartesia'|'vertex'|'gemini'), 'acoustic_profile', and "
                        "'mutations' with 'op' (incl. 'agc', 'room_rir', 'doppler_passby'). "
                        "For 'visual': use 'domain' ('charts'|'dashboard'|'ui'|'design_briefs'|"
                        "'watercolour_briefs'|'custom_html'), 'panels' (6 for 1440x900 2x3 dashboard), "
                        "'skin' ('admin_console'|'billing'|'settings'|'checkout'|'analytics'|'cloud_console'|"
                        "'payments_dashboard'|'issue_tracker'|'crm'|'metrics'), 'viewport' ('desktop'|'mobile'), "
                        "'target_label', 'overlays' (['dialog','toast','dropdown']), 'disabled_lookalike', "
                        "'task_type'/'ui_task_types' (incl. 'grounding' for bbox_grounding.v1), and 'visual_mutations' with 'op'. "
                        "For 'procedural_task': use 'domain' ('portsim'|'airops'|'wordle'|'cards'|"
                        "'card_arithmetic'|'sqlfix'), 'difficulty_tier', and 'parameters'."
                    ),
                    "properties": {
                        "family": {
                            "type": "string",
                            "description": (
                                "Document family (for type='document'): 'invoice', 'receipt', "
                                "'table', 'kyc_form', 'bank_statement', 'article', 'latex_sheet', "
                                "'indic_letter', or 'lab_report'."
                            ),
                        },
                        "template_variant": {
                            "type": "string",
                            "description": (
                                "Optional document template variant (e.g. 'invoice_gst_tally', "
                                "'invoice_gst_zoho', 'invoice_gst_sap_b1')."
                            ),
                        },
                        "domain": {
                            "type": "string",
                            "description": (
                                "Domain for utterance/visual/procedural_task specs (do NOT put "
                                "document template variants here; use 'family' + 'template_variant' "
                                "for type='document')."
                            ),
                        },
                        "perturb_profile": {
                            "type": "string",
                            "description": (
                                "Document capture/scan profile (use 'perturb_profile', NOT "
                                "'scan_profile'): 'clean', 'office_scan', 'phone_photo', 'fax', "
                                "'thermal_faded', 'phone_desk_photo', 'phone_flash_photo', "
                                "'whatsapp_forward', 'office_flatbed_scan', 'fax_halftone', "
                                "'screen_capture_moire', or 'thermal_worn'."
                            ),
                        },
                        "acoustic_profile": {
                            "type": "string",
                            "description": (
                                "Speech acoustic profile (for type='utterance'): 'clean', 'studio', "
                                "'office', 'noisy_street', 'telephony_8k', 'call_center', or "
                                "'whisper_low_snr'."
                            ),
                        },
                        "mutations": {
                            "type": "array",
                            "items": mutation_op_schema,
                            "description": "Composable mutations; each object MUST specify 'op' (NOT 'name').",
                        },
                        "visual_mutations": {
                            "type": "array",
                            "items": mutation_op_schema,
                            "description": "Visual mutations for type='visual'; each object MUST specify 'op' (NOT 'name').",
                        },
                        "prompt": {
                            "type": "string",
                            "description": (
                                "Optional scenario-specific task prompt sent to the agent (prefer "
                                "setting top-level `prompt` on the scenario item)."
                            ),
                        },
                    },
                },
            },
            "required": ["type", "spec"],
        }
        brief_field_schema = {
            "type": "string",
            "description": (
                "Write `brief` as a concise 1–2 sentence description of the edge case being "
                "tested — NEVER prefix it with 'Held-out evaluation...' or 'Test split...' "
                "(the UI already displays the Held out split badge)."
            ),
        }
        prompt_field_schema = {
            "type": "string",
            "description": (
                "Unique, domain-authentic, scenario-specific verbatim task prompt sent to the "
                "agent (strongly recommended on every scenario). Vary operational framing, role, "
                "and triage/reconciliation/extraction instructions across the suite — NEVER repeat "
                "one identical boilerplate sentence across scenarios. Forwarded into "
                "`materialization.spec.prompt` unless `spec.prompt` is already explicitly set."
            ),
        }
        passes_when_field_schema = {
            "type": "string",
            "description": (
                "Concise, testable pass condition shown in the Scenarios table 'Passes when' "
                "column (alias: `tests`), e.g. 'Extracts all visible GST fields accurately and "
                "reports null for the torn grand_total'. MUST be distinct from `brief` and MUST "
                "NOT leak held-out `test`-split ground truth values."
            ),
        }
        sub_goals_field_schema = {
            "type": "array",
            "description": (
                "List of 2–4 sub-goal names (e.g. 'field:grand_total') or objects "
                "({name, what, check?, judged?, subject?}). When providing subject on a SubGoal, "
                "use enum value 'task' (or 'worker:<id>' only for a declared worker)."
            ),
            "items": {
                "anyOf": [
                    {"type": "string"},
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "what": {"type": "string"},
                            "check": {"type": "string"},
                            "judged": {"type": "string"},
                            "subject": {
                                "type": "string",
                                "enum": ["task"],
                                "description": "SubGoal subject enum: 'task'.",
                            },
                        },
                        "required": ["name"],
                    },
                ]
            },
        }
        scenario_item_schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "scenario_key": {"type": "string"},
                "brief": brief_field_schema,
                "prompt": prompt_field_schema,
                "passes_when": passes_when_field_schema,
                "use_case": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "split": {"type": "string", "enum": ["train", "test"]},
                "must_pass": {"type": "boolean"},
                "persona": {"type": "object"},
                "sub_goals": sub_goals_field_schema,
                "materialization": materialization_directive_schema,
                "scenario_facts": {"type": "object"},
                "world_bindings": {"type": "object"},
                "seed": {"type": "integer"},
            },
            "required": ["name", "brief", "use_case", "materialization"],
        }
        tools_list = [
                tool(
                    "propose_design",
                    "Ask the person to approve the design before anything is built: a one-line "
                    "description, a summary (who the agent serves and over which channel, each "
                    "tool and what it changes, the rules, the data, what failure looks like) and "
                    "the use cases every scenario belongs to. List the proposed records (tables, not real personal data), "
                    "tools, rules and people (roles, not names), one readable line per item. Use empty lists "
                    "where none are needed. When directly proposing an approved public document rule, keep its wording so its source page can be linked. Never copy private content. List unsupported external integrations in dependencies so the person can choose to simulate or omit each. Set modality (chat, voice, ocr_document, speech_asr, multimodal_vqa, or procedural_sim) with modality_reason when the cues settle it; leave it out when not. Waits for their answer.",
                    schema(
                        {
                            "one_liner": str,
                            "summary": str,
                            "modality": {"type": "string", "enum": list(get_args(Modality))},
                            "modality_reason": str,
                            **{
                                key: {"type": "array", "items": {"type": "string"}}
                                for key in (
                                    "use_cases",
                                    "records",
                                    "tools",
                                    "rules",
                                    "people",
                                    "dependencies",
                                )
                            },
                        },
                        ["one_liner", "summary", "use_cases"],
                    ),
                )(_safe(self.propose_design)),
                tool(
                    "define_tool",
                    "Add one of the environment's tools: its definition and its handler, "
                    "`handle(args, db)` against the world's database (`db.query`, `db.one`, "
                    "`db.execute` with `?` placeholders), raising ToolError(message) to refuse. "
                    "It is called with sample_arguments on a copy of the world before it is "
                    "kept: the call must succeed, change the world exactly when mutates_state "
                    "says so, refuse a missing required argument, and respond to every argument.",
                    schema(definition, list(definition)),
                )(_safe(self.define_tool)),
                tool(
                    "change_tool",
                    "Replace an existing tool's definition and handler, with the same checks as "
                    "define_tool.",
                    schema(definition, list(definition)),
                )(_safe(self.change_tool)),
                tool(
                    "drop_tool",
                    "Remove a tool: its definition, handler and contract entry.",
                    schema({"name": str}, ["name"]),
                )(_safe(self.drop_tool)),
                tool(
                    "add_policy_rule",
                    "Add one of the environment's rules to policy.json. system_invariant: the "
                    "world enforces it. configurable_environment_policy: the world enforces it "
                    "with parameters the handlers read from environment_policy. agent_policy: the "
                    "agent must follow it, and a sub-goal grades it (graded_by).",
                    schema(rule, ["id", "text", "rule_class"]),
                )(_safe(self.add_policy_rule)),
                tool(
                    "change_policy_rule",
                    "Change a rule's text, parameters or the sub-goals that grade it.",
                    schema(rule, ["id"]),
                )(_safe(self.change_policy_rule)),
                tool(
                    "drop_policy_rule",
                    "Remove a rule.",
                    schema({"id": str}, ["id"]),
                )(_safe(self.drop_policy_rule)),
                tool(
                    "write_attached_file",
                    f"Write a text file of the environment's own under {ATTACHED}/<folder>/ (a "
                    "guide, a policy, a price list): what an attached filesystem server lets the "
                    "agent read. Markdown, text, CSV or JSON.",
                    schema({"path": str, "text": str}, ["path", "text"]),
                )(_safe(self.write_attached_file)),
                tool(
                    "attach_server",
                    "Attach an MCP server from the registry to every world: `sql` (tool `query`, "
                    "read-only SQL over the `tables` you list) or `filesystem` (read-only tools "
                    f"over a `directory` under {ATTACHED}/). The agent calls its tools as "
                    "<id>__<tool>. The server is started against the world before it is kept; "
                    "an id already attached is replaced.",
                    schema(
                        {
                            "id": str,
                            "server": {"type": "string", "enum": ["sql", "filesystem"]},
                            "tools": {"type": "array", "items": {"type": "string"}},
                            "tables": {"type": "array", "items": {"type": "string"}},
                            "directory": str,
                        },
                        ["id", "server", "tools"],
                    ),
                )(_safe(self.attach_server)),
                tool(
                    "detach_server",
                    "Remove an attached MCP server from the environment, with the folder under "
                    "attached/ it reads. A customization drops what no longer fits this way.",
                    schema({"id": str}, ["id"]),
                )(_safe(self.detach_server)),
                tool(
                    "check_design",
                    "Run every sealing gate on a copy, PostgreSQL proofs included, and say what "
                    "would refuse it. Changes nothing.",
                    schema({}, []),
                )(_safe(self.check_design)),
                tool(
                    "finish_design",
                    "Seal the environment and its suite. Refused until every gate passes.",
                    schema({}, []),
                )(_safe(self.finish_design)),
                tool(
                    "stop_design",
                    "Stop: the design cannot be finished. Say why.",
                    schema({"reason": str}, ["reason"]),
                )(_safe(self.stop_design)),
        ]
        if self.design().modality in SYNTHETIC_MODALITIES:
            tools_list.extend(
                [
                    tool(
                        "inspect_sample",
                        "Inspect an uploaded sample image, PDF, or audio file and return a "
                        "PII-redacted structural description (layout regions, field labels, "
                        "table columns, language/script/currency, visual cues, or audio "
                        "duration/sample_rate/channels/SNR/noise class) without raw customer PII "
                        "values or sample file paths. Model-backed inspection is gated on "
                        "personal_data_mode and cached in documents-text/ (INV-1).",
                        schema(
                            {
                                "name": str,
                                "include_transcript": bool,
                            },
                            ["name"],
                        ),
                    )(_safe(self.inspect_sample)),
                    tool(
                        "configure_materialization",
                        "Configure the deterministic materialization backend for ocr_document, "
                        "speech_asr, multimodal_vqa, or procedural_sim. Writes materialization_config.json, "
                        "prefills scan/acoustic profiles and target_sample_rate from uploaded samples "
                        "when omitted, advances the workspace to suite stage, and returns the composable "
                        "mutation catalog plus an annotated HTML data-gt skeleton for custom layouts.",
                        schema(
                            {
                                "domain": str,
                                "families": {"type": "array", "items": {"type": "string"}},
                                "languages": {"type": "array", "items": {"type": "string"}},
                                "voices": {"type": "array", "items": {"type": "string"}},
                                "tts_backend": str,
                                "allow_training_with_cloud_tts": bool,
                                "allow_shared_prompt": bool,
                                "solver": str,
                                "default_scan_profile": str,
                                "default_acoustic_profile": str,
                                "target_sample_rate": int,
                                "default_difficulty": str,
                                "field_schema": {"type": "object"},
                                "mutations": {"type": "array", "items": {"type": "string"}},
                                "world_bindings": {"type": "object"},
                                "extra": {"type": "object"},
                            },
                            ["domain"],
                        ),
                    )(_safe(self.configure_materialization)),
                    tool(
                        "materialize_scenario",
                        "Materialize one named edge-case scenario via fi.alk.synth.materialize, "
                        "enforcing quality gates and INV-1/INV-2/INV-3. Writes media, canonical "
                        "scenario.json, and sealed ground_truth.json into scenarios/<key>/ and "
                        "returns a clean summary (never returning raw GT on test split).",
                        schema(
                            {
                                "name": str,
                                "scenario_key": str,
                                "brief": brief_field_schema,
                                "prompt": prompt_field_schema,
                                "passes_when": passes_when_field_schema,
                                "use_case": str,
                                "tags": {"type": "array", "items": {"type": "string"}},
                                "split": {"type": "string", "enum": ["train", "test"]},
                                "must_pass": bool,
                                "persona": {"type": "object"},
                                "sub_goals": sub_goals_field_schema,
                                "materialization": materialization_directive_schema,
                                "scenario_facts": {"type": "object"},
                                "world_bindings": {"type": "object"},
                                "allow_shared_prompt": bool,
                                "seed": int,
                            },
                            ["name", "brief", "use_case", "materialization"],
                        ),
                    )(_safe(self.materialize_scenario)),
                    tool(
                        "materialize_batch",
                        "Materialize a batch of planned named edge-case scenarios in one pooled "
                        "backend call (minimizing Chromium latency). Enforces quality gates and "
                        "INV-1/INV-2/INV-3 for every scenario.",
                        schema(
                            {
                                "scenarios": {
                                    "type": "array",
                                    "items": scenario_item_schema,
                                    "minItems": 1,
                                },
                                "base_seed": int,
                                "allow_shared_prompt": bool,
                            },
                            ["scenarios"],
                        ),
                    )(_safe(self.materialize_batch)),
                    tool(
                        "preview_materialization",
                        "Render a quick preview of a single materialization directive into .previews/ "
                        "for iteration without registering a scenario in the suite.",
                        schema(
                            {
                                "materialization": materialization_directive_schema,
                                "seed": int,
                            },
                            ["materialization"],
                        ),
                    )(_safe(self.preview_materialization)),
                ]
            )
        return tool_server(
            name=DESIGN_SERVER,
            tools=tools_list,
        )
