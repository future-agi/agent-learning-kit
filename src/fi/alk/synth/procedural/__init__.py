"""On-demand procedural task generators and INV-2 sealers for ALK simulation domains.

Supports:
- **PortSim** (``generate_portsim_tasks``): CP-SAT verified berth planning (lazy ``ortools``).
- **AirOps** (``generate_airops_tasks``): HiGHS verified airline recovery (lazy ``highspy``).
- **Wordle** (``generate_wordle_tasks``): public-domain 5-letter dictionary + greedy calibration.
- **CardArithmetic** (``generate_card_tasks``): exact rational solver verified deals.
- **Unified factory** (``build_procedural_env``): dispatches ``SynthSpec`` and seals bundles.
"""

from __future__ import annotations

from .airops import (
    AIROPS_TIER_PRESETS,
    build_procedural_airops_task,
    generate_airops_tasks,
    greedy_airops_objective,
)
from .cards import CARDS_TIER_TO_LEVELS, generate_card_tasks
from .factory import (
    DIFFICULTY_TIERS,
    PROCEDURAL_SPLIT_RULE,
    SUPPORTED_PROCEDURAL_DOMAINS,
    VALID_DIFFICULTIES,
    ProceduralBatch,
    ProceduralSealResult,
    build_procedural_env,
    count_splits,
    count_tiers,
    derive_seed,
    materialize_task,
    normalize_difficulty,
    plan_procedural_splits,
    plan_tier_sequence,
    validate_count_and_splits,
)
from .portsim import (
    PORTSIM_TIER_PRESETS,
    build_procedural_portsim_task,
    generate_portsim_tasks,
)
from .render import (
    BOARD_HEIGHT,
    BOARD_WIDTH,
    render_airops_board,
    render_cards_board,
    render_portsim_board,
    render_procedural_board,
    render_sqlfix_board,
    render_wordle_board,
)
from .wordle import (
    ENGLISH_LETTER_FREQ,
    REPEATED_LETTER_PENALTY,
    TRIPLE_LETTER_PENALTY,
    generate_wordle_tasks,
    load_enable5_words,
    partition_wordle_tiers,
    solve_wordle_greedy,
    word_difficulty_score,
)

__all__ = [
    "AIROPS_TIER_PRESETS",
    "BOARD_HEIGHT",
    "BOARD_WIDTH",
    "CARDS_TIER_TO_LEVELS",
    "DIFFICULTY_TIERS",
    "ENGLISH_LETTER_FREQ",
    "PORTSIM_TIER_PRESETS",
    "PROCEDURAL_SPLIT_RULE",
    "REPEATED_LETTER_PENALTY",
    "SUPPORTED_PROCEDURAL_DOMAINS",
    "TRIPLE_LETTER_PENALTY",
    "VALID_DIFFICULTIES",
    "ProceduralBatch",
    "ProceduralSealResult",
    "build_procedural_airops_task",
    "build_procedural_env",
    "build_procedural_portsim_task",
    "count_splits",
    "count_tiers",
    "derive_seed",
    "generate_airops_tasks",
    "generate_card_tasks",
    "generate_portsim_tasks",
    "generate_wordle_tasks",
    "greedy_airops_objective",
    "load_enable5_words",
    "materialize_task",
    "normalize_difficulty",
    "partition_wordle_tiers",
    "plan_procedural_splits",
    "plan_tier_sequence",
    "render_airops_board",
    "render_cards_board",
    "render_portsim_board",
    "render_procedural_board",
    "render_sqlfix_board",
    "render_wordle_board",
    "solve_wordle_greedy",
    "validate_count_and_splits",
    "word_difficulty_score",
]
