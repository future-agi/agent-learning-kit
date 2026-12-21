"""Watercolour subject catalog (60 train / 12 eval), prompt template, task minting, and grading.

All subjects, task metadata, and grading orchestration in this module are original
Future AGI code licensed under Apache-2.0.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fi.alk.harness.terminal_verdict import Decision, Status, scored_decision

from .gate import run_gate
from .judges import AestheticJudge, JudgeScore, RubricMockJudge
from .render import SketchRendererLike
from .scoring import compute_watercolour_score

DEFAULT_STEP_BUDGET = 4
WATERCOLOUR_VERIFIER_ID = "watercolour_aesthetic.v1"

DEFAULT_COMPOSITION_GUIDANCE = (
    "Paint the subject centred with generous breathing room on pale cream or off-white "
    "paper, using layered translucent washes and organic edges. Do not fill the canvas "
    "edge to edge on a dark ground.\n\n"
    "Practical paint-handling targets:\n"
    "- Build the main form from layered overlapping washes (two or three passes per major "
    "lobe or silhouette, 15 to 30 filled shapes total) rather than tiny disconnected marks.\n"
    "- Span roughly 360 to 460 units across the central frame so the subject carries weight.\n"
    "- Keep brush.fill opacity between 150 and 230 with brush.fillBleed between 0.2 and 0.3 "
    "so pigment settles cleanly on the paper."
)

DEFAULT_JUDGE_CRITERIA = (
    "Prefer soft pigment bleeds, layered translucent washes that show through each other, "
    "varied edge softness where edges dissolve rather than stop, and deliberate composition. "
    "Muddy opaque blobs, uniform scribbles, hard flat edges and near-empty canvases are worse."
)

_SYSTEM_PROMPT_TEMPLATE = """You paint watercolours by writing a p5.js 2.x sketch that uses the p5.brush library, available as the global `brush`.

Use this exact skeleton:

  async function setup() {
    createCanvas(600, 600, WEBGL);
    brush.scaleBrushes(3);
    angleMode(DEGREES);
    noLoop();
  }

  function draw() {
    translate(-width / 2, -height / 2);
    background(hex);
    // painting goes here
  }

Angles are in degrees, and after translate(-width / 2, -height / 2) the canvas runs from 0 to 600 on both axes with (0, 0) at the top left and (300, 300) at the centre. Keep every painted coordinate inside 0 to 600; colours are hex strings like "#e08a72".

%%COMPOSITION%%

Use only these ten p5.brush methods (never call bare p5 drawing primitives such as ellipse, rect, vertex, or beginShape, and never call text or external loaders):
  brush.scaleBrushes(factor)
  brush.noStroke()
  brush.fill(colorHex, opacity)
  brush.noFill()
  brush.fillBleed(amount)
  brush.fillTexture(amount, borderIntensity)
  brush.beginShape(curvature)
  brush.vertex(x, y)
  brush.endShape(true)
  brush.circle(x, y, radius, scribble)

