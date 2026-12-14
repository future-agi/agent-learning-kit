"""Central feature switches for monotonic harness adaptation levers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .job import HarnessJob

FEATURES: tuple[str, ...] = (
    "live_schema",
    "install_ladder",
    "observe_launch",
    "observe_request_shape",
)


def enabled(name: str, job: HarnessJob | None = None) -> bool:
    """Return True when feature ``name`` is enabled for ``job`` or the environment.

    On only when ``job.metadata["alk_features"][name] is True``, or env
    ``ALK_FEATURE_<NAME>`` is ``"1"``, or ``ALK_FEATURES_ALL == "1"`` (CI/VM only).
    ``ALK_FEATURES_FORCE_OFF == "1"`` wins over everything. Unknown ``name`` raises
    ``KeyError``.
    """
    env_names = {feature: f"ALK_FEATURE_{feature.upper()}" for feature in FEATURES}
    if name not in env_names:
        raise KeyError(name)
    if os.environ.get("ALK_FEATURES_FORCE_OFF") == "1":
        return False
    if os.environ.get("ALK_FEATURES_ALL") == "1":
        return True
    if os.environ.get(env_names[name]) == "1":
        return True
    if job is not None:
        metadata = getattr(job, "metadata", None)
        if isinstance(metadata, Mapping):
            flags = metadata.get("alk_features")
            if isinstance(flags, Mapping) and flags.get(name) is True:
                return True
    return False


__all__ = ["FEATURES", "enabled"]
