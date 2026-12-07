"""Plug-ins that put Future AGI environments inside open-source RL trainers.

Each adapter is an optional extra and imports its trainer lazily:

* ``fi.alk.trainer_adapters.trl``: an ``environment_factory`` class for TRL's ``GRPOTrainer`` (``trainer-trl``).
* ``fi.alk.trainer_adapters.verl``: an agent loop and a group-advantage estimator for veRL (``trainer-verl``).
* ``fi.alk.trainer_adapters.tinker``: a ``MessageEnv`` and an ``EnvGroupBuilder`` for the Tinker cookbook
  (``trainer-tinker``).

The rules every adapter keeps, from ``_core``:

* An ungraded episode is never a 0.0. It is dropped from the update: no gradient, and no effect on the other samples'
  advantages.
* An episode that fails in a way that loses only that episode (an expired or lost session, an action whose outcome is
  unknown, the organisation's session cap outlasting the wait) is a dropped sample too. A refused key, the test split or
  a cancelled session stops the run.
* ``max_concurrent_sessions`` (default 16) caps the sessions one process holds. An organisation holds at most 20 live
  sessions across all its processes, so with several processes set it to 20 divided by their number.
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
from .rewards import subgoal_mean
from .tito import TokenTrace

__all__ = [
    "DEFAULT_MAX_CONCURRENT_SESSIONS",
    "ORG_SESSION_LIMIT",
    "Dropped",
    "RunStopped",
    "SessionGate",
    "TaskDifficulty",
    "TokenTrace",
    "classify",
    "difficulty_report",
    "subgoal_mean",
]
