"""Plug-ins that put Future AGI environments inside open-source RL trainers.

Each adapter is an optional extra and imports its trainer lazily:

* ``fi.alk.trainer_adapters.trl``: an ``environment_factory`` class for TRL's ``GRPOTrainer`` (``trainer-trl``).
* ``fi.alk.trainer_adapters.trl_sft``: ``sft_dataset``, ``AssistantOnlySFTCollator``, and ``build_sft_config``
  for TRL's ``SFTTrainer`` (``trainer-sft``).
* ``fi.alk.trainer_adapters.verl``: an agent loop and a group-advantage estimator for veRL (``trainer-verl``).
* ``fi.alk.trainer_adapters.tinker``: a ``MessageEnv`` and an ``EnvGroupBuilder`` for the Tinker cookbook
  (``trainer-tinker``).

The rules every adapter keeps, from ``_core``:

* An ungraded episode is never a 0.0. It is dropped from the update: no gradient, and no effect on the other samples'
  advantages.
* An episode that fails in a way that loses only that episode (an expired or lost session, an action whose outcome is
  unknown, a refused terminal tool, a result that cannot be read, the organisation's session cap outlasting the wait)
  is a dropped sample too. A refused key, the test split or
  a cancelled session stops the run.
* ``max_concurrent_sessions`` (default 12) caps the sessions one process holds. An organisation holds at most 20 live
  sessions across all its processes, shared with test evaluations, which use up to 8 by default. That leaves 12 for
  training while evaluations use their default 8, so with several processes set it to 12 divided by their number.
  veRL splits the 12 across its agent-loop workers by default (at least 1 each); TRL refuses a generation batch larger than the cap rather than wait.
* ``rewards.weighted_reward`` trains on the environment's optional weighted reward; ``rewards.subgoal_mean`` is the
  older client-side mean and gives credit for sub-goals that hold when the agent does nothing.
"""

from ._core import (
    DEFAULT_MAX_CONCURRENT_SESSIONS,
    ORG_SESSION_LIMIT,
    Dropped,
    RunStopped,
    SessionGate,
    classify,
)
from .difficulty import TaskDifficulty, difficulty_report
from .path_b_groups import PathBEpisode, PathBGroups
from .policy_capture import (
    PolicyCaptureProxy,
    build_grpo_batch,
    make_path_b_rollout_func,
)
from .rewards import subgoal_mean, weighted_reward
from .tinker_path_b import RecordingSamplingClient, TinkerPathB
from .tito import TokenTrace, branches_from_calls
from .trl_async import FutureAgiAsyncRolloutLoop
from .trl_sft import (
    AssistantOnlySFTCollator,
    SFTConfigBundle,
    SFTDataset,
    build_quantization_config,
    build_sft_config,
    build_sft_trainer,
    find_latest_checkpoint,
    run_sft_training,
    sft_dataset,
)

__all__ = [
    "DEFAULT_MAX_CONCURRENT_SESSIONS",
    "ORG_SESSION_LIMIT",
    "AssistantOnlySFTCollator",
    "Dropped",
    "FutureAgiAsyncRolloutLoop",
    "PathBEpisode",
    "PathBGroups",
    "PolicyCaptureProxy",
    "RecordingSamplingClient",
    "RunStopped",
    "SFTConfigBundle",
    "SFTDataset",
    "SessionGate",
    "TaskDifficulty",
    "TinkerPathB",
    "TokenTrace",
    "branches_from_calls",
    "build_grpo_batch",
    "build_quantization_config",
    "build_sft_config",
    "build_sft_trainer",
    "classify",
    "difficulty_report",
    "find_latest_checkpoint",
    "make_path_b_rollout_func",
    "run_sft_training",
    "sft_dataset",
    "subgoal_mean",
    "weighted_reward",
]
