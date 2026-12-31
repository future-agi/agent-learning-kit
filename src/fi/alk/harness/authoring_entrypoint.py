"""Run the established ALK authoring stages for one hosted job.

This is intentionally a thin process boundary over :func:`fi.alk.harness.cli._auto`.
Contract creation, logical environment creation, and scenario generation therefore remain the
same implementation used by the local SDK and sandbox flows.  Daytona consumes the frozen output
afterward; this command never executes scenarios itself.
"""

from __future__ import annotations

import argparse
import asyncio
from functools import partial
import hashlib
import json
import logging
import os
import sys
import shutil
import threading
import time
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from .source_model import SourceModel

from pydantic import ValidationError

from .agent_type_check import EXIT_REFUSED, failure_message
from .cli import _auto
from .failure_file import FAILURE_FILE, write_failure_file
from .job import (
    PROVIDER_MANAGED_CONNECTORS as PROVIDER_MANAGED_CONNECTORS,
    HarnessJob,
    HarnessFailure,
    FailureDomain,
    HarnessStage,
    ProviderExecutionMode,
    ExecutionMode,
    SourceKind,
    provider_profile_source,
    publish_actors_switch,
)
from .hosted_compose_bootstrap import initialize_hosted_compose
from .provider_import import inspect_provider_target
from .provider_tools import with_provider_tools
from .releases import ReleaseError
from .reviewed_build import prepare_reviewed_build
from .scenarios import load as load_written
from .source_folder import (
    non_github_folder_failure,
    refuse_unusable_folder,
    saved_runtime,
)
from .understand import PROVIDER_IMPORT_PROFILE_PATH_ENV
from . import authoring_runtime_validation, live_proof, overlap_proof, prove_suite
from .outbound import redact_outbound_text


_AUTHORED_METADATA_KEYS: tuple[str, ...] = (
    "url_gym",
    "simulated_sites",
    "site_host_aliases",
    "browser_determinism",
    "browser_first_page",
    "browser_local_world",
)
_UNTRUSTED_URL_GYM_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        "reference_renders",
        "total_api_requests",
        "egress_blocked_rows",
        "egress_blocked_count",
        "replay_misses",
        "overlay_responses",
        "registered_tools",
    }
)


def _sanitize_authored_metadata_value(key: str, value: Any) -> Any:
    """Strip self-reported verification evidence from authored ``url_gym`` metadata."""
    if key == "url_gym" and isinstance(value, dict):
        return {
            k: v
            for k, v in value.items()
            if k not in _UNTRUSTED_URL_GYM_EVIDENCE_KEYS
        }
    return value


