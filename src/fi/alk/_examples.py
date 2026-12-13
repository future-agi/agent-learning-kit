"""Resolution helpers for bundled quickstart example manifests."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Final

from ._paths import project_root

BUNDLED_QUICKSTART_EXAMPLES: Final[tuple[str, ...]] = (
    "eval_suite.json",
    "run_manifest.json",
    "optimization_manifest.json",
    "redteam_manifest.json",
)

_BUNDLED_DIR: Final[Path] = Path(__file__).resolve().parent / "_bundled_examples"


def bundled_example_path(name: str) -> Path | None:
    """Return the path to a bundled quickstart example file, or None if unavailable."""
    candidate_name = Path(name).name
    if candidate_name != name or candidate_name not in BUNDLED_QUICKSTART_EXAMPLES:
        return None

    wheel_path = _BUNDLED_DIR / candidate_name
    if wheel_path.is_file():
        return wheel_path

    # Fallback for editable / source-checkout installs run outside the repo root.
    try:
        repo_path = project_root(__file__) / "examples" / candidate_name
    except RuntimeError:
        return None
    if repo_path.is_file():
        return repo_path
    return None


def resolve_example_path(raw_path: str | Path) -> Path:
    """Resolve a user-supplied manifest/suite path, falling back to bundled examples.

    Resolution order:
    1. The caller's explicit path (expanded and resolved relative to cwd), if it exists.
    2. If the caller passed examples/<bundled_name> (or ./examples/<bundled_name>),
       resolve to the bundled copy shipped inside the fi.alk package (or the source
       checkout's examples/ directory in an editable install).
    3. Otherwise return the resolved local path so the caller surfaces the normal
       not-found error for the exact path requested.
    """
    local = Path(raw_path).expanduser().resolve()
    if local.exists():
        return local

    raw_str = str(raw_path).replace("\\", "/")
    posix = PurePosixPath(raw_str)
    parts = tuple(part for part in posix.parts if part not in {"", "."})
    if len(parts) == 2 and parts[0] == "examples":
        bundled = bundled_example_path(parts[1])
        if bundled is not None:
            return bundled

    return local