colorHex is a string like "#e08a72". opacity runs 0 to 255. amount, curvature, borderIntensity and scribble run 0 to 1.
"""

# 60 original Apache-2.0 training subjects covering botanicals, still life, landscapes, and marine forms.
TRAIN_SUBJECTS: tuple[str, ...] = (
    "a coral hibiscus in morning light",
    "a crimson camellia with glossy leaves",
    "a pale magnolia blossom on a dark twig",
    "a cluster of golden marigolds",
    "a single blue iris unfolding",
    "a nodding crimson poppy",
    "a spray of cherry blossoms",
    "a buttercup meadow stem",
    "a dusty rose peony",
    "a sprig of wild rosemary",
    "two speckled pears on linen",
    "a halved blood orange",
    "three ripe apricots with leaves",
    "a stoneware bowl of cherries",
    "a bunch of concord grapes",
    "a bruised heirloom tomato",
    "a slice of watermelon on paper",
    "two green limes beside a blossom",
    "a cluster of wild blackberries",
    "a cracked walnut and shell",
    "a ceramic teapot with steam",
    "a glass pitcher holding spring branches",
    "a cobalt enamel mug",
    "an antique brass compass",
    "a folded paper boat on ripples",
    "a wicker basket of lemons",
    "a clay amphora in warm shadow",
    "a pair of terracotta pots",
    "a linen-bound sketchbook",
    "a tarnished silver spoon",
    "misty cedar hills at dawn",
    "a stone footbridge over a brook",
    "low tide pools along granite rocks",
    "a lone cypress against an ochre wall",
    "windswept dunes with sea oats",
    "a rain-washed cobblestone alley",
    "tiled mediterranean rooftops at dusk",
    "a quiet canal with moored skiffs",
    "autumn birch trunks by a pond",
    "a timber boathouse in morning fog",
    "distant snow-dusted peaks in violet haze",
    "terraced olive groves under pale sky",
    "a lighthouse silhouette on a headland",
    "weathered salt marsh grasses",
    "a sunlit vineyard slope",
    "a drifting translucent moon jellyfish",
    "a crimson koi turning in clear water",
    "a perched kingfisher on a reed",
    "two barn swallows in flight",
    "a resting monarch butterfly",
    "a curled nautilus shell",
    "a speckled sandpiper by the surf",
    "a dragonfly poised on a cattail",
    "a plump robin on a winter bough",
    "a green tree frog on a wet leaf",
    "three floating water lilies",
    "a frond of woodland maidenhair fern",
    "a cluster of chanterelle mushrooms",
    "a gnarled bonsai pine",
    "a trailing stem of sweet peas",
)

# 12 original Apache-2.0 held-out eval subjects (strictly disjoint from TRAIN_SUBJECTS).
EVAL_SUBJECTS: tuple[str, ...] = (
    "a saffron lotus opening over still water",
    "two bruised damson plums on cream paper",
    "a weathered olive branch heavy with fruit",
    "a single ivory dahlia with shadowed petals",
    "a split ruby pomegranate spilling seeds",
    "a tall sprig of highland lavender",
    "rain-slicked slate rooftops at twilight",
    "a quiet stone harbour under coastal haze",
    "a windswept scots pine bough",
    "three silver eucalyptus leaves",
    "a glazed ceramic bowl of black figs",
    "chalk sea cliffs veiled in sea mist",
)

ALL_SUBJECTS: tuple[str, ...] = TRAIN_SUBJECTS + EVAL_SUBJECTS

_TASK_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class WatercolourTaskSpec:
    """One watercolour painting episode specification."""

    task_id: str
    subject: str
    split: str
    prompt: str
    system_prompt: str
    criteria: str
    step_budget: int = DEFAULT_STEP_BUDGET


def build_system_prompt(composition: str | None = None) -> str:
    """Build the system prompt with the strict 10-method string-free brush allowlist."""
    guidance = (
        composition.strip()
        if composition is not None and composition.strip()
        else DEFAULT_COMPOSITION_GUIDANCE
    )
    return _SYSTEM_PROMPT_TEMPLATE.replace("%%COMPOSITION%%", guidance)


def build_task_prompt(subject: str) -> str:
    """Build the user prompt for one watercolour subject."""
    return f"Paint {subject} in loose watercolour."


def compute_step_budget(*, max_revisions: int = 3) -> int:
    """Compute episode step budget (1 initial submission + ``max_revisions`` revisions)."""
    return max(1, 1 + int(max_revisions))


def _slugify_subject(subject: str) -> str:
    slug = _TASK_SLUG_RE.sub("_", subject.strip().lower()).strip("_")
    return slug or "watercolour_task"


def mint_task(
    subject: str,
    *,
    split: str = "train",
    step_budget: int = DEFAULT_STEP_BUDGET,
    composition: str | None = None,
    criteria: str = DEFAULT_JUDGE_CRITERIA,
) -> WatercolourTaskSpec:
    """Mint one deterministic ``WatercolourTaskSpec`` for ``subject``."""
    norm_split = _normalize_split(split)
    return WatercolourTaskSpec(
        task_id=f"watercolour_{norm_split}_{_slugify_subject(subject)}",
        subject=subject,
        split=norm_split,
        prompt=build_task_prompt(subject),
        system_prompt=build_system_prompt(composition),
        criteria=criteria,
        step_budget=max(1, int(step_budget)),
    )


def _normalize_split(split: str) -> str:
    norm = split.strip().lower()
    if norm in ("train", "rl"):
        return "train"
    if norm in ("test", "eval"):
        return "test"
    raise ValueError(f"Unsupported watercolour split {split!r}; expected 'train' or 'test'/'eval'")


def load_tasks(*, split: str | None = None) -> list[WatercolourTaskSpec]:
    """Load the 60 train and/or 12 eval original Apache-2.0 watercolour tasks."""
    if split is None:
        return [
            *(mint_task(s, split="train") for s in TRAIN_SUBJECTS),
            *(mint_task(s, split="test") for s in EVAL_SUBJECTS),
        ]
    norm = _normalize_split(split)
    subjects = TRAIN_SUBJECTS if norm == "train" else EVAL_SUBJECTS
    return [mint_task(s, split=norm) for s in subjects]


def sample_task(
    *, split: str = "train", seed: int | None = None
) -> WatercolourTaskSpec:
    """Deterministically sample one watercolour task from ``split``."""
    tasks = load_tasks(split=split)
    return random.Random(seed).choice(tasks)


def extract_aesthetic_verdict(decision: Decision) -> Mapping[str, Any] | None:
    """Return the ``aesthetic_verdict`` replay payload stored in ``decision.provenance``."""
    if not isinstance(decision.provenance, Mapping):
        return None
    verdict = decision.provenance.get("aesthetic_verdict")
    return verdict if isinstance(verdict, Mapping) else None


def grade_watercolour_submission(
    response: str,
    *,
    renderer: SketchRendererLike,
    task: WatercolourTaskSpec | None = None,
    judge: AestheticJudge | None = None,
    references: Sequence[bytes] = (),
    render_seed: int = 0,
    quality_score: float | None = None,
    quality_scored: bool = False,
    allow_mock_scoring: bool = False,
) -> Decision:
    """Grade one watercolour submission end-to-end and return a ``Decision`` with ``score``
    and ``aesthetic_verdict`` replay payload.

    INV-1 / P1-3 guarantees:
    - Browser render unavailability (``render_unavailable=True``) returns
      ``Status.ERRORED`` with ``score=None`` (never 0).
    - Static or ``blank_canvas`` gate failure returns ``Status.FAILED`` with ``score=0.0``.
    - Missing real aesthetic judge (``judge=None``, ``HttpVlmJudge`` without
      ``JUDGE_API_KEY`` or with unresolved comparisons, or ``RubricMockJudge`` without
      explicit ``allow_mock_scoring=True``) returns
      ``Decision(status=Status.ERRORED, failure_code="aesthetic_judge_unavailable", score=None)``
      — NEVER renormalizing the 5% length term into a passing score.
    """
    active_judge: AestheticJudge | None = judge
    criteria = task.criteria if task is not None else DEFAULT_JUDGE_CRITERIA
    gate = run_gate(response, renderer, seed=render_seed)
    render_sha256 = (
        hashlib.sha256(gate.render.png).hexdigest() if gate.render is not None else None
    )
    paint_fraction = gate.render.paint_fraction if gate.render is not None else None

    if gate.render_unavailable:
        verdict: dict[str, Any] = {
            "render_sha256": None,
            "admissible": False,
            "violations": list(gate.violations),
            "paint_fraction": None,
            "judge_id": active_judge.judge_id if active_judge is not None else None,
            "judged": False,
            "quality_scored": False,
            "breakdown": None,
        }
        return Decision(
            status=Status.ERRORED,
            failure_code="render_unavailable",
            failure_detail="headless watercolour renderer produced no canvas across attempts",
            score=None,
            provenance={
                "task_id": task.task_id if task is not None else None,
                "split": task.split if task is not None else None,
                "aesthetic_verdict": verdict,
            },
        )

    if not gate.passed:
        source_text = gate.source.source if gate.source is not None else ""
        breakdown = compute_watercolour_score(gate_passed=False, source=source_text)
        verdict = {
            "render_sha256": render_sha256,
            "admissible": False,
            "violations": list(gate.violations),
            "paint_fraction": paint_fraction,
            "judge_id": active_judge.judge_id if active_judge is not None else None,
            "judged": False,
            "quality_scored": False,
            "breakdown": breakdown.to_dict(),
        }
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=WATERCOLOUR_VERIFIER_ID,
            gate=True,
            provenance={
                "task_id": task.task_id if task is not None else None,
                "split": task.split if task is not None else None,
                "aesthetic_verdict": verdict,
            },
        )

    assert gate.render is not None and gate.source is not None
    judge_result: JudgeScore | None = None
    if active_judge is not None:
        judge_result = active_judge.score(gate.render.png, references, criteria)

    is_real_judged = bool(
        judge_result is not None
        and judge_result.judged
        and judge_result.score is not None
    )
    use_mock_scoring = bool(
        not is_real_judged
        and allow_mock_scoring
        and isinstance(active_judge, RubricMockJudge)
        and judge_result is not None
        and judge_result.score is not None
    )

    if not is_real_judged and not use_mock_scoring:
        failure_detail = (
            judge_result.reason
            if judge_result is not None and judge_result.reason
            else "no real aesthetic judge configured"
        )
        verdict = {
            "render_sha256": render_sha256,
            "admissible": True,
            "violations": [],
            "paint_fraction": paint_fraction,
            "judge_id": judge_result.judge_id
            if judge_result is not None
            else (active_judge.judge_id if active_judge is not None else None),
            "judged": False,
            "quality_scored": False,
            "breakdown": None,
        }
        return Decision(
            status=Status.ERRORED,
            failure_code="aesthetic_judge_unavailable",
            failure_detail=failure_detail,
            score=None,
            provenance={
                "task_id": task.task_id if task is not None else None,
                "split": task.split if task is not None else None,
                "aesthetic_verdict": verdict,
            },
        )

    eff_quality_score = quality_score
    eff_quality_scored = bool(quality_scored)
    if (
        eff_quality_score is None
        and judge_result is not None
        and judge_result.quality_scored
        and judge_result.quality_score is not None
    ):
        eff_quality_score = judge_result.quality_score
        eff_quality_scored = True

    breakdown = compute_watercolour_score(
        gate_passed=True,
        source=gate.source.source,
        quality_score=eff_quality_score,
        quality_scored=eff_quality_scored,
        judge_score=judge_result.score if judge_result is not None else None,
        judged=is_real_judged,
        allow_mock_judge=use_mock_scoring,
    )

    verdict = {
        "render_sha256": render_sha256,
        "admissible": True,
        "violations": [],
        "paint_fraction": paint_fraction,
        "judge_id": judge_result.judge_id
        if judge_result is not None
        else (active_judge.judge_id if active_judge is not None else None),
        "judged": breakdown.judged,
        "quality_scored": breakdown.quality_scored,
        "mock_scored": use_mock_scoring,
        "breakdown": breakdown.to_dict(),
    }
    assert breakdown.score is not None
    return scored_decision(
        passed=True,
        score=breakdown.score,
        verifier=WATERCOLOUR_VERIFIER_ID,
        provenance={
            "task_id": task.task_id if task is not None else None,
            "split": task.split if task is not None else None,
            "aesthetic_verdict": verdict,
        },
    )


grade_watercolour_submission.verifier_id = WATERCOLOUR_VERIFIER_ID  # type: ignore[attr-defined]
