from __future__ import annotations

import importlib.metadata
import logging
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import Distribution
from pathlib import Path
from typing import Any, Final

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUPS: Final[tuple[str, ...]] = (
    "fi.alk.environments",
    "fi.alk.worlds",
    "fi.alk.verifiers",
    "fi.alk.tools",
)
MANIFEST_FILENAME: Final[str] = "alk-env.toml"


@dataclass(frozen=True)
class DiscoveredExtension:
    group: str
    name: str
    value: str
    distribution: str | None = None
    version: str | None = None
    manifest_path: Path | None = None
    manifest: Mapping[str, Any] | None = None


def _installs_under_fi_namespace(distribution: Distribution) -> bool:
    files = distribution.files
    if not files:
        return False
    for package_file in files:
        parts = Path(str(package_file)).parts
        if parts and parts[0] == "fi":
            return True
    return False


def _targets_fi_namespace(entry_point_value: str) -> bool:
    module_part = entry_point_value.split(":", 1)[0].strip()
    top_package = module_part.split(".", 1)[0]
    return top_package == "fi"


def _candidate_manifest_paths(module_path: str | None) -> list[Path]:
    candidates: list[Path] = []
    if module_path:
        segments = [segment for segment in module_path.split(".") if segment]
        for length in range(len(segments), 0, -1):
            candidates.append(Path(*segments[:length], MANIFEST_FILENAME))
    candidates.append(Path(MANIFEST_FILENAME))
    return candidates


def read_manifest_metadata(
    distribution: Distribution,
    module_path: str | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Read an installed distribution's alk-env.toml using metadata only, never importing it."""
    files = distribution.files
    if not files:
        return None, None

    files_by_relpath: dict[Path, Any] = {}
    for package_file in files:
        relpath = Path(str(package_file))
        if relpath.is_absolute() or ".." in relpath.parts:
            continue
        files_by_relpath[relpath] = package_file

    matched_file = None
    for candidate in _candidate_manifest_paths(module_path):
        if candidate in files_by_relpath:
            matched_file = files_by_relpath[candidate]
            break
    if matched_file is None:
        return None, None

    manifest_path = Path(str(distribution.locate_file(matched_file)))
    if not manifest_path.is_file():
        return manifest_path, None

    try:
        parsed = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Failed to read manifest %s: %s", manifest_path, exc)
        return manifest_path, None

    if not isinstance(parsed, dict):
        logger.warning("Manifest %s did not parse to a TOML table", manifest_path)
        return manifest_path, None
    return manifest_path, parsed


def discover_extensions(
    groups: Iterable[str] = ENTRY_POINT_GROUPS,
) -> tuple[DiscoveredExtension, ...]:
    """Discover installed ALK extension entry points via importlib.metadata without importing packages."""
    discovered: list[DiscoveredExtension] = []
    for group in groups:
        for entry_point in importlib.metadata.entry_points(group=group):
            distribution = getattr(entry_point, "dist", None)
            if _targets_fi_namespace(entry_point.value) or (
                distribution is not None and _installs_under_fi_namespace(distribution)
            ):
                logger.warning(
                    "Refusing extension %s (%s): packages under the shared 'fi' namespace are not allowed",
                    entry_point.name,
                    entry_point.value,
                )
                continue

            module_path = entry_point.value.split(":", 1)[0].strip() or None
            manifest_path: Path | None = None
            manifest: dict[str, Any] | None = None
            dist_name: str | None = None
            dist_version: str | None = None
            if distribution is not None:
                dist_name = distribution.name
                dist_version = distribution.version
                manifest_path, manifest = read_manifest_metadata(distribution, module_path)

            discovered.append(
                DiscoveredExtension(
                    group=group,
                    name=entry_point.name,
                    value=entry_point.value,
                    distribution=dist_name,
                    version=dist_version,
                    manifest_path=manifest_path,
                    manifest=manifest,
                )
            )

    discovered.sort(
        key=lambda item: (item.group, item.name, item.distribution or "", item.value)
    )
    return tuple(discovered)


def discover_environments() -> tuple[DiscoveredExtension, ...]:
    """Discover installed ALK environment packages without importing them."""
    return discover_extensions(("fi.alk.environments",))