def _persist_authored_scenario_count(
    job_path: Path, job: HarnessJob, output: Path
) -> None:
    """Keep the frozen job in sync with adjustments and authored metadata from authoring.

    The control plane may increase ``scenario_count`` while this process is already
    running, and source-less website authoring populates ``url_gym`` plus offline
    browser surface metadata (``simulated_sites``, ``site_host_aliases``,
    ``browser_determinism``, ``browser_first_page``, ``browser_local_world``) into
    ``<output>/job.json``.  Reconciling ONLY that explicit allowlist into ``job_path``
    ensures subsequent reloads (runtime validation, ``--certify-only``, and Bundle V2)
    never drop authored metadata, never copy untrusted verification evidence
    (``reference_renders``, ``total_api_requests``, etc.), and never overwrite ``source.kind``.
    """
    authored_count = len(load_written(output))
    on_disk_doc = _job_document(job_path)
    on_disk_meta = (
        on_disk_doc.get("metadata")
        if isinstance(on_disk_doc.get("metadata"), dict)
        else {}
    )
    authored_doc = _job_document(output / "job.json")
    authored_meta = (
        authored_doc.get("metadata")
        if isinstance(authored_doc.get("metadata"), dict)
        else {}
    )
    in_memory_meta = job.metadata if isinstance(job.metadata, dict) else {}

    merged_meta: dict[str, Any] = dict(on_disk_meta or in_memory_meta)
    for key in _AUTHORED_METADATA_KEYS:
        if key in in_memory_meta and in_memory_meta[key] is not None:
            merged_meta[key] = _sanitize_authored_metadata_value(
                key, in_memory_meta[key]
            )
    for key in _AUTHORED_METADATA_KEYS:
        if key in authored_meta and authored_meta[key] is not None:
            merged_meta[key] = _sanitize_authored_metadata_value(
                key, authored_meta[key]
            )
    for forbidden_key in _UNTRUSTED_URL_GYM_EVIDENCE_KEYS:
        merged_meta.pop(forbidden_key, None)

    if "url_gym" in merged_meta:
        # Once the website pipeline compiles an offline world, drop the capture-only
        # remote_browser / relaxed egress keys if authoring cleared them.
        has_authored_remote = (
            "remote_browser" in authored_meta
            if authored_meta
            else "remote_browser" in in_memory_meta
        )
        if not has_authored_remote:
            merged_meta.pop("remote_browser", None)
        has_authored_egress = (
            "browser_egress_policy" in authored_meta
            if authored_meta
            else "browser_egress_policy" in in_memory_meta
        )
        if not has_authored_egress and merged_meta.get("browser_egress_policy") not in (
            None,
            "strict",
        ):
            merged_meta.pop("browser_egress_policy", None)

    updates: dict[str, Any] = {}
    if authored_count > 0 and authored_count != job.scenario_count:
        updates["scenario_count"] = authored_count
    if merged_meta != on_disk_meta:
        updates["metadata"] = merged_meta
    if not updates:
        return

    updated = job.model_copy(update=updates)
    temporary = job_path.with_suffix(f"{job_path.suffix}.tmp")
    temporary.write_text(
        json.dumps(updated.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(job_path)


CERTIFY_REPORT = "certify-report.json"
RL_SERVE_FILE = "rl-serve.json"

logger = logging.getLogger(__name__)


def _rl_serve_inputs_ready(output: Path) -> bool:
    """Return True when the certified bundle's manifest and contract, and the tool certification, exist under output."""
    from .bundle_v2 import BUNDLE_V2_MANIFEST
    from .certification import GenericHarnessArtifactStore
    from .lane_releases import CERTIFICATIONS, certified_bundle

    bundle = certified_bundle(output)
    return (
        (bundle / BUNDLE_V2_MANIFEST).is_file()
        and (bundle / "contract.json").is_file()
        and (output / CERTIFICATIONS / GenericHarnessArtifactStore.TOOL_CERTIFICATION).is_file()
    )


def _write_rl_serve_data(output: Path, drivable: Mapping[str, str | None] | None) -> None:
    """Write advisory pre-session rl-serve.json atomically; warn and unlink on failure."""
    from .bundle_v2 import BundleV2Error
    from .lane_releases import rl_serve_payload

    rl_serve_path = output / RL_SERVE_FILE
    if drivable is None or not _rl_serve_inputs_ready(output):
        if drivable is not None:
            logger.warning("Could not write %s: no certified bundle or tool certification to read", RL_SERVE_FILE)
        rl_serve_path.unlink(missing_ok=True)
        return

    tmp_path = output / f".{RL_SERVE_FILE}.tmp-{os.getpid()}"
    try:
        payload = rl_serve_payload(output, drivable)
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, rl_serve_path)
    except (OSError, ValueError, BundleV2Error) as exc:
        logger.warning("Could not write %s: %s", RL_SERVE_FILE, _one_line(exc))
        tmp_path.unlink(missing_ok=True)
        rl_serve_path.unlink(missing_ok=True)


def _job_document(path: Path) -> dict[str, Any]:
    """The job document as written, for the actors switch; empty when it cannot be read here (its own load reports
    why)."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _one_line(exc: BaseException) -> str:
    return " ".join(f"{type(exc).__name__}: {exc}".split())


# Authoring inputs a bundle seals under another name; every other adopted file keeps its path.
_SEALED_AS = {
    "generic-harness/world-ir.json": "seed/world-ir.json",
    "generic-harness/source-model.json": "seed/source-model.json",
    "world.sqlite": "seed/world.sqlite",
}


def _adopt_provided_bundle(job: HarnessJob, output: Path, job_path: Path) -> None:
    """Re-certify an uploaded bundle from its own sealed files, never from separate uploads.

    The bundle must match its manifest and the digest the platform recorded. The authoring
    inputs it adopted (catalogue, actors, World IR, source model, ...) are restored from it, and
    its sealed table definitions are kept for the compile, so nothing beyond the bundle is sent.
    """
    if job.metadata.get("provided_bundle") is not True:
        return
    from .authoring_runtime_validation import RuntimeValidationError
    from .bundle_author_v2 import PROVIDED_SOURCE_SCHEMA
    from .bundle_v2 import load_bundle_v2
    from .process_preflight import _verify_digest

    bundle = output / "environment-bundle"
    try:
        manifest = load_bundle_v2(bundle)
        _verify_digest(bundle, manifest)
    except Exception as exc:
        raise RuntimeValidationError(
            "bundle",
            f"Certify-only: the uploaded bundle does not match its manifest: {_one_line(exc)}",
        ) from exc
    if manifest.digest != job.metadata.get("bundle_digest"):
        raise RuntimeValidationError(
            "bundle", "Certify-only: the uploaded bundle is not the digest the platform recorded"
        )
    adopted_files = set(manifest.provenance.adopted_files)
    folders = tuple(path for path in adopted_files if path.endswith("/"))
    for adopted in manifest.provenance.adopted_files:
        relative = adopted.rstrip("/")
        # A file listed on its own inside an adopted folder was compiled (a tool's handler);
        # the compile writes and lists it again.
        compiled = not adopted.endswith("/") and adopted.startswith(folders)
        if compiled or relative.startswith(("generated/", "source/")):
            continue
        sealed = bundle / _SEALED_AS.get(relative, relative)
        target = output / relative
        if target.exists() or not sealed.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not sealed.is_dir():
            shutil.copy2(sealed, target)
            continue
        target.mkdir()
        for path in sorted(sealed.rglob("*")):
            inner = path.relative_to(bundle).as_posix()
            if path.is_dir() or inner in adopted_files:
                continue
            (output / inner).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, output / inner)
    schema = bundle / "seed" / "source-schema.sql"
    if schema.is_file():
        (output / PROVIDED_SOURCE_SCHEMA).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(schema, output / PROVIDED_SOURCE_SCHEMA)
    # The bundle is named after the folder it was built from, and records where its source came
    # from; the sandbox holds the same source as an uploaded archive in another folder.
    document = json.loads(job_path.read_text(encoding="utf-8"))
    document.setdefault("metadata", {}).setdefault("name", manifest.name)
    document["metadata"]["sealed_provenance"] = {
        "source_kind": manifest.provenance.source_kind,
        "repository": manifest.provenance.repository,
        "commit": manifest.provenance.commit,
    }
    job_path.write_text(json.dumps(document, indent=2), encoding="utf-8")


def _prune_suite_to_catalogue(output: Path) -> tuple[list[str], dict[str, object]]:
    """Grade each scenario only on sub_goals the environment defines; drop ones left with none.

    Folders keep their names and scenarios their keys. Returns notes and the pruning report.
    """
    from .authoring_runtime_validation import RuntimeValidationError
    from .catalogue import CATALOGUE, load_catalogue
    from .folder import (
        SCENARIOS,
        ScenarioCredentialRefused,
        clean_scenario_document,
        read_folder,
        refresh_check,
        refuse_rewriting_replayed_text,
        write_index,
    )

    if not (output / CATALOGUE).is_file():
        raise RuntimeValidationError(
            "environment", f"Certify-only: {CATALOGUE} is missing from the environment"
        )
    if not (output / CATALOGUE).read_text(encoding="utf-8").strip():
        raise RuntimeValidationError(
            "environment", f"Certify-only: {CATALOGUE} is empty"
        )
    catalogue = load_catalogue(output)
    if not catalogue.sub_goals:
        raise RuntimeValidationError(
            "environment", f"Certify-only: {CATALOGUE} defines no sub_goals"
        )
    known = catalogue.names()
    root = output / SCENARIOS
    folders = (
        sorted(path for path in root.iterdir() if path.is_dir())
        if root.is_dir()
        else []
    )
    documents: list[tuple[Path, dict, str]] = []
    owners: dict[str, str] = {}
    for folder in folders:
        try:
            if read_folder(output, folder.name) is None:
                raise RuntimeValidationError(
                    "scenarios",
                    f"Certify-only: {folder.name}: scenario.json is missing",
                )
            body = json.loads((folder / "scenario.json").read_text(encoding="utf-8"))
        except RuntimeValidationError:
            raise
        except Exception as exc:  # noqa: BLE001 - a silently skipped folder would shrink the suite
            raise RuntimeValidationError(
                "scenarios",
                f"Certify-only: {folder.name}: unreadable scenario: {_one_line(exc)}",
            ) from exc
        name = str(body.get("name") or "")
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise RuntimeValidationError(
                "scenarios",
                f"Certify-only: {folder.name}: invalid scenario name {name!r}",
            )
        # The key the bundle derives; written back so Scenario's slug(name) cannot replace it.
        key = str(body.get("scenario_key") or name or folder.name)
        if key in owners:
            raise RuntimeValidationError(
                "scenarios",
                f"Certify-only: {owners[key]} and {folder.name} share scenario_key {key!r}",
            )
        owners[key] = folder.name
        documents.append((folder, body, key))

    kept: list[tuple[Path, dict]] = []
    untouched: list[Path] = []
    notes: list[str] = []
    dropped: list[str] = []
    narrowed: dict[str, list[str]] = {}
    for folder, body, key in documents:
        if "sub_goals" not in body:
            # Older suites name no sub_goals; they are left as authored.
            untouched.append(folder)
            continue
        goals = list(body.get("sub_goals") or [])
        graded = [goal for goal in goals if goal in known]
        removed = [goal for goal in goals if goal not in known]
        if not graded:
            dropped.append(key)
            notes.append(f"{key}: dropped, no sub_goal left to grade")
            continue
        if removed:
            narrowed[key] = sorted(removed)
            notes.append(
                f"{key}: sub_goals not in the environment catalogue: "
                + ", ".join(removed)
            )
        kept.append((folder, {**body, "scenario_key": key, "sub_goals": graded}))
    if not kept and not untouched:
        raise RuntimeValidationError(
            "scenarios",
            "Certify-only: no scenario grades a sub_goal in the environment catalogue",
        )

    # What the run replays is never masked: stop here, before anything is deleted or written.
    for folder, body in kept:
        try:
            refuse_rewriting_replayed_text(body, folder.name)
        except ScenarioCredentialRefused as refused:
            raise RuntimeValidationError("scenarios", str(refused)) from None

    keeping = {folder for folder, _ in kept} | set(untouched)
    for folder, _, _ in documents:
        if folder not in keeping:
            shutil.rmtree(folder)
    for folder, body in kept:
        (folder / "scenario.json").write_text(
            json.dumps(clean_scenario_document(body), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        (folder / "checks").mkdir(exist_ok=True)
        for stale in (folder / "checks").glob("*.py"):
            if stale.stem not in body["sub_goals"]:
                stale.unlink()
    # Checks come from this environment's catalogue; a judged sub_goal keeps no check file.
    for sub_goal in catalogue.sub_goals:
        refresh_check(output, sub_goal)
    # TODO: write_index names each folder after its scenario, which a kept folder may not match.
    write_index(
        [
            scenario
            for scenario in (
                read_folder(output, folder.name) for folder in sorted(keeping)
            )
            if scenario is not None
        ],
        output,
    )
    return notes, {"dropped": sorted(dropped), "narrowed": narrowed}


def _drop_stale_invariants(source: Path, output: Path) -> list[str]:
    """Hold the saved invariant review to the run's source; return the checks dropped.

    A check whose quoted lines the source still holds is stamped with this source. One quoting
    a line the source no longer has is dropped: certify-only cannot review it again.
    """
    from .source_data_invariants import ARTIFACT, source_files, validate_evidence

    artifact = output / ARTIFACT
    if not artifact.is_file():
        return []
    body = json.loads(artifact.read_text(encoding="utf-8"))
    checks = body.get("checks") if isinstance(body, dict) else None
    if not isinstance(checks, list) or not checks:
        return []
    files = source_files(source)
    kept: list[dict] = []
    stale: list[str] = []
    for check in checks:
        try:
            evidence = validate_evidence(check, files)["evidence"]
        except (ValueError, AttributeError, TypeError):
            stale.append(str(check.get("name") or "a check"))
            continue
        kept.append({**check, "evidence": evidence})
    if kept != checks:
        artifact.write_text(
            json.dumps({**body, "checks": kept}, indent=2) + "\n", encoding="utf-8"
        )
    return stale


def _read_source_model(output: Path) -> SourceModel | None:
    """The recorded SourceModel on disk, or None when absent or unreadable."""
    from .certification import GenericHarnessArtifactStore

    store = GenericHarnessArtifactStore(output / "generic-harness")
    if not (store.root / store.SOURCE_MODEL).is_file():
        return None
    try:
        return store.read_source_model()
    except (OSError, ValueError):
        return None


def _for_agent_fix(job: HarnessJob) -> bool:
    """Whether this certify-only job belongs to an Epoch / agent-fix run."""
    run_request = job.metadata.get("run_request")
    return isinstance(run_request, dict) and run_request.get("for_agent_fix") is True


def _source_file_sha256(root: Path, relative: str) -> str | None:
    """Hex SHA-256 of ``relative`` inside ``root``, or None if missing, symlinked, escaping, or unreadable."""
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    cursor = root
    for part in candidate.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    raw = root / candidate
    try:
        resolved = raw.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    try:
        return hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError:
        return None


def _recorded_legacy_digests(
    output: Path, previous_model: SourceModel
) -> dict[str, str] | None:
    """Recorded source path -> hex SHA-256 digests for a pre-manifest bundle.

    Reads all digests recorded on ``previous_model`` and every file cited in
    ``source-data-invariants.json`` (before stale-quote pruning), regardless of extension.
    Returns None when recorded digests are unreadable or inconsistent (fail-closed).
    """
    from .source_data_invariants import ARTIFACT

    digests: dict[str, str] = {}

    def record(path: str, digest: str) -> bool:
        normalized = digest.strip().removeprefix("sha256:").lower()
        if not path or not normalized:
            return False
        existing = digests.get(path)
        if existing is not None and existing != normalized:
            return False
        digests[path] = normalized
        return True

    for item in (
        *previous_model.migrations,
        *previous_model.seeds,
        *previous_model.evidence,
    ):
        if not record(item.path, item.digest):
            return None

    artifact = output / ARTIFACT
    if artifact.is_file():
        try:
            body = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        checks = body.get("checks")
        if checks is not None and not isinstance(checks, list):
            return None
        for check in checks or ():
            if not isinstance(check, dict):
                continue
            for ev in check.get("evidence") or ():
                if not isinstance(ev, dict):
                    continue
                ev_path = str(ev.get("path") or "").strip()
                ev_sha = str(ev.get("sha256") or "").strip()
                if ev_path and ev_sha and not record(ev_path, ev_sha):
                    return None
    return digests


def _source_seed_or_migration_changed(
    source: Path, output: Path, previous_model: SourceModel | None
) -> bool:
    """Whether source schema, migration, seed, or (when no SQL/data seeds exist) loader files changed.

    New bundles (``schema_manifest_complete=True``) compare the exact deterministic
    ``(migrations, seeds)`` manifest from ``discover_source_schema_and_seed_evidence`` against
    ``previous_model``. Legacy pre-manifest bundles verify every digest recorded on
    ``previous_model`` and every file cited in ``source-data-invariants.json`` regardless of
    extension without falsely rejecting uncited files. Fails closed on missing/corrupt
    ``source-model.json`` or ``contract.json``, symlinks, escapes, or invalid Compose mounts.
    """
    from .source_discovery import discover_source_schema_and_seed_evidence

    if previous_model is None:
        return True
    root = source.resolve()
    contract_path = output / "contract.json"
    try:
        contract_dict = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(contract_dict, dict):
        return True

    if previous_model.schema_manifest_complete:
        try:
            current_migrations, current_seeds = (
                discover_source_schema_and_seed_evidence(root, contract_dict)
            )
        except (OSError, ValueError):
            return True
        return (current_migrations, current_seeds) != (
            previous_model.migrations,
            previous_model.seeds,
        )

    recorded_digests = _recorded_legacy_digests(output, previous_model)
    if recorded_digests is None:
        return True
    for rel_path, expected in sorted(recorded_digests.items()):
        actual = _source_file_sha256(root, rel_path)
        if actual is None or actual != expected:
            return True
    return False


def _warn_only_source_invariants(
    job: HarnessJob, source: Path, output: Path
) -> bool:
    """Whether certify-only is validating a candidate agent version whose world/seed DB was not modified.

    When an agent patch changes prompts or business logic without modifying schema, migration,
    or seed files, pre-existing source-data invariant violations in the assembled world or scenario
    setup scripts are non-blocking warnings rather than certification failures; runtime startup,
    health checks, tool contracts, chat ingress, world-door routing, scenario setup/ready, and
    reset equivalence remain strictly enforced.
    """
    from .cli import source_model_is_stale

    previous_model = _read_source_model(output)
    if previous_model is None:
        return False
    source_changed = source_model_is_stale(output, source)
    return (source_changed or _for_agent_fix(job)) and not _source_seed_or_migration_changed(
        source, output, previous_model
    )


def _prepare_source_data_invariants(
    job: HarnessJob, output: Path, *, allow_empty: bool = False
) -> list[str]:
    """Reuse the environment's invariant review without asking a model for a new one."""
    from .authoring_runtime_validation import RuntimeValidationError
    from .contract import AgentContract, holds_no_business_state
    from .source_data_invariants import ARTIFACT, prune_invariant_scopes

    artifact = output / ARTIFACT
    if artifact.is_file():
        body = json.loads(artifact.read_text(encoding="utf-8"))
        if isinstance(body, dict) and body.get("status") == "not_applicable":
            # Regenerated deterministically; contract.json may have been rewritten since.
            artifact.unlink()
            return []
        notes = [
            f"source-data invariant {name} dropped, its scenarios left the suite"
            for name in prune_invariant_scopes(output)
        ]
        if not json.loads(artifact.read_text(encoding="utf-8")).get("checks"):
            if allow_empty:
                notes.append(
                    "source-data invariants skipped for candidate agent version: "
                    "no saved invariant still applies to this source and suite"
                )
                return notes
            raise RuntimeValidationError(
                "environment",
                "Certify-only: no saved source-data invariant applies to the scenarios "
                "left in the suite and the agent's source, so invariants must be authored "
                "again",
            )
        return notes
    if (
        job.source.kind is SourceKind.PROVIDER
        and job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
    ):
        return []
    contract = AgentContract.model_validate_json(
        (output / "contract.json").read_text(encoding="utf-8")
    )
    in_process = bool(
        contract.data_store and contract.data_store.kind.strip().lower() == "in_process"
    )
    if not (holds_no_business_state(contract) or in_process):
        raise RuntimeValidationError(
            "environment",
            "Certify-only: environment has no saved source-data invariant review",
        )
    return []


def _saved_world_outgrew_world_ir(output: Path) -> bool:
    """Whether world.sqlite holds data the source model its World IR was imported for lacks.

    An IR that otherwise differs from a clean import is kept on disk but never seeds:
    the compile seeds world.sqlite unless the IR is exactly its import.
    """
    import sqlite3
    from contextlib import closing

    from .certification import GenericHarnessArtifactStore
    from .world_import.sqlite import SQLiteWorldImportError, import_sqlite_world

    store = GenericHarnessArtifactStore(output / "generic-harness")
    world = output / "world.sqlite"
    try:
        with closing(sqlite3.connect(f"file:{world}?mode=ro", uri=True)) as connection:
            import_sqlite_world(connection, store.read_source_model(), validate=False)
    except SQLiteWorldImportError:
        return True
    return False


def _starting_contract(
    job: HarnessJob, output: Path, seed: Path | None
) -> Any | None:
    """Load the contract a build starts from: existing ``output/contract.json``, else matching seed."""
    from .contract import AgentContract
    from .seed_contract import differs, read_seed
    from .understand import load

    if (output / "contract.json").exists() or seed is None:
        try:
            return load(output)
        except (OSError, ValueError):
            return None
    try:
        body, problem, _ = read_seed(seed)
        if problem is not None or body is None or differs(body, job):
            return None
        return AgentContract.model_validate(body)
    except (OSError, ValueError):
        return None


def _starting_environment_failure(
    job: HarnessJob, output: Path, seed: Path | None
) -> HarnessFailure | None:
    """The refusal of the contract a build starts from, when its agent needs an environment the
    job doesn't give. That is the contract an earlier build left, which the build keeps over any
    seed; else the platform's seed, when it matches this job (one that doesn't is read again, and
    the new reading is checked once saved). A contract that can't be read is left to the steps
    that read it."""
    from .browser_environment import environment_failure

    contract = _starting_contract(job, output, seed)
    return None if contract is None else environment_failure(contract, job.metadata)


def _starting_source_manifest_failure(
    job: HarnessJob, output: Path, seed: Path | None, source: Path
) -> HarnessFailure | None:
    """Refuse a starting contract whose native JS source lockfiles cannot be built."""
    if job.source.kind in (SourceKind.PROVIDER, SourceKind.WEBSITE):
        return None
    from .bundle_author_v2 import native_js_lockfile_refusal

    contract = _starting_contract(job, output, seed)
    if contract is None:
        return None
    return native_js_lockfile_refusal(
        source, contract, subfolder=job.source.subfolder or ""
    )


def _refresh_source_facts(job: HarnessJob, source: Path, output: Path) -> list[str]:
    """Describe the agent version being certified and the world the environment saved.

    Both are recorded for whichever agent version last built or edited the environment.
    Entrypoints left behind by tools the contract no longer has are dropped.
    """
    from .amend import _persist
    from .cli import after_contract, source_model_is_stale
    from .understand import load

    notes: list[str] = []
    contract = load(output)
    if contract is not None:
        kept = contract.tool_names()
        stale = sorted(
            {e.tool for e in contract.tool_entrypoints if e.tool not in kept}
        )
        if stale:
            contract.tool_entrypoints = [
                e for e in contract.tool_entrypoints if e.tool in kept
            ]
            _persist(contract, output)
            notes.append(
                "entrypoints dropped for tools the contract no longer has: "
                + ", ".join(stale)
            )
    stale_model = source_model_is_stale(output, source)
    world_ir = output / "generic-harness" / "world-ir.json"
    drop_world_ir = (
        world_ir.is_file()
        and (output / "world.sqlite").is_file()
        and (stale_model or _saved_world_outgrew_world_ir(output))
    )
    if stale_model:
        after_contract(output, source, job)
        notes.append("source model rebuilt for this agent version's source")
    if drop_world_ir:
        # The saved world is imported again at seed, against this source's schema.
        world_ir.unlink()
        notes.append("World IR dropped, world.sqlite is seeded instead")
    return notes


def _discard_certify_report(path: Path) -> None:
    """A failed run leaves no report behind."""
    from .authoring_runtime_validation import RuntimeValidationError

    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeValidationError(
            "environment",
            f"Certify-only could not remove {CERTIFY_REPORT}: {_one_line(exc)}",
        ) from exc


def _read_prior_provider_metadata(output: Path) -> dict[str, Any]:
    """Read the provider records (``PROVIDER_METADATA_KEYS``) of an existing sealed bundle manifest."""
    from .authoring_runtime_validation import (
        PROVIDER_METADATA_KEYS,
        RuntimeValidationError,
    )

    manifest_path = output / "environment-bundle" / "manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeValidationError(
            "environment",
            f"provider_import_prior_manifest_unreadable: {_one_line(exc)}",
        ) from exc
    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    if not isinstance(metadata, dict):
        return {}
    preserved: dict[str, Any] = {}
    for key in PROVIDER_METADATA_KEYS:
        value = metadata.get(key)
        if isinstance(value, dict):
            preserved[key] = dict(value)
    if "provider_import" in preserved:
        contract_path = output / "contract.json"
        if contract_path.is_file():
            from .bundle_author_v2 import _environment_tools

            try:
                contract_body = json.loads(contract_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeValidationError(
                    "environment",
                    f"provider_import_contract_unreadable: {_one_line(exc)}",
                ) from exc
            if isinstance(contract_body, dict):
                preserved["provider_import"]["environment_tools"] = _environment_tools(
                    contract_body
                )
    return preserved


def _certify_only(args: argparse.Namespace) -> int:
    """Certify an assembled environment and suite, then seal its bundle. No model calls.

    The provider profile is not read: only authoring stages consume it, and validation and
    bundling work from contract.json and the scenarios. No provider API is called.
    """
    from .authoring_runtime_validation import (
        RuntimeValidationError,
        stamp_certified_bundle_rl_eligibility,
        validate_and_repair,
        validate_once,
    )
    from .bundle_author_v2 import _reuse_certified_bundle
    from .repair_controller import RepairBudgets, RepairController

    source = args.source.resolve()
    output = args.output.resolve()
    bundle_output = args.bundle_output.resolve()
    report_path = output / CERTIFY_REPORT
    rl_serve_path = output / RL_SERVE_FILE
    try:
        if args.target_secrets is not None:
            # One-shot provider credential; certify-only never uses it, so drop it before any
            # environment process starts.
            args.target_secrets.unlink(missing_ok=True)
        report_path.unlink(missing_ok=True)
        rl_serve_path.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeValidationError(
            "environment", f"Certify-only could not clear stale files: {_one_line(exc)}"
        ) from exc
    # Read only once the one-shot credential is gone: an unreadable prior manifest stops the run here.
    prior_provider_metadata = _read_prior_provider_metadata(output)
    try:
        job = HarnessJob.model_validate_json(args.job.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeValidationError(
            "environment", f"Certify-only: invalid job document: {_one_line(exc)}"
        ) from exc
    if refuse_unusable_folder(
        source, job.source.subfolder, output, saved_runtime(output)
    ):
        return EXIT_REFUSED
    if job.metadata.get("generic_harness_v1") is not True:
        raise RuntimeValidationError(
            "environment", "Certify-only requires a generic_harness_v1 job"
        )
    try:
        _adopt_provided_bundle(job, output, args.job)
        job = HarnessJob.model_validate_json(args.job.read_text(encoding="utf-8"))
        notes, report = _prune_suite_to_catalogue(output)
        _persist_authored_scenario_count(args.job, job, output)
        runtime_job = HarnessJob.model_validate_json(
            args.job.read_text(encoding="utf-8")
        )
        # The review only guards authoring; an uploaded bundle's seed is digest-verified.
        provided = job.metadata.get("provided_bundle") is True
        warn_only_invariants = not provided and _warn_only_source_invariants(
            runtime_job, source, output
        )
        stale = [] if provided else _drop_stale_invariants(source, output)
        notes += [
            f"source-data invariant {name} dropped, it quotes a line this agent "
            "version's source no longer has"
            for name in stale
        ]
        if stale:
            report["stale_invariants"] = stale
        if not provided:
            notes += (
                _prepare_source_data_invariants(runtime_job, output, allow_empty=True)
                if warn_only_invariants
                else _prepare_source_data_invariants(runtime_job, output)
            )
        notes += _refresh_source_facts(runtime_job, source, output)
    except RuntimeValidationError:
        raise
    except Exception as exc:
        raise RuntimeValidationError(
            "environment", f"Certify-only preparation failed: {_one_line(exc)}"
        ) from exc
    for note in notes:
        print(f"certify-only: {note}", file=sys.stderr, flush=True)

    async def refuse_repair(phase: str, guidance: str) -> int:
        raise RuntimeValidationError(phase, "Certify-only does not repair")

    invariant_warnings: list[str] = []
    # The sealed bundle recorded a provider agent: its records are sealed into the new bundle before it is
    # certified, and its tools stay the provider's to run, as its build read them.
    certify = partial(
        validate_once,
        reuse_invariants_only=True,
        provider_metadata=prior_provider_metadata,
    )
    validator = (
        partial(
            certify,
            warn_on_source_invariants=True,
            invariant_warnings=invariant_warnings,
        )
        if warn_only_invariants
        else certify
    )
    from .input_requests import AwaitingInput

    try:
        outcome = asyncio.run(
            validate_and_repair(
                runtime_job,
                source,
                output,
                validate=(
                    partial(certify, skip_invariants=True)
                    if provided
                    else validator
                ),
                repair=refuse_repair,
                controller=RepairController(
                    RepairBudgets(
                        compiler_candidates=0,
                        environment_patches=0,
                        scenario_patches=0,
                    )
                ),
            )
        )
    except AwaitingInput:
        raise
    except RuntimeValidationError as exc:
        if exc.failure is not None:
            write_failure_file(exc.failure, output)
        raise
    except Exception as exc:
        raise RuntimeValidationError(
            "environment", f"Certify-only validation failed: {_one_line(exc)}"
        ) from exc
    if invariant_warnings:
        report["invariant_warnings"] = sorted(
            redact_outbound_text(warning) for warning in invariant_warnings
        )
        for warning in report["invariant_warnings"]:
            print(f"certify-only: warning: {warning}", file=sys.stderr, flush=True)
    cua_cert_path = output / "generic-harness" / "cua-certification.json"
    rl_eligible = True
    rl_blocked_reason: str | None = None
    if outcome is not None and not getattr(outcome, "rl_eligible", True):
        rl_eligible = False
        rl_blocked_reason = (
            getattr(outcome, "rl_blocked_reason", None) or "cua_certification_failed"
        )
    if cua_cert_path.is_file():
        try:
            cert_doc = json.loads(cua_cert_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cert_doc = {}
        checks = cert_doc.get("checks") if isinstance(cert_doc, dict) else None
        if (
            isinstance(checks, list)
            and checks
            and all(
                isinstance(c, dict) and c.get("detail") == "live_site" for c in checks
            )
        ):
            rl_eligible = False
            rl_blocked_reason = "live_site"
        elif isinstance(cert_doc, dict) and cert_doc.get("certified") is not True:
            rl_eligible = False
            rl_blocked_reason = rl_blocked_reason or "cua_certification_failed"
        stamp_certified_bundle_rl_eligibility(
            output, rl_eligible=rl_eligible, rl_blocked_reason=rl_blocked_reason
        )
    elif not rl_eligible:
        stamp_certified_bundle_rl_eligibility(
            output, rl_eligible=False, rl_blocked_reason=rl_blocked_reason
        )
    if getattr(args, "prove_scenarios", False):
        _prove_scenarios(
            output,
            getattr(args, "deadline_at", None),
            agent_document=getattr(args, "agent_document", None),
        )
    _write_rl_serve_data(output, getattr(outcome, "drivable", outcome))
    try:
        # Written before sealing: the platform's fill gate keys on the sealed certificate.
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        rl_serve_path.unlink(missing_ok=True)
        _discard_certify_report(report_path)
        raise RuntimeValidationError(
            "environment",
            f"Certify-only could not write {CERTIFY_REPORT}: {_one_line(exc)}",
        ) from exc
    try:
        bundle_output.parent.mkdir(parents=True, exist_ok=True)
        # Only the exact bytes validation froze; never a fresh compile.
        sealed = _reuse_certified_bundle(
            source=source, job=runtime_job, authoring=output, output=bundle_output
        )
    except Exception as exc:
        _discard_certify_report(report_path)
        raise RuntimeValidationError(
            "bundle", f"Certified bundle could not be sealed: {_one_line(exc)}"
        ) from exc
    if sealed is None:
        _discard_certify_report(report_path)
        raise RuntimeValidationError(
            "bundle", "Certify-only: validation left no certified bundle to seal"
        )
    return 0


SCENARIO_PROOFS = "scenario-proofs.json"


def _prove_only(args: argparse.Namespace) -> int:
    """Prove the cases of a certified pair, `--keys` or every one, into `SCENARIO_PROOFS`: first on the
    pair's sealed runtime for the tools a running server serves, then offline. Certifies nothing,
    calls no model and never fails: a case the live pass did not reach is recorded unplayed, which `prove_suite` reads."""
    output = args.output.resolve()
    keys = (
        {one.strip() for one in args.keys.split(",") if one.strip()}
        if args.keys is not None
        else None
    )
    if args.target_secrets is not None:
        # A one-shot provider credential; proving never uses it.
        args.target_secrets.unlink(missing_ok=True)
    live_proof.forget_live(output, keys)
    # The offline pass after it keeps its own margin before the deadline.
    until = (
        args.deadline_at - 2 * prove_suite.DEADLINE_MARGIN_SECONDS
        if args.deadline_at is not None
        else None
    )
    try:
        job = HarnessJob.model_validate_json(args.job.read_text(encoding="utf-8"))
        live = asyncio.run(
            authoring_runtime_validation.prove_on_sealed_runtime(
                job, args.source.resolve(), output, keys=keys, until=until
            )
        )
        print(
            f"prove-only: {live_proof.live_summary(live)}", file=sys.stderr, flush=True
        )
    except Exception as exc:  # noqa: BLE001 - live proofs only add evidence
        from .proofs import proof_key
        from .scenario_tools import load_scenarios

        why = redact_outbound_text(_one_line(exc))
        print(f"prove-only: live proofs not run: {why}", file=sys.stderr, flush=True)
        # No case was played: those whose steps only the live runtime could run are not proved (`prove_suite`).
        asked = (
            keys
            if keys is not None
            else {proof_key(one) for one in load_scenarios(output)}
        )
        live_proof.write_unplayed(output, {key: why for key in asked})
    prove_suite.prove_suite(
        output,
        output / SCENARIO_PROOFS,
        deadline_at=args.deadline_at,
        keys=keys,
        agent_document=args.agent_document,
    )
    return 0


def _prove_scenarios(
    output: Path,
    deadline_at: float | None,
    *,
    stage: str = "certify-only",
    agent_document: Path | None = None,
) -> None:
    """Prove every scenario on this authoring tree into `SCENARIO_PROOFS`, with what the validation just played on the
    live runtime applied as `--prove-only` applies it (nothing is played again); never fails the build or certify."""
    try:
        prove_suite.prove_suite(
            output,
            output / SCENARIO_PROOFS,
            deadline_at=deadline_at,
            agent_document=agent_document,
            # A build just wrote the suite, so each case's controls are judged against it, as a submit judges them.
            judge_case_goals=stage == "build",
        )
    except Exception as exc:  # noqa: BLE001 - a missing proofs file reads as "no new proofs"
        print(
            f"{stage}: scenario proofs not written: {_one_line(exc)}",
            file=sys.stderr,
            flush=True,
        )


def _load_provider_import_profile(
    job: HarnessJob,
    secrets_path: Path | None,
    profile_cache_path: Path | None = None,
) -> dict[str, object] | None:
    source = provider_profile_source(job.agent)
    if source == "phone":
        # A dial-in number has no provider API to inspect. The supplied prompt is the only
        # behavioral source of truth; never pretend we discovered tools or implementation code.
        return {
            "provider": "phone",
            "modality": "voice",
            "phone_number": str(job.agent.config["phone_number"]),
            "system_prompt": str(job.agent.config["target_system_prompt"]),
            "tools": [],
        }
    if source == "livekit":
        if secrets_path is not None:
            secrets_path.unlink(missing_ok=True)
        return {
            "provider": "livekit",
            "modality": "voice",
            "agent_name": str(job.agent.config["agent_name"]),
            "system_prompt": str(job.agent.config["target_system_prompt"]),
            "tools": [],
        }
    if source is None:
        return None
    if profile_cache_path is not None and profile_cache_path.is_file():
        if secrets_path is not None:
            secrets_path.unlink(missing_ok=True)
        cached = json.loads(profile_cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            raise RuntimeError("provider_import_authoring_profile_invalid")
        return with_provider_tools(cached)
    if secrets_path is None:
        raise RuntimeError("provider_import_authoring_secrets_missing")
    try:
        values = json.loads(secrets_path.read_text(encoding="utf-8"))
    finally:
        # The provider credential is needed only for this read-only inspection. Remove the file
        # before any model session or source/environment process starts.
        secrets_path.unlink(missing_ok=True)
    if not isinstance(values, dict):
        raise RuntimeError("provider_import_authoring_secrets_invalid")
    connector = job.agent.connector.strip().lower()
    provider = "retell" if connector == "retell_chat" else connector
    secret_name = "VAPI_API_KEY" if provider == "vapi" else "RETELL_API_KEY"
    target_key = "assistant_id" if provider == "vapi" else "agent_id"
    profile = inspect_provider_target(
        provider,
        source_target_id=str(job.agent.config.get(target_key) or ""),
        api_key=str(values.get(secret_name) or ""),
        api_base_url=str(job.agent.config.get("provider_api_base_url") or "") or None,
        target_modality="chat" if connector == "retell_chat" else "voice",
    )
    if profile_cache_path is not None:
        profile_cache_path.write_text(
            json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return with_provider_tools(profile)


def agent_source_kind(job: HarnessJob, profile: dict[str, object] | None) -> str:
    """How authoring reads the agent: `provider`, `cua_endpoint`, `repo` or `spec`.

    Transport kinds such as ``archive`` and ``github`` describe how the platform acquired the
    source. Once extracted, they are repositories. A source-free connect-only provider or a
    remote ``cua_endpoint`` is the exception: neither has customer code in ``/work/source``.
    """
    from .browser_environment import remote_cua_surface

    if job.source.kind is SourceKind.WEBSITE:
        return "website"
    if (
        job.source.kind is SourceKind.PROVIDER
        and job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
        and profile is not None
    ):
        return "provider"
    if remote_cua_surface(job) is not None:
        return "cua_endpoint"
    kind = str(job.metadata.get("source_kind") or "repo")
    return kind if kind in {"repo", "spec"} else "repo"


def build_deadline(args: argparse.Namespace, started: float) -> float:
    """When this build is stopped, in epoch seconds: the job's own deadline when it gives one, else its start plus the
    build's time budget (`ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS`)."""
    from .chat_call_runner import _build_budget_seconds

    given = getattr(args, "deadline_at", None)
    return float(given) if given is not None else started + _build_budget_seconds()


def _await_harness(output: Path) -> int:
    """Wait while the conversation's harness builds the environment in this sandbox."""
    from . import input_requests
    from .input_needed import EXIT_NEEDS_INPUT, INPUT_NEEDED_FILE, read_input_needed

    finished = output / ".futureagi-build-finished.json"
    deadline = time.monotonic() + int(
        os.environ.get("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS") or 3300
    )
    max_extension = float(
        input_requests.MAX_QUESTIONS_PER_BUILD * input_requests.MAX_WARM_SECONDS
    )
    extended = 0.0
    while time.monotonic() < deadline:
        # The failure wins: a build that was refused and also finished is still refused.
        if (output / FAILURE_FILE).is_file():
            print(failure_message(output), file=sys.stderr)
            return EXIT_REFUSED
        if (output / INPUT_NEEDED_FILE).is_file():
            request = read_input_needed(output)
            summary = request.summary if request is not None else "Additional input is required."
            print(f"input_needed: {summary}", file=sys.stderr, flush=True)
            return EXIT_NEEDS_INPUT
        if finished.is_file():
            return 0
        waiting = input_requests.REQUEST_PATH.exists()
        started = time.monotonic()
        time.sleep(5)
        if (waiting or input_requests.REQUEST_PATH.exists()) and extended < max_extension:
            step = max(5.0, time.monotonic() - started)
            delta = min(step, max_extension - extended)
            deadline += delta
            extended += delta
    print("the harness did not finish the build in time", file=sys.stderr)
    return 1


def _review_while_writing(
    job: HarnessJob, source: Path, output: Path, done: threading.Event
) -> None:
    """Run the source data review against the saved world while the harness writes scenarios.

    Best effort: whatever it does not finish, validation reviews exactly as before."""
    from .authoring_runtime_validation import (
        RuntimeValidationError,
        early_readiness_refusal,
        validate_once,
    )
    from .contract import holds_no_business_state
    from .source_data_invariants import review_while_writing, world_digest
    from .understand import load as load_contract
    from .world.snapshot import saved as world_saved

    failures: dict[str, int] = {}
    probed_worlds: set[str] = set()
    last_unlogged_error: str | None = None
    while not done.is_set():
        if not world_saved(output):
            time.sleep(5)
            continue
        contract = load_contract(output)
        if (
            contract is None
            or holds_no_business_state(contract)
            or (
                contract.data_store
                and contract.data_store.kind.strip().lower() == "in_process"
            )
        ):
            if overlap_proof.enabled():
                overlap_proof.off_line("no stack is up while this world is written")
            return
        world_key = world_digest(output)
        if failures.get(world_key, 0) >= 2:
            time.sleep(5)
            continue
        changed: list[bool] = []
        try:
            print("early source data review: world saved, reviewing", flush=True)
            with tempfile.TemporaryDirectory(
                prefix="early-review-", dir=output.parent
            ) as root:
                # mkdtemp makes this 0700; a declared agent user must pass through it
                # (not list it), as in process_runtime._open_for_declared_users.
                Path(root).chmod(0o711)
                staging = Path(root) / "authoring"
                shutil.copytree(
                    output,
                    staging,
                    ignore=shutil.ignore_patterns(
                        ".claude", "scenarios", "environment-bundle"
                    ),
                )
                (staging / "scenarios").mkdir()

                async def review(world, endpoints):
                    changed.append(
                        await review_while_writing(
                            source,
                            output,
                            world,
                            endpoints=endpoints,
                            world_key=world_key,
                            done=done,
                            expected=job.scenario_count,
                        )
                    )

                review._probe_readiness = world_key not in probed_worlds  # type: ignore[attr-defined]
                if overlap_proof.enabled():
                    # Saved cases are proved on spare instances of this stack while the rest are written.
                    review._overlap_output = output  # type: ignore[attr-defined]
                try:
                    asyncio.run(
                        validate_once(
                            job.model_copy(update={"scenario_count": 0}),
                            source,
                            staging,
                            review=review,
                        )
                    )
                except RuntimeValidationError as exc:
                    failure = early_readiness_refusal(
                        exc, job=job, source=source, authoring=staging
                    )
                    if failure is not None:
                        print(
                            f"early runtime readiness failed ({failure.code}): "
                            f"{failure.message}",
                            file=sys.stderr,
                            flush=True,
                        )
                        if overlap_proof.enabled():
                            overlap_proof.off_line(
                                f"early runtime readiness failed ({failure.code})"
                            )
                        write_failure_file(failure, output)
                        return
                    raise
                probed_worlds.add(world_key)
                last_unlogged_error = None
        except Exception as exc:  # noqa: BLE001 - validation reviews whatever this did not
            failures[world_key] = failures.get(world_key, 0) + 1
            if overlap_proof.enabled():
                reason = redact_outbound_text(_one_line(exc))[:200]
                if failures[world_key] == 2:
                    overlap_proof.off_line(reason)
                    last_unlogged_error = None
                else:
                    last_unlogged_error = reason
            note = output / "generic-harness" / "source-data-review-early-error.txt"
            try:
                note.parent.mkdir(parents=True, exist_ok=True)
                with note.open("a", encoding="utf-8") as handle:
                    handle.write(f"{type(exc).__name__}: {exc}"[:4000] + "\n")
            except OSError:
                pass
            time.sleep(30)
            continue
        if not any(changed):
            return
    if last_unlogged_error is not None and overlap_proof.enabled():
        overlap_proof.off_line(last_unlogged_error)


def _refuse_reviewed(output: Path, error: ReleaseError) -> int:
    write_failure_file(
        HarnessFailure(
            domain=FailureDomain.ENVIRONMENT,
            stage=HarnessStage.GENERATING_SCENARIOS,
            code=error.code,
            message=error.detail,
            retryable=error.retryable,
        ),
        output,
    )
    print(str(error), file=sys.stderr, flush=True)
    return EXIT_REFUSED


def _validation_resume_fallback(
    output_dir: Path, scenario_count: int, *, await_harness: bool
) -> tuple[str | None, int, int]:
    """Decide whether a ``validation`` resume can skip authoring or must finish authoring first.

    Returns ``(fallback_stage, written, wanted)``.  ``fallback_stage`` is ``None`` when the
    checkpoint already holds enough authored scenarios to enter validation directly; otherwise
    ``"scenarios"`` or ``"world"`` depending on whether a world snapshot is saved.
    """
    from .authoring_runtime_validation import supported_count
    from .world.snapshot import saved as world_saved

    if not (output_dir / "contract.json").is_file():
        raise RuntimeError(
            "resume_stage=validation requires contract.json in the checkpoint"
        )
    written = len(load_written(output_dir))
    wanted = max(1, supported_count(output_dir, scenario_count))
    if written >= wanted:
        return None, written, wanted
    if await_harness:
        raise RuntimeError(
            f"resume_stage=validation requires {wanted} authored scenarios "
            f"in the checkpoint; {written} are saved"
        )
    return ("scenarios" if world_saved(output_dir) else "world"), written, wanted


def main(argv: list[str] | None = None, *, validate_runtime: bool = False) -> int:
    started = time.time()
    parser = argparse.ArgumentParser()
    parser.add_argument("job", type=Path)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviewed-snapshot", type=Path)
    parser.add_argument(
        "--adjustments",
        type=Path,
        help="JSONL inbox for user corrections applied at safe stage boundaries",
    )
    parser.add_argument(
        "--target-secrets",
        type=Path,
        help="One-shot control-process secrets used to inspect an imported provider target",
    )
    parser.add_argument(
        "--provider-profile-cache",
        type=Path,
        help="Control-owned sanitized profile reused across authoring retries",
    )
    parser.add_argument(
        "--await-harness",
        action="store_true",
        help="The conversation's harness builds the environment; wait for it to finish the build",
    )
    parser.add_argument(
        "--conversation-capabilities",
        type=Path,
        help="Conversation capability document for messages delivered to the current stage",
    )
    parser.add_argument(
        "--certify-only",
        action="store_true",
        help="Certify the assembled authoring directory and seal its bundle; author nothing",
    )
    parser.add_argument(
        "--bundle-output",
        type=Path,
        help="Directory the sealed bundle is written to in --certify-only mode",
    )
    parser.add_argument(
        "--prove-scenarios",
        action="store_true",
        help="With --certify-only: prove every scenario after validation and before sealing",
    )
    parser.add_argument(
        "--prove-only",
        action="store_true",
        help="Prove the certified pair's cases, on its sealed runtime where a tool can be played there; certify nothing",
    )
    parser.add_argument(
        "--keys",
        default=None,
        help="With --prove-only: comma-separated scenario keys to prove; default every one",
    )
    parser.add_argument(
        "--agent-document",
        type=Path,
        default=None,
        help="With --prove-scenarios or --prove-only: the agent version's agent.json; a case whose reference calls a "
        "tool it lacks is not kept",
    )
    parser.add_argument(
        "--deadline-at",
        type=float,
        default=None,
        help="Epoch seconds the validation job is stopped at; scenario proving keeps a margin before it",
    )
    reading = parser.add_mutually_exclusive_group()
    reading.add_argument(
        "--read-agent-only",
        action="store_true",
        help="Read the agent and leave its description in --output; build nothing",
    )
    reading.add_argument(
        "--find-agents",
        action="store_true",
        help="Find the agents in the source and leave their list in --output; build nothing",
    )
    parser.add_argument(
        "--seed-contract",
        type=Path,
        help="A reading's raw contract.json at /work/seed/contract.json; the build reuses it when it matches the job",
    )
    parser.add_argument(
        "--resume-stage",
        default=None,
        help=(
            "Resume an interrupted or parked build from a verified checkpoint stage "
            "(start, world, scenarios, validation, checks)"
        ),
    )
    parser.add_argument(
        "--user-inputs",
        type=Path,
        default=None,
        help="Optional non-secret JSON document carrying user answers supplied to resume the build",
    )
    args = parser.parse_args(argv)
    from .grounding import publish_source_root

    # A `file:` source may cite the agent's own source: every proof this process runs reads it from here.
    publish_source_root(args.source)
    raw_job = _job_document(args.job)
    publish_actors_switch(
        raw_job.get("metadata") if isinstance(raw_job.get("metadata"), dict) else None,
        hosted=raw_job.get("execution") == ExecutionMode.HOSTED.value,
    )
    if args.seed_contract is not None and (
        args.certify_only or args.read_agent_only or args.find_agents
    ):
        parser.error(
            "--seed-contract cannot be combined with --certify-only, --read-agent-only or --find-agents"
        )
    if args.prove_only:
        return _prove_only(args)
    if args.certify_only:
        if args.bundle_output is None:
            parser.error("--certify-only requires --bundle-output")
        from . import input_requests
        from .input_requests import AwaitingInput, EXIT_AWAITING_INPUT

        input_requests.clear_request()
        try:
            return _certify_only(args)
        except AwaitingInput as exc:
            print(f"awaiting input {exc.request.question_id}", flush=True)
            return EXIT_AWAITING_INPUT
    if args.read_agent_only:
        import logging
        from dataclasses import replace

        from .agent_reading import READ_AGENT
        from .reading_entry import run_reading_mode

        # The reading's start and progress lines are how live progress and start-up are observed,
        # and nothing else in this process sets up logging, so its INFO lines would otherwise be
        # dropped.
        for logger_name in ("fi.alk.harness.reading_entry", "fi.alk.harness.agent_reading"):
            reading_log = logging.getLogger(logger_name)
            reading_log.setLevel(logging.INFO)
            if not logging.getLogger().handlers and not reading_log.handlers:
                reading_log.addHandler(logging.StreamHandler())
        return run_reading_mode(
            replace(
                READ_AGENT,
                work=partial(
                    READ_AGENT.work, profile_cache=args.provider_profile_cache
                ),
            ),
            job_path=args.job,
            source=args.source.resolve(),
            output=args.output.resolve(),
        )
    if args.find_agents:
        from .agent_scan import FIND_AGENTS
        from .reading_entry import run_reading_mode

        return run_reading_mode(
            FIND_AGENTS,
            job_path=args.job,
            source=args.source.resolve(),
            output=args.output.resolve(),
        )

    raw_job = json.loads(args.job.read_text(encoding="utf-8"))
    try:
        raw_job, reviewed = prepare_reviewed_build(
            raw_job,
            workspace=args.output,
            source=args.source,
            snapshot=args.reviewed_snapshot,
            job_path=args.job,
        )
    except ReleaseError as exc:
        return _refuse_reviewed(args.output, exc)
    try:
        job = HarnessJob.model_validate(raw_job)
    except ValidationError as error:
        failure = non_github_folder_failure(error, raw_job)
        if failure is None:
            raise
        write_failure_file(failure, args.output.resolve())
        print(f"{failure.code}: {failure.message}", file=sys.stderr, flush=True)
        return EXIT_REFUSED
    if refuse_unusable_folder(
        args.source.resolve(), job.source.subfolder, args.output.resolve()
    ):
        return EXIT_REFUSED
    from .scenario import seed_used_keys

    # A build or rebuild of an environment that had scenarios never gives a new one a key it gave before.
    seed_used_keys(args.output.resolve(), job.metadata)
    from .browser_environment import job_failure

    sites_failure = job_failure(job.metadata)
    if sites_failure is not None:
        write_failure_file(sites_failure, args.output.resolve())
        print(
            f"{sites_failure.code}: {sites_failure.message}",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_REFUSED
    from .seed_contract import SEED_ACCEPTED

    # Website URL builds run the deterministic URL capture pipeline in `_auto` rather than
    # waiting on the code-agent conversation harness, even when `--await-harness` is supplied.
    await_harness = bool(args.await_harness) and job.source.kind is not SourceKind.WEBSITE
    # Cleared before the seed checks: a mark an earlier command left must not pass for this one's yes.
    (args.output / SEED_ACCEPTED).unlink(missing_ok=True)
    if args.seed_contract is not None:
        if await_harness:
            from .seed_contract import validate_seed

            refused = validate_seed(args.seed_contract, args.output)
            if refused is not None:
                return refused
        else:
            print(
                "seed contract: not used; only a build the conversation's harness runs takes one",
                file=sys.stderr,
            )
    # Before anything is installed: the contract this build starts from may need what the job
    # doesn't give. A reading made in this build is checked once it is saved.
    starting_seed = (
        args.seed_contract
        if args.seed_contract is not None and await_harness
        else None
    )
    starting = _starting_environment_failure(
        job,
        args.output.resolve(),
        starting_seed,
    )
    if starting is None:
        starting = _starting_source_manifest_failure(
            job,
            args.output.resolve(),
            starting_seed,
            args.source.resolve(),
        )
    if starting is not None:
        write_failure_file(starting, args.output.resolve())
        print(f"{starting.code}: {starting.message}", file=sys.stderr, flush=True)
        return EXIT_REFUSED
    if args.seed_contract is not None and await_harness:
        from .seed_contract import mark_seed_accepted

        mark_seed_accepted(args.output)
    broker_socket = initialize_hosted_compose(job, args.source.resolve())
    if broker_socket is not None:
        os.environ["ALK_COMPOSE_BROKER_SOCKET"] = str(broker_socket)
    profile = _load_provider_import_profile(
        job, args.target_secrets, args.provider_profile_cache
    )
    source_kind = agent_source_kind(job, profile)
    source_free_provider = source_kind == "provider"

    from .input_needed import (
        clear_input_needed,
        load_user_inputs,
        normalize_resume_stage,
        user_inputs_guidance,
    )

    resume_stage = (
        normalize_resume_stage(args.resume_stage)
        if args.resume_stage is not None
        else None
    )
    output_dir = args.output.resolve()
    if resume_stage is not None:
        clear_input_needed(output_dir)
        (output_dir / FAILURE_FILE).unlink(missing_ok=True)
        if resume_stage in ("start", "world", "scenarios"):
            (output_dir / ".futureagi-build-finished.json").unlink(missing_ok=True)
    resumed_user_inputs = load_user_inputs(args.user_inputs)
    extra_user_guidance = user_inputs_guidance(resumed_user_inputs)

    async def runtime_readiness(candidate_job, source, authoring):
        from .authoring_runtime_validation import (
            RuntimeValidationError,
            validate_and_repair,
        )

        try:
            await validate_and_repair(
                candidate_job, source, authoring, readiness_only=True
            )
        except RuntimeValidationError as exc:
            if exc.failure is not None:
                write_failure_file(exc.failure, authoring)
            raise

    namespace = argparse.Namespace(
        path=str(args.source.resolve()),
        name=str(job.metadata.get("agent_name") or args.source.name),
        kind=source_kind,
        out=str(output_dir),
        count=job.scenario_count,
        interactive=False,
        model=None,
        guidance=[*job.authoring_guidance(), *extra_user_guidance],
        adjustments_path=str(args.adjustments) if args.adjustments else None,
        conversation_capabilities_path=(
            str(args.conversation_capabilities)
            if args.conversation_capabilities
            else None
        ),
        authoring_only=True,
        runtime_readiness=runtime_readiness
        if validate_runtime and reviewed is None
        else None,
        run_model=None,
        job=job,
        provider_profile=profile if source_free_provider else None,
        reviewed=reviewed,
        target_secrets=str(args.target_secrets) if args.target_secrets else None,
        resume_stage=resume_stage,
    )
    previous_profile_path = os.environ.get(PROVIDER_IMPORT_PROFILE_PATH_ENV)
    with tempfile.TemporaryDirectory(prefix="alk-provider-profile-") as temporary:
        if profile is not None:
            profile_path = Path(temporary) / "provider-import-profile.json"
            profile_path.write_text(
                json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.environ[PROVIDER_IMPORT_PROFILE_PATH_ENV] = str(profile_path)
        early = threading.Event()
        reviewer = None
        if (
            await_harness
            and resume_stage != "validation"
            and validate_runtime
            and reviewed is None
            and job.metadata.get("generic_harness_v1") is True
            and not source_free_provider
            and source_kind != "cua_endpoint"
            and job.source.kind not in (SourceKind.PROVIDER, SourceKind.WEBSITE)
        ):
            reviewer = threading.Thread(
                target=_review_while_writing,
                args=(job, args.source.resolve(), args.output.resolve(), early),
                name="early-source-data-review",
                daemon=True,
            )
            reviewer.start()
        from . import input_requests
        from .input_requests import AwaitingInput, EXIT_AWAITING_INPUT, InputPolicy

        if not await_harness:
            input_requests.clear_request()

        skipped_authoring = False
        try:
            try:
                if resume_stage == "validation":
                    fallback_stage, written, wanted = _validation_resume_fallback(
                        output_dir,
                        job.scenario_count,
                        await_harness=await_harness,
                    )
                    if fallback_stage is None:
                        skipped_authoring = True
                        status = 0
                    else:
                        print(
                            f"resume_stage=validation: {written}/{wanted} authored scenarios "
                            f"saved; resuming authoring from {fallback_stage}",
                            file=sys.stderr,
                            flush=True,
                        )
                        namespace.resume_stage = fallback_stage
                        with input_requests.use_input_policy(InputPolicy.from_job(job)):
                            status = asyncio.run(_auto(namespace))
                elif await_harness:
                    status = _await_harness(output_dir)
                else:
                    with input_requests.use_input_policy(InputPolicy.from_job(job)):
                        status = asyncio.run(_auto(namespace))
                if status == 0 and reviewed is not None:
                    reviewed.check_complete(load_written(args.output), args.output)
            except ReleaseError as exc:
                return _refuse_reviewed(args.output, exc)
            finally:
                early.set()
                if reviewer is not None:
                    reviewer.join()
            if status == 0 and validate_runtime:
                from .authoring_runtime_validation import (
                    RuntimeValidationError,
                    validate_and_repair,
                )
                from .understand import load as load_contract

                if reviewed is None:
                    _persist_authored_scenario_count(args.job, job, args.output.resolve())
                runtime_job = HarnessJob.model_validate_json(args.job.read_text())
                input_requests.merge_job_input_state(job, runtime_job)
                if profile is not None:
                    (args.output / "provider-import-profile.json").write_text(
                        json.dumps(profile) + "\n", encoding="utf-8"
                    )
                validation_options = {}
                if reviewed is not None:
                    from .authoring_runtime_validation import validate_once
                    from .repair_controller import RepairBudgets, RepairController

                    async def refuse_reviewed_repair(phase, guidance):
                        raise RuntimeValidationError(
                            phase, "Reviewed-source certification cannot repair approved content. " + guidance
                        )

                    # Review approval freezes the authored inputs, not the obligation to certify
                    # them. Author missing invariant evidence here; readiness may only reuse it.
                    validation_options = {
                        "validate": partial(validate_once, preserve_authored=True),
                        "repair": refuse_reviewed_repair,
                        "controller": RepairController(
                            RepairBudgets(
                                compiler_candidates=0,
                                runtime_patches=0,
                                environment_patches=0,
                                scenario_patches=0,
                                held_case_rounds=0,
                            )
                        ),
                    }
                from .browser_environment import remote_cua_surface

                if (
                    reviewed is None
                    and (await_harness or skipped_authoring)
                    and runtime_job.metadata.get("generic_harness_v1") is True
                    and runtime_job.source.kind not in (SourceKind.PROVIDER, SourceKind.WEBSITE)
                    and remote_cua_surface(runtime_job) is None
                ):
                    try:
                        contract = load_contract(args.output.resolve())
                    except (OSError, ValueError):
                        contract = None  # full validation reports an unreadable contract, as before
                    if contract is not None and contract.modality != "voice":
                        # The conversation's harness replaces _auto, so its runtime_readiness stage — the
                        # only place a wrong connection declaration may be repaired — must run here,
                        # before certification.
                        asyncio.run(
                            runtime_readiness(
                                runtime_job,
                                args.source.resolve(),
                                args.output.resolve(),
                            )
                        )
                try:
                    outcome = asyncio.run(
                        validate_and_repair(
                            runtime_job,
                            args.source.resolve(),
                            args.output.resolve(),
                            deadline_at=build_deadline(args, started),
                            **validation_options,
                        )
                    )
                except RuntimeValidationError as exc:
                    if exc.failure is not None:
                        write_failure_file(exc.failure, args.output.resolve())
                    raise
                # A fresh build shows each case's verdict from the live runtime it was just played on.
                _prove_scenarios(args.output.resolve(), None, stage="build")
                _write_rl_serve_data(
                    args.output.resolve(), getattr(outcome, "drivable", outcome)
                )
        except AwaitingInput as exc:
            print(f"awaiting input {exc.request.question_id}", flush=True)
            return EXIT_AWAITING_INPUT
        finally:
            if previous_profile_path is None:
                os.environ.pop(PROVIDER_IMPORT_PROFILE_PATH_ENV, None)
            else:
                os.environ[PROVIDER_IMPORT_PROFILE_PATH_ENV] = previous_profile_path
    if status == 0:
        if reviewed is None:
            _persist_authored_scenario_count(args.job, job, args.output.resolve())
        if profile is not None:
            (args.output.resolve() / "provider-import-profile.json").write_text(
                json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
