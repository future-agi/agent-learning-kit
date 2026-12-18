"""Single-source loader for ``hosted-snapshot/catalog.json``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CONTAINER_CATALOG_PATH = Path("/opt/alk/hosted-snapshot-catalog.json")
BUNDLED_CATALOG_PATH = (
    Path(__file__).resolve().with_name("_bundled_hosted_snapshot_catalog.json")
)


def _repo_catalog_path() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "hosted-snapshot" / "catalog.json"
        if candidate.is_file():
            return candidate
    return None


def resolve_hosted_snapshot_catalog_path() -> Path:
    """Locate the authoritative ``hosted-snapshot/catalog.json`` file.

    Search order:
    1. Repo checkout ``hosted-snapshot/catalog.json`` (editable / source tree)
    2. Hosted image copy ``/opt/alk/hosted-snapshot-catalog.json``
    3. Wheel-bundled copy ``_bundled_hosted_snapshot_catalog.json``
    """
    repo_path = _repo_catalog_path()
    if repo_path is not None:
        return repo_path
    if CONTAINER_CATALOG_PATH.is_file():
        return CONTAINER_CATALOG_PATH
    if BUNDLED_CATALOG_PATH.is_file():
        return BUNDLED_CATALOG_PATH
    raise FileNotFoundError(
        "hosted-snapshot/catalog.json not found in repository, "
        f"{CONTAINER_CATALOG_PATH}, or {BUNDLED_CATALOG_PATH}"
    )


def load_hosted_snapshot_catalog(path: Path | None = None) -> dict[str, Any]:
    """Load and return the parsed hosted snapshot catalog."""
    catalog_path = path if path is not None else resolve_hosted_snapshot_catalog_path()
    return json.loads(catalog_path.read_text(encoding="utf-8"))


def supported_runtime_versions(
    path: Path | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(python_versions, node_versions)`` from the hosted snapshot catalog."""
    catalog = load_hosted_snapshot_catalog(path)
    runtimes = catalog.get("runtimes") or {}
    python_versions = tuple(str(v) for v in runtimes.get("python", ()))
    node_versions = tuple(str(v) for v in runtimes.get("node", ()))
    return python_versions, node_versions


def format_supported_runtimes_message(path: Path | None = None) -> str:
    """Format the human-facing supported runtimes phrase from ``catalog.json``."""
    python_versions, node_versions = supported_runtime_versions(path)
    parts: list[str] = []
    if python_versions:
        parts.append(f"python {'/'.join(python_versions)}")
    if node_versions:
        parts.append(f"node {'/'.join(node_versions)}")
    return " and ".join(parts)


def render_supported_runtimes_markdown_table(path: Path | None = None) -> str:
    """Render the supported hosted snapshot runtimes Markdown table from ``catalog.json``."""
    python_versions, node_versions = supported_runtime_versions(path)
    py_list = ", ".join(f"`{v}`" for v in python_versions)
    node_list = ", ".join(f"`{v}`" for v in node_versions)
    return "\n".join(
        [
            "| Runtime | Supported versions |",
            "|---|---|",
            f"| Python | {py_list} |",
            f"| Node.js | {node_list} |",
        ]
    )
