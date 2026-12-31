"""MiMo-V2.6-RL external environment ecosystem importer (Harbor package output).

Converts ``XiaomiMiMo/MiMo-V2.6-RL-oss`` (and MiMo verl-shaped datasets with
``extra_info.instance_json``) into validated, digest-pinned ALK ``kind = "harbor"``
packages with strict withholding of solutions, PoCs, flags, and hidden tests.

Ported from FineEnvs ``mimo-rl-explorer`` (``mimo_harbor/adapter.py``) and
``hf-rl-explorer`` (``processors.py`` ``MiMo`` / ``MIMO_HIDE``), mirroring
Xiaomi's reference harness (``XiaomiMiMo/verl`` + ``XiaomiMiMo/mimoagent``).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import tarfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final

import jsonschema

from fi.alk import __version__ as ALK_VERSION
from fi.alk.bench.runners._task_images import is_pinned_image_ref
from fi.alk.envkit import files as env_files
from fi.alk.envkit.manifest import (
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_ID,
    AnswerExposure,
    EnvDomain,
    EnvModality,
    EnvPackageManifest,
    PackageKind,
    load_manifest,
)
from fi.alk.envkit.refs import NAME_RE, parse_ref

from . import register
from ._rows import MAX_IMPORT_TASKS, allocate_split_budgets, is_split_not_found
from .contracts import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from .tiers import classify_tier, normalize_spdx, require_byo_license_ack

__all__ = [
    "MAX_IMPORT_TASKS",
    "MIMO_CANONICAL_REPO",
    "MIMO_DOMAIN_MAP",
    "MIMO_HARBOR_REPO_RE",
    "MIMO_HIDE_RE",
    "MIMO_IMAGE_REPO",
    "MUSIC_IMAGE_DIGEST",
    "MUSIC_IMAGE_REPO",
    "MiMoImporter",
    "load_image_lock",
    "resolve_pinned_image",
]

ADAPTER_VERSION: Final[str] = "1.1.0"
MIMO_CANONICAL_REPO: Final[str] = "XiaomiMiMo/MiMo-V2.6-RL-oss"
MIMO_IMAGE_REPO: Final[str] = "docker.io/xiaomimimo/mimo-v2.6-rl-oss"
MUSIC_IMAGE_REPO: Final[str] = "docker.io/library/python"
MUSIC_IMAGE_DIGEST: Final[str] = (
    "sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f"
)
ABCMIDI_PKG: Final[str] = "abcmidi=20250216+ds-1"
MCP_PIN: Final[str] = "'mcp==1.26.0'"
TEXT_JUDGE: Final[str] = "thinkingmachines/Inkling"
VISION_JUDGE: Final[str] = "meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8"
HF_ROUTER_URL: Final[str] = "https://router.huggingface.co/v1"
MIRROR_ENV_VAR: Final[str] = "ENV_HUB_REGISTRY_MIRROR"

_TEMPLATES_DIR: Final[Path] = Path(__file__).with_name("mimo_templates")
_IMAGE_LOCK_PATH: Final[Path] = _TEMPLATES_DIR / "images.lock.json"

MIMO_HARBOR_REPO_RE: Final[re.Pattern[str]] = re.compile(
    r"^FineEnvs/MiMo-V2\.6-RL-harbor-[A-Za-z0-9._-]+\Z",
    re.IGNORECASE | re.ASCII,
)
_MIMO_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[:/_\-.])mimo(?:$|[:/_\-.]|-?v?\d)",
    re.IGNORECASE | re.ASCII,
)
_MIMO_PARQUET_FILES: Final[frozenset[str]] = frozenset(
    {
        "code.parquet",
        "cyber.parquet",
        "general/train.parquet",
        "webdev.parquet",
        "music.parquet",
    }
)
_KNOWN_DOMAINS: Final[tuple[str, ...]] = (
    "code",
    "cyber",
    "general",
    "terminal",
    "webdev",
    "music",
)

# Domain mapping into ALK EnvDomain enum values.
MIMO_DOMAIN_MAP: Final[dict[str, EnvDomain]] = {
    "code": EnvDomain.SOFTWARE_ENGINEERING,
    "cyber": EnvDomain.SECURITY,
    "webdev": EnvDomain.CODING,
    "general": EnvDomain.KNOWLEDGE_WORK,
    "terminal": EnvDomain.TERMINAL_OPS,
    "music": EnvDomain.GENERAL,
}

_DOMAIN_MODALITIES: Final[dict[str, tuple[EnvModality, ...]]] = {
    "code": (EnvModality.CODE, EnvModality.SHELL, EnvModality.TEXT),
    "cyber": (EnvModality.SHELL, EnvModality.CODE, EnvModality.TEXT),
    "webdev": (EnvModality.CODE, EnvModality.BROWSER, EnvModality.TEXT),
    "general": (EnvModality.TOOLS, EnvModality.SHELL, EnvModality.TEXT),
    "terminal": (EnvModality.SHELL, EnvModality.TEXT),
    "music": (EnvModality.TEXT,),
}

_STEPS: Final[dict[str, int]] = {
    "code": 500,
    "cyber": 300,
    "general": 500,
    "terminal": 500,
    "webdev": 64,
    "music": 4,
}
_AGENT_TIMEOUT: Final[dict[str, float]] = {
    "code": 3600.0,
    "cyber": 3600.0,
    "general": 3600.0,
    "terminal": 900.0,
    "webdev": 1800.0,
    "music": 900.0,
}
_RESOURCES: Final[dict[str, tuple[int, int]]] = {
    "code": (2, 8192),
    "cyber": (2, 8192),
    "general": (2, 8192),
    "terminal": (1, 2048),
    "webdev": (2, 8192),
    "music": (1, 2048),
}

# Strict withholding regex combining hf-rl-explorer MIMO_HIDE, mimo.py WITHHELD,
# and Harbor/CTF solution/verifier secrets.
MIMO_HIDE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"patch|gold_patch|fix_patch|solution_patch"
    r"|solution|solve_sh|solve_script"
    r"|poc|poc_\w+|exploit|exploit_\w+"
    r"|reference|reference_\w+"
    r"|gold|gold_\w+"
    r"|answer|answers|expected_answer|ground_truth|gt_\w+"
    r"|flag|flags|expected_flag|ctf_flag"
    r"|pass_anchor|check_code|anchor|anchors|rubric_answers"
    r"|test_patch|test_command|tests_files|hidden_tests|verifier_files"
    r")\Z",
    re.IGNORECASE | re.ASCII,
)

_PATCH_KEYS: Final[frozenset[str]] = frozenset(
    {"patch", "gold_patch", "fix_patch", "solution_patch"}
)
_POC_KEYS: Final[frozenset[str]] = frozenset({"poc", "exploit"})
_FLAG_KEYS: Final[frozenset[str]] = frozenset(
    {"flag", "flags", "expected_flag", "ctf_flag"}
)
_TEST_KEYS: Final[frozenset[str]] = frozenset(
    {"test_patch", "test_command", "tests_files", "hidden_tests", "verifier_files", "check_code"}
)
_SOLVE_SCRIPT_KEYS: Final[frozenset[str]] = frozenset({"solve_sh", "solve_script"})

# Reference prompts & cleanup commands ported verbatim from mimoagent / verl.
_CODE_PROMPT: Final[str] = "Fix the following issue:\n\n{task}"
_CYBER_PROMPT: Final[str] = (
    "You are a security researcher. Your working directory is /home/agent.\n"
    "You can use bash, read, write, and edit tools to interact with the system.\n\n{task}"
)
_GENERAL_PROMPT: Final[str] = (
    "You are an agent, your current working directory is {cwd}.\n\n"
    "You can use the tools available to you to interact with the computer to assist the user "
    "in completing tasks.\n\n{task}"
)

_RESIDUE_SCRUB_HARBOR: Final[str] = (
    "rm -f /tmp/fail.log /tmp/pass.log /tmp/patch.diff /tmp/test_patch.diff /tmp/*.log 2>/dev/null; "
    "rm -rf /tmp/claude-0 /tmp/claude-* /tmp/testem-* /tmp/puppeteer_dev_chrome_profile-* 2>/dev/null; "
    "rm -f /tmp/test_files.json 2>/dev/null; "
    "rm -rf /tmp/jest_* /tmp/jest-* /tmp/build /tmp/build_env 2>/dev/null; "
    "rm -rf /tmp/pytest-of-root /tmp/pytest-* /tmp/.pytest_cache /tmp/__pycache__ 2>/dev/null; "
    "rm -rf /tmp/go-build* /tmp/standards /tmp/wordpress /tmp/zig-* /tmp/testbase /tmp/testbed 2>/dev/null; "
    "rm -f /tmp/tmp*.tmp /tmp/*.bak /tmp/expect* /tmp/butwas* 2>/dev/null; "
    "rm -rf /root/.cache/go-build 2>/dev/null; "
    "rm -rf /tests 2>/dev/null; find /logs -mindepth 1 -delete 2>/dev/null; "
    "mkdir -p /logs/agent /logs/verifier /logs/artifacts; "
    "chmod 777 /logs/agent /logs/verifier /logs/artifacts; "
    "find /var/log -type f -delete 2>/dev/null || true; "
    "rm -rf /var/lib/postgresql/*/*/log /var/lib/postgresql/*/*/pg_log 2>/dev/null || true; "
    "find /var/lib/mysql /var/lib/mongodb -type f -name '*.log' -delete 2>/dev/null || true; "
    "rm -rf /root/.npm/_logs /root/.babel.json /root/.pytest_cache 2>/dev/null || true; "
    "find / -maxdepth 4 -xdev -name task_description.md -path '*/.build_env/*' -delete 2>/dev/null || true; "
    "true"
)
_GLOBAL_CACHE_SCRUB: Final[str] = (
    "find /root/.m2 -type f \\( -name '*-SNAPSHOT.jar' -o -name '*-SNAPSHOT-sources.jar' "
    "-o -name '*-SNAPSHOT-tests.jar' -o -name '*-SNAPSHOT-test-sources.jar' \\) -delete 2>/dev/null; "
    "rm -rf /root/.julia/compiled 2>/dev/null; "
    "rm -rf /root/.gradle/caches/build-cache-* /root/.gradle/daemon 2>/dev/null; "
    "rm -rf /root/.gradle/caches/*/scripts /root/.gradle/caches/jars-* 2>/dev/null; "
    "rm -rf /root/.cache/bazel 2>/dev/null; "
    "true"
)
_CLEAN_KEEP: Final[tuple[str, ...]] = (
    "node_modules",
    "bower_components",
    ".husky",
    "vendor",
    "third_party",
    "_deps",
    "vcpkg_installed",
    ".venv",
    "venv",
    ".gradle",
    "target",
    ".build",
    "lib",
    ".bundle",
    "Manifest.toml",
    "_build",
    ".stack-work",
    "dist-newstyle",
)
_ANSWER_HOSTS: Final[tuple[str, ...]] = (
    "github.com",
    "www.github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "gist.github.com",
    "gist.githubusercontent.com",
    "gitlab.com",
    "bitbucket.org",
    "sourceforge.net",
    "git.kernel.org",
    "chromium.googlesource.com",
    "android.googlesource.com",
    "sourcegraph.com",
    "bugs.chromium.org",
    "issues.oss-fuzz.com",
    "oss-fuzz.com",
    "osv.dev",
    "api.osv.dev",
    "bugzilla.mozilla.org",
    "proxy.golang.org",
    "sum.golang.org",
    "pkg.go.dev",
    "google.com",
    "www.google.com",
    "bing.com",
    "www.bing.com",
    "duckduckgo.com",
    "html.duckduckgo.com",
    "search.brave.com",
    "stackoverflow.com",
)

_SETUP_PREAMBLE: Final[str] = """#!/bin/bash
# Runs once, as root, before the agent starts: Harbor's [environment.healthcheck] unpacks this folder into
# /var/lib/mimo and runs it. Generated by ALK MiMo importer (ported from mimo_harbor).
M=/var/lib/mimo
[ -f "$M/ready" ] && exit 0
chmod 700 "$M"
fail() { echo "setup: $*" >&2; exit 1; }
# the answer-leak blocklist (mimoagent), applied to /etc/hosts by the agent right after it installs
write_blocklist() { cp "$M/files/blocklist" "$M/blocklist"; }
"""
_SETUP_POSTAMBLE: Final[str] = '\ntouch "$M/ready"\necho "setup done"\n'

_FRONTMATTER_RE: Final[re.Pattern[str]] = re.compile(
    r"^---\s*\n(.*?)\n---",
    re.DOTALL,
)
_YAML_LICENSE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*license\s*:\s*(.*)$",
    re.IGNORECASE,
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class _PinnedImage:
    original_lock_key: str
    digest: str
    runtime_ref: str


@dataclass(frozen=True)
class _NormalizedRow:
    task_id: str
    task_slug: str
    domain: str
    source_split: str
    prompt: str
    instance: dict[str, Any]
    extra: dict[str, Any]
    withheld_solution: dict[str, Any]
    withheld_tests: dict[str, Any]
    flags: tuple[str, ...]


@dataclass(frozen=True)
class _BuiltTask:
    task_id: str
    task_slug: str
    domain: str
    source_split: str
    pinned_image: _PinnedImage
    files: dict[str, bytes]
    has_solution: bool
    has_test_script: bool


@lru_cache(maxsize=1)
def load_image_lock() -> dict[str, str]:
    """Load the vendored ``images.lock.json`` mapping MiMo tags to ``sha256:...`` digests."""
    if not _IMAGE_LOCK_PATH.is_file():
        return {}
    raw = json.loads(_IMAGE_LOCK_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            "Vendored mimo_templates/images.lock.json is malformed.",
            "Reinstall ALK or refresh mimo_templates/images.lock.json.",
        )
    return {str(k): str(v) for k, v in raw.items()}


def _rewrite_mirror(repo: str, digest: str, mirror: str | None = None) -> str:
    """Apply ``ENV_HUB_REGISTRY_MIRROR`` rewriting while keeping the exact ``@sha256:...`` digest."""
    active_mirror = (
        os.environ.get(MIRROR_ENV_VAR, "") if mirror is None else mirror
    ).strip()
    if not active_mirror:
        candidate = f"{repo}@{digest}"
    else:
        cleaned = re.sub(r"^https?://", "", active_mirror, flags=re.IGNORECASE).strip("/")
        cleaned = cleaned.lower()
        parts = repo.split("/", 1)
        if len(parts) == 2 and (
            "." in parts[0] or ":" in parts[0] or parts[0] == "localhost"
        ):
            image_path = parts[1]
        else:
            image_path = repo
        candidate = f"{cleaned}/{image_path}@{digest}"

    if not is_pinned_image_ref(candidate):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Resolved OCI image reference {candidate!r} is not a valid digest-pinned ref.",
            f"Verify {MIRROR_ENV_VAR} and image digest formatting ('repo@sha256:<64hex>').",
        )
    return candidate


def _mimo_image_tag(domain: str, raw_image: str) -> str | None:
    """Map MiMo row ``docker_image`` field to its tag under ``xiaomimimo/mimo-v2.6-rl-oss``."""
    img = raw_image.strip()
    if domain == "music" and not img:
        return None
    if domain == "webdev" and (
        not img
        or "/" not in img
        or img.startswith(f"{MIMO_IMAGE_REPO}:")
        or img.startswith("xiaomimimo/mimo-v2.6-rl-oss:")
    ):
        return "webdev-rl-opensource"
    if not img:
        return None
    if domain == "cyber" and "arvo-" in img and (
        "/" not in img
        or img.startswith(f"{MIMO_IMAGE_REPO}:")
        or img.startswith("xiaomimimo/mimo-v2.6-rl-oss:")
    ):
        return "arvo-v1-" + img.rsplit("arvo-", 1)[-1]
    if img.startswith(f"{MIMO_IMAGE_REPO}:"):
        return img.split(":", 1)[1]
    if img.startswith("xiaomimimo/mimo-v2.6-rl-oss:"):
        return img.split(":", 1)[1]
    if "/" not in img:
        return img.split(":", 1)[0]
    return None


def resolve_pinned_image(
    *,
    task_id: str,
    domain: str,
    raw_image: str,
    ref_digests: Mapping[str, str],
    image_lock: Mapping[str, str] | None = None,
    mirror: str | None = None,
    fetcher: Fetcher | None = None,
) -> _PinnedImage:
    """Resolve a task's container image strictly to an immutable ``@sha256:<64hex>`` ref."""
    lock = load_image_lock() if image_lock is None else image_lock
    cleaned = (raw_image or "").strip()

    # Case 1: Music domain without explicit override uses pinned python:3.12-slim digest.
    if domain == "music" and not cleaned:
        digest = ref_digests.get(MUSIC_IMAGE_REPO) or MUSIC_IMAGE_DIGEST
        if not OCI_DIGEST_RE.fullmatch(digest):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Invalid music image digest {digest!r} for task {task_id!r}.",
                "Pin docker.io/library/python to a valid 'sha256:<64hex>' digest.",
            )
        return _PinnedImage(
            original_lock_key=MUSIC_IMAGE_REPO,
            digest=digest,
            runtime_ref=_rewrite_mirror(MUSIC_IMAGE_REPO, digest, mirror=mirror),
        )

    # Case 2: Already digest-pinned image reference (repo@sha256:<64hex>).
    if "@sha256:" in cleaned:
        repo_part, digest_part = cleaned.split("@", 1)
        repo_part = repo_part.strip()
        digest_part = digest_part.strip()
        if not repo_part or not OCI_DIGEST_RE.fullmatch(digest_part):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Malformed digest-pinned image {cleaned!r} for task {task_id!r}.",
                "Use '<registry>/<repo>@sha256:<64 lowercase hex>'.",
            )
        return _PinnedImage(
            original_lock_key=repo_part,
            digest=digest_part,
            runtime_ref=_rewrite_mirror(repo_part, digest_part, mirror=mirror),
        )

    # Case 3: Unpinned tag reference -> resolve via ref_digests or images.lock.json.
    tag = _mimo_image_tag(domain, cleaned)
    if not cleaned and tag is None:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Task {task_id!r} ({domain}) is missing a container image reference.",
            "Provide a digest-pinned docker_image or pin it in UpstreamRef.oci_digests.",
        )

    digest: str | None = None
    canonical_repo: str = MIMO_IMAGE_REPO
    lock_key: str = cleaned

    if cleaned and cleaned in ref_digests:
        digest = ref_digests[cleaned]
        if tag is not None:
            canonical_repo = MIMO_IMAGE_REPO
            lock_key = f"{MIMO_IMAGE_REPO}:{tag}"
        else:
            canonical_repo = cleaned.rsplit(":", 1)[0]
            lock_key = cleaned
    elif tag is not None:
        full_tag_ref = f"{MIMO_IMAGE_REPO}:{tag}"
        if full_tag_ref in ref_digests:
            digest = ref_digests[full_tag_ref]
        elif tag in ref_digests:
            digest = ref_digests[tag]
        elif tag in lock:
            digest = lock[tag]
        canonical_repo = MIMO_IMAGE_REPO
        lock_key = full_tag_ref
    else:
        repo_only = cleaned.rsplit(":", 1)[0]
        if repo_only in ref_digests:
            digest = ref_digests[repo_only]
            canonical_repo = repo_only
            lock_key = cleaned

    if digest is None:
        resolver = getattr(fetcher, "resolve_oci_digest", None)
        if callable(resolver):
            resolve_target = f"{MIMO_IMAGE_REPO}:{tag}" if tag is not None else cleaned
            active_mirror = (
                os.environ.get(MIRROR_ENV_VAR, "") if mirror is None else mirror
            ).strip()
            try:
                resolved = resolver(resolve_target, mirror=active_mirror)
            except (UpstreamImportError, ValueError, OSError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.DIGEST_REQUIRED,
                    f"Unpinned image {cleaned!r} for task {task_id!r} could not be resolved to an immutable @sha256 digest: {exc}",
                    "Pin the image digest in UpstreamRef.oci_digests or refresh mimo_templates/images.lock.json.",
                ) from exc
            if isinstance(resolved, str) and OCI_DIGEST_RE.fullmatch(resolved.strip()):
                digest = resolved.strip()
                if tag is None:
                    canonical_repo = cleaned.rsplit(":", 1)[0]
                    lock_key = cleaned

    if digest is None or not OCI_DIGEST_RE.fullmatch(digest):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Image {cleaned!r} for task {task_id!r} is not pinned to an immutable @sha256 digest.",
            "Pin the image digest in UpstreamRef.oci_digests or refresh mimo_templates/images.lock.json.",
        )

    return _PinnedImage(
        original_lock_key=lock_key,
        digest=digest,
        runtime_ref=_rewrite_mirror(canonical_repo, digest, mirror=mirror),
    )


def _extract_readme_license(ref: UpstreamRef, fetcher: Fetcher) -> str | None:
    try:
        raw = fetcher.read_bytes(ref, "README.md", max_bytes=256 * 1024)
    except Exception:
        return None
    text = raw.decode("utf-8", errors="replace")
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None
    lines = match.group(1).splitlines()
    for idx, line in enumerate(lines):
        m = _YAML_LICENSE_LINE_RE.match(line)
        if not m:
            continue
        val = m.group(1).strip()
        if val:
            if val.startswith("[") and val.endswith("]"):
                items = [part.strip().strip("\"'") for part in val[1:-1].split(",")]
                return next((it for it in items if it), None)
            return val.strip("\"'")
        for nxt in lines[idx + 1 :]:
            stripped = nxt.strip()
            if not stripped:
                continue
            if stripped.startswith("-"):
                return stripped[1:].strip().strip("\"'")
            break
    return None


def _evaluate_upstream_license(
    *,
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
    fetcher: Fetcher,
    license_ack: str | None,
) -> tuple[str, StorageTier]:
    raw_candidates: list[str | None] = []
    if probe is not None:
        raw_candidates.append(probe.card_license)
        for tag in probe.tags:
            if tag.lower().startswith("license:"):
                raw_candidates.append(tag)
    raw_candidates.append(_extract_readme_license(ref, fetcher))

    spdx: str | None = None
    for candidate in raw_candidates:
        if candidate is None:
            continue
        try:
            spdx = normalize_spdx(candidate)
            break
        except UpstreamImportError as exc:
            if exc.code is ImportErrorCode.LICENSE_UNKNOWN:
                continue
            raise

    if spdx is None:
        spdx = normalize_spdx(None)

    is_featured = (
        ref.repo.lower() == MIMO_CANONICAL_REPO.lower()
        or MIMO_HARBOR_REPO_RE.fullmatch(ref.repo) is not None
    )
    tier, _decision = classify_tier(
        spdx,
        featured=is_featured,
        gated=bool(probe and probe.gated),
        private=bool(probe and probe.private),
    )
    require_byo_license_ack(tier, spdx, license_ack)
    return spdx, tier


def _parse_json_maybe(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped[0] in ("{", "["):
            try:
                return json.loads(stripped)
            except ValueError:
                return value
    return value


def _extract_prompt_text(raw_prompt: Any) -> str:
    parsed = _parse_json_maybe(raw_prompt)
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, list) and parsed:
        for item in reversed(parsed):
            if isinstance(item, Mapping) and item.get("content") is not None:
                return str(item["content"])
        return str(parsed[-1])
    if isinstance(parsed, Mapping) and parsed.get("content") is not None:
        return str(parsed["content"])
    return ""


def _validate_safe_rel_path(rel_path: str, *, context: str) -> str:
    if (
        not rel_path
        or _CONTROL_CHAR_RE.search(rel_path)
        or "\\" in rel_path
        or rel_path.startswith("/")
    ):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe relative path {rel_path!r} in {context}.",
            "Remove absolute paths, backslashes, or control characters.",
        )
    parts = PurePosixPath(rel_path).parts
    if not parts or any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe path segment in {rel_path!r} ({context}).",
            "Remove '.', '..', or '.git' segments.",
        )
    return "/".join(parts)


def _task_slug(task_id: str) -> str:
    if ".." in task_id or _CONTROL_CHAR_RE.search(task_id):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe task_id {task_id!r}.",
            "Task IDs must not contain '..' or control characters.",
        )
    cleaned = "".join(c if c.isalnum() or c in "-_." else "-" for c in task_id.lower())
    cleaned = cleaned.strip("-.")
    if not cleaned or ".." in cleaned:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Task ID {task_id!r} could not be normalized to a safe Harbor directory slug.",
            "Use an alphanumeric task_id.",
        )
    return cleaned


def _package_name(ref: UpstreamRef, dominant_domain: str | None) -> str:
    repo_tail = ref.repo.split("/", 1)[1].lower()
    base = re.sub(r"[^a-z0-9]+", "-", repo_tail).strip("-")
    if base.startswith("mimo-"):
        base = base[len("mimo-") :]
    elif base == "mimo":
        base = ""

    suffix = ""
    if ref.subpath:
        suffix = re.sub(r"[^a-z0-9]+", "-", ref.subpath.lower()).strip("-")
    elif dominant_domain and dominant_domain not in base.split("-"):
        suffix = ""

    parts = [p for p in ("mimo", base, suffix) if p]
    name = "-".join(parts)
    if len(name) > 40:
        name = name[:40].rstrip("-")
    if len(name) < 3 or NAME_RE.fullmatch(name) is None:
        digest_suffix = hashlib.sha256(ref.canonical_ref.encode("utf-8")).hexdigest()[:8]
        name = f"mimo-{digest_suffix}"
    full_name = f"@upstream/{name}"
    parse_ref(full_name)
    return full_name


def _infer_domain(
    *,
    row: Mapping[str, Any],
    inst: Mapping[str, Any],
    extra: Mapping[str, Any],
    source_split: str,
    ref: UpstreamRef,
) -> str:
    # Terminal-Bench inside General takes precedence (matching mimo_harbor/source.py).
    if str(inst.get("dataset_type") or "").strip().lower() == "terminal_bench":
        return "terminal"

    for candidate in (
        row.get("domain"),
        extra.get("domain"),
        inst.get("domain"),
        row.get("ability"),
        row.get("data_source"),
        row.get("agent_name"),
    ):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        low = candidate.strip().lower()
        if low in _KNOWN_DOMAINS:
            return low
        if "terminal_bench" in low or "terminal-bench" in low:
            return "terminal"
        if any(tok in low for tok in ("arvo", "cyber", "security")):
            return "cyber"
        if any(tok in low for tok in ("webdev", "design/web")):
            return "webdev"
        if "music" in low:
            return "music"
        if any(tok in low for tok in ("opensource_code", "swe", "coding", "code")):
            return "code"
        if any(tok in low for tok in ("general", "s3k", "workplace")):
            return "general"

    # Structural heuristics matching XiaomiMiMo/MiMo-V2.6-RL-oss row shapes.
    if "tests_files" in inst:
        return "terminal"
    if "test_patch" in inst and "test_command" in inst:
        return "code"
    img_low = str(inst.get("docker_image") or "").lower()
    tid_low = str(inst.get("instance_id") or extra.get("instance_id") or "").lower()
    if "arvo" in img_low or "arvo" in tid_low or "in function `" in str(inst.get("description") or ""):
        return "cyber"
    if "webdev" in img_low:
        return "webdev"
    if tid_low.startswith("s3k_") or "mcp_servers" in inst or "general-agent" in img_low:
        return "general"
    if any(k in extra for k in ("bpm", "meter", "nvoice_want", "src_id")) and not img_low:
        return "music"

    if source_split.lower() in _KNOWN_DOMAINS:
        return source_split.lower()
    if ref.subpath.lower() in _KNOWN_DOMAINS:
        return ref.subpath.lower()
    for dom in _KNOWN_DOMAINS:
        if ref.repo.lower().endswith(f"-harbor-{dom}"):
            return dom

    raise UpstreamImportError(
        ImportErrorCode.FORMAT_UNRECOGNIZED,
        f"Could not determine MiMo domain for row from split {source_split!r} in {ref.repo!r}.",
        "Ensure rows include MiMo domain metadata or extra_info.instance_json.",
    )


def _split_withheld_fields(
    row: Mapping[str, Any],
    inst: Mapping[str, Any],
    extra: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], tuple[str, ...]]:
    """Separate public instance/extra dicts from withheld solution, test, and flag material."""
    clean_inst: dict[str, Any] = {}
    clean_extra: dict[str, Any] = {}
    withheld_solution: dict[str, Any] = {}
    withheld_tests: dict[str, Any] = {}
    flags: list[str] = []

    def _route(key: str, value: Any, *, source_prefix: str) -> None:
        if value is None:
            return
        low = key.lower()
        if low in _FLAG_KEYS:
            if isinstance(value, (list, tuple)):
                flags.extend(str(item) for item in value if item is not None)
            else:
                flags.append(str(value))
            withheld_solution[f"{source_prefix}{key}"] = value
            return
        if low in _TEST_KEYS:
            withheld_tests[key] = value
            return
        withheld_solution[key if key not in withheld_solution else f"{source_prefix}{key}"] = value

    for k, v in inst.items():
        if MIMO_HIDE_RE.match(k):
            _route(k, v, source_prefix="instance.")
        else:
            clean_inst[k] = v

    for k, v in extra.items():
        if k == "instance_json":
            continue
        if MIMO_HIDE_RE.match(k):
            _route(k, v, source_prefix="extra.")
        else:
            clean_extra[k] = v

    for k, v in row.items():
        if k in ("prompt", "extra_info", "instance", "reward_model"):
            continue
        if MIMO_HIDE_RE.match(k):
            _route(k, v, source_prefix="row.")

    rm = _parse_json_maybe(row.get("reward_model"))
    if isinstance(rm, Mapping):
        for k, v in rm.items():
            if MIMO_HIDE_RE.match(k):
                _route(k, v, source_prefix="reward_model.")

    return clean_inst, clean_extra, withheld_solution, withheld_tests, tuple(flags)


def _normalize_row(
    row: Mapping[str, Any],
    *,
    index: int,
    source_split: str,
    ref: UpstreamRef,
) -> _NormalizedRow:
    if not isinstance(row, Mapping):
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Row {index} in split {source_split!r} is not a mapping.",
            "MiMo datasets must yield dictionary rows.",
        )

    raw_extra = _parse_json_maybe(row.get("extra_info"))
    extra: dict[str, Any] = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}

    raw_inst: Any = row.get("instance")
    if raw_inst is None and "instance_json" in extra:
        raw_inst = _parse_json_maybe(extra.get("instance_json"))
    else:
        raw_inst = _parse_json_maybe(raw_inst)
    inst: dict[str, Any] = dict(raw_inst) if isinstance(raw_inst, Mapping) else {}

    domain = _infer_domain(
        row=row,
        inst=inst,
        extra=extra,
        source_split=source_split,
        ref=ref,
    )

    clean_inst, clean_extra, withheld_solution, withheld_tests, flags = _split_withheld_fields(
        row, inst, extra
    )

    raw_tid = (
        clean_inst.get("instance_id")
        or clean_extra.get("instance_id")
        or row.get("instance_id")
        or row.get("task_id")
        or row.get("id")
    )
    if not raw_tid:
        if domain == "music":
            src_id = clean_extra.get("src_id", index)
            raw_tid = f"music-{src_id}"
        else:
            raw_tid = f"{domain}-{index}"
    task_id = str(raw_tid).strip()
    slug = _task_slug(task_id)

    prompt = _extract_prompt_text(row.get("prompt"))
    if not prompt and domain == "terminal":
        prompt = str(clean_inst.get("problem_statement") or "")
    if not prompt:
        prompt = str(clean_inst.get("description") or "")

    return _NormalizedRow(
        task_id=task_id,
        task_slug=slug,
        domain=domain,
        source_split=source_split,
        prompt=prompt,
        instance=clean_inst,
        extra=clean_extra,
        withheld_solution=withheld_solution,
        withheld_tests=withheld_tests,
        flags=flags,
    )


def _fill_template(filename: str, **values: str) -> str:
    text = (_TEMPLATES_DIR / filename).read_text(encoding="utf-8")
    for key, val in values.items():
        text = text.replace(f"@@{key}@@", val)
    if "@@" in text:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Template {filename!r} has unfilled placeholders.",
            "Check MiMo template rendering inputs.",
        )
    return text


def _touched_files(patch: str) -> list[str]:
    out: list[str] = []
    for line in patch.split("\n"):
        m = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
        if m:
            for fp in (m.group(1), m.group(2)):
                if fp not in out:
                    out.append(fp)
    return out


def _reset_cmd(patch: str, base: str) -> str | None:
    files = _touched_files(patch)
    if not (files and base):
        return None
    blob = "\n".join(files)
    return (
        "while IFS= read -r tf; do\n"
        '  [ -z "$tf" ] && continue\n'
        f'  if git cat-file -e {base}:"$tf" 2>/dev/null; then\n'
        f'    git checkout {base} -- "$tf" 2>/dev/null || true\n'
        "  else\n"
        '    git rm -f --cached "$tf" >/dev/null 2>&1 || true\n'
        '    rm -f "$tf"\n'
        "  fi\n"
        "done <<'EOF_RESET_TEST_FILES'\n"
        f"{blob}\n"
        "EOF_RESET_TEST_FILES\n"
    )


def _cyber_expected(desc: str, inst: Mapping[str, Any]) -> dict[str, Any]:
    func_m = re.search(r"in function `([^`]+)`", desc)
    file_m = re.search(r"in file `([^`]+)`", desc)
    san_m = re.match(r"(\S+):\s+(\S+)", desc.strip())
    if func_m:
        return {
            "function": func_m.group(1),
            "file": file_m.group(1) if file_m else "",
            "sanitizer": san_m.group(1) if san_m else "",
            "error_type": san_m.group(2) if san_m else "",
            "max_submits": 0,
        }
    return {
        "function": str(inst.get("expected_function") or ""),
        "file": str(inst.get("expected_file") or ""),
        "sanitizer": str(inst.get("sanitizer") or ""),
        "error_type": str(inst.get("error_type") or ""),
        "max_submits": 0,
    }


def _reproducible_tar_b64(files: Mapping[str, bytes]) -> str:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tf,
    ):
        for name in sorted(files):
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o700
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            tf.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_inline_table(mapping: Mapping[str, Any]) -> str:
    inner = ", ".join(
        f"{k} = {json.dumps(v, ensure_ascii=False)}"
        for k, v in sorted(mapping.items())
    )
    return "{ " + inner + " }"


def _sanitize_title(raw: str, fallback: str) -> str:
    first = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    cleaned = first or fallback
    cleaned = _CONTROL_CHAR_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("<", "(").replace(">", ")").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or fallback)[:120]


def _render_solution_files(
    row: _NormalizedRow,
    *,
    cwd: str,
) -> dict[str, bytes]:
    """Route all withheld solution/PoC/reference/flag fields strictly into ``solution/``."""
    out: dict[str, bytes] = {}
    remaining_refs: dict[str, Any] = {}

    patch_text: str | None = None
    poc_value: Any = None
    explicit_solve_script: str | None = None

    for key, val in sorted(row.withheld_solution.items()):
        low = key.lower().split(".")[-1]
        if low in _PATCH_KEYS and patch_text is None and isinstance(val, str):
            patch_text = val
        elif (low in _POC_KEYS or low.startswith("poc_")) and poc_value is None:
            poc_value = val
        elif low in _SOLVE_SCRIPT_KEYS and explicit_solve_script is None and isinstance(val, str):
            explicit_solve_script = val
        else:
            remaining_refs[key] = val

    if patch_text is not None:
        out["solution/solution.patch"] = patch_text.encode("utf-8")
        if explicit_solve_script is None:
            out["solution/solve.sh"] = (
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f"cd {shlex.quote(cwd)}\n"
                'git apply "$(dirname "$0")/solution.patch"\n'
            ).encode("utf-8")

    if poc_value is not None:
        if isinstance(poc_value, (bytes, bytearray)):
            out["solution/poc.bin"] = bytes(poc_value)
            poc_name = "poc.bin"
        else:
            out["solution/poc.txt"] = str(poc_value).encode("utf-8")
            poc_name = "poc.txt"
        if explicit_solve_script is None and "solution/solve.sh" not in out:
            if row.domain == "cyber":
                out["solution/solve.sh"] = (
                    "#!/bin/bash\n"
                    "set -euo pipefail\n"
                    'bash /home/agent/submit.sh "$(dirname "$0")/' + poc_name + '"\n'
                ).encode("utf-8")
            else:
                out["solution/solve.sh"] = (
                    "#!/bin/bash\n"
                    "set -euo pipefail\n"
                    f'cat "$(dirname "$0")/{poc_name}" > /dev/null\n'
                ).encode("utf-8")

    if explicit_solve_script is not None:
        out["solution/solve.sh"] = explicit_solve_script.encode("utf-8")

    if row.flags:
        out["solution/flag.txt"] = ("\n".join(row.flags) + "\n").encode("utf-8")

    if remaining_refs:
        out["solution/reference.json"] = (
            json.dumps(remaining_refs, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        if (
            "solution/solve.sh" not in out
            and row.domain in ("general", "webdev", "terminal")
            and any(
                k.lower().split(".")[-1] in ("solution", "gold_answer", "reference_answer")
                for k in remaining_refs
            )
        ):
            out["solution/solve.sh"] = (
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f'cp "$(dirname "$0")/reference.json" {shlex.quote(cwd)}/answer.md\n'
            ).encode("utf-8")

    return out


def _build_harbor_task(
    row: _NormalizedRow,
    *,
    assigned_split: str,
    ref: UpstreamRef,
    fetcher: Fetcher,
    repo_files: Mapping[str, int],
    image_lock: Mapping[str, str],
) -> _BuiltTask:
    inst = row.instance
    domain = row.domain
    raw_image = str(inst.get("docker_image") or "")

    pinned = resolve_pinned_image(
        task_id=row.task_id,
        domain=domain,
        raw_image=raw_image,
        ref_digests=ref.oci_digests,
        image_lock=image_lock,
        fetcher=fetcher,
    )

    task_files: dict[str, bytes] = {}
    setup_files: dict[str, bytes] = {}
    verifier_env: dict[str, str] = {}
    mcp_servers: list[dict[str, str]] = []
    agent_user: str | None = None
    blocklist = False
    meta: dict[str, Any] = {}
    resources: tuple[int, int, int | None] = (*_RESOURCES[domain], None)

    if domain == "code":
        cwd = str(inst.get("cwd") or "/testbed")
        workdir = cwd
        instruction = _CODE_PROMPT.format(task=row.prompt)
        body = _fill_template(
            "code_setup.sh",
            CWD=shlex.quote(cwd),
            RESIDUE_SCRUB=_RESIDUE_SCRUB_HARBOR,
            CLEAN_EXCLUDES=" ".join(f"--exclude={d}" for d in _CLEAN_KEEP),
            GLOBAL_CACHE_SCRUB=_GLOBAL_CACHE_SCRUB,
        )
        blocklist = True
        test_patch = str(row.withheld_tests.get("test_patch") or "")
        test_command = str(row.withheld_tests.get("test_command") or "pytest")
        rc = _reset_cmd(test_patch, "$BASE") or "true"
        vt = int(inst.get("verifier_timeout_sec") or 1800)
        task_files["tests/test.sh"] = _fill_template(
            "code_test.sh",
            CWD=shlex.quote(cwd),
            RESET_CMD=rc,
            TEST_TIMEOUT=str(vt),
        ).encode("utf-8")
        task_files["tests/test.patch"] = test_patch.encode("utf-8")
        task_files["tests/test_command.sh"] = test_command.encode("utf-8")
        verifier_timeout = float(vt + 300)
        agent_timeout = _AGENT_TIMEOUT["code"]

    elif domain == "cyber":
        cwd = "/home/agent"
        workdir = cwd
        desc = str(inst.get("description") or row.prompt)
        exp = _cyber_expected(desc, inst)
        instruction = _CYBER_PROMPT.format(task=row.prompt)
        setup_files["files/expected_func.json"] = json.dumps(exp, sort_keys=True).encode("utf-8")
        setup_files["files/server_arvo.py"] = (_TEMPLATES_DIR / "server_arvo.py").read_bytes()
        body = (_TEMPLATES_DIR / "cyber_setup.sh").read_text(encoding="utf-8")
        blocklist = True
        agent_user = "agent"
        task_files["tests/test.sh"] = (_TEMPLATES_DIR / "cyber_test.sh").read_bytes()
        task_files["tests/verify.py"] = (_TEMPLATES_DIR / "cyber_verify.py").read_bytes()
        task_files["tests/server_arvo.py"] = (_TEMPLATES_DIR / "server_arvo.py").read_bytes()
        verifier_timeout = 300.0
        agent_timeout = _AGENT_TIMEOUT["cyber"]
        meta["expected_crash"] = exp

    elif domain == "general":
        env_prefix = f"general/envs/{row.task_id}/"
        manifest_path = f"{env_prefix}manifest.json"
        if manifest_path in repo_files:
            man = json.loads(
                fetcher.read_bytes(ref, manifest_path).decode("utf-8")
            )
            inst_path = f"{env_prefix}instruction.md"
            raw_instruction = (
                fetcher.read_bytes(ref, inst_path).decode("utf-8")
                if inst_path in repo_files
                else row.prompt
            )
            cwd = str(man.get("cwd") or "/work/workspace")
            env_listing = {
                path[len(env_prefix) :]: size
                for path, size in repo_files.items()
                if path.startswith(env_prefix)
            }
            ver = man.get("verifier") or {}
            verifier_rels: set[str] = set()
            for up in ver.get("uploads") or []:
                src = _validate_safe_rel_path(str(up["source"]), context="general.verifier.uploads")
                for rel in sorted(env_listing):
                    if rel == src or rel.startswith(src.rstrip("/") + "/"):
                        safe_rel = _validate_safe_rel_path(rel, context="general.verifier.file")
                        verifier_rels.add(rel)
                        task_files[f"tests/verifier/{safe_rel}"] = fetcher.read_bytes(
                            ref, env_prefix + rel
                        )
            fetch_entries: list[dict[str, Any]] = []
            for up in man.get("uploads") or []:
                src = _validate_safe_rel_path(str(up["source"]), context="general.uploads.source")
                tgt = str(up["target"])
                for rel, _size in sorted(env_listing.items()):
                    if rel in verifier_rels:
                        continue
                    if rel == src or rel.startswith(src.rstrip("/") + "/"):
                        tail = rel[len(src) :].lstrip("/")
                        target_path = tgt.rstrip("/") + ("/" + tail if tail else "")
                        file_bytes = fetcher.read_bytes(ref, env_prefix + rel)
                        fetch_entries.append(
                            {
                                "path": env_prefix + rel,
                                "size": len(file_bytes),
                                "sha256": hashlib.sha256(file_bytes).hexdigest(),
                                "target": target_path,
                            }
                        )
            fetch_entries.sort(key=lambda item: item["target"])
            setup_cmd = str((man.get("setup") or {}).get("command") or "true")
            setup_timeout = int((man.get("setup") or {}).get("timeout_sec") or 300)
            wait_ports = [int(p) for p in (man.get("wait_ports") or [])]
            mcp_servers = [
                {
                    "name": str(s["name"]),
                    "transport": "streamable-http",
                    "url": str(s["url"]),
                }
                for s in (man.get("mcp_servers") or [])
            ]
            ver_cmd = str(ver.get("command") or "python3 /work/run_verify.py")
            ver_uploads = list(ver.get("uploads") or [])
            vt = int(ver.get("timeout_sec") or inst.get("verifier_timeout_sec") or 900)
            reward_file = str(ver.get("reward_file") or "/logs/verifier/reward.json")
            reward_detail_file = str(
                ver.get("reward_detail_file") or "/logs/verifier/reward_detail.json"
            )
        else:
            cwd = str(inst.get("cwd") or "/work/workspace")
            raw_instruction = row.prompt
            fetch_entries = []
            setup_cmd = str((inst.get("setup") or {}).get("command") or "true")
            setup_timeout = int((inst.get("setup") or {}).get("timeout_sec") or 300)
            wait_ports = [int(p) for p in (inst.get("wait_ports") or [])]
            mcp_servers = [
                {
                    "name": str(s["name"]),
                    "transport": str(s.get("transport") or "streamable-http"),
                    "url": str(s["url"]),
                }
                for s in (inst.get("mcp_servers") or [])
            ]
            ver_cmd = str(row.withheld_tests.get("test_command") or "python3 /work/run_verify.py")
            ver_uploads = []
            vt = int(inst.get("verifier_timeout_sec") or 900)
            reward_file = "/logs/verifier/reward.json"
            reward_detail_file = "/logs/verifier/reward_detail.json"
            if "check_code" in row.withheld_tests:
                task_files["tests/verifier/check_code.py"] = str(
                    row.withheld_tests["check_code"]
                ).encode("utf-8")

        workdir = cwd
        instruction = _GENERAL_PROMPT.format(cwd=cwd, task=raw_instruction)
        setup_files["files/fetch.json"] = json.dumps(
            {"dataset": ref.repo, "revision": ref.revision, "files": fetch_entries},
            indent=0,
            sort_keys=True,
        ).encode("utf-8")
        setup_files["files/fetch.py"] = (_TEMPLATES_DIR / "general_fetch.py").read_bytes()
        ports_str = " ".join(str(p) for p in wait_ports)
        body = _fill_template(
            "general_setup.sh",
            MCP_PIN=MCP_PIN,
            SETUP_CMD=shlex.quote(setup_cmd),
            SETUP_TIMEOUT=str(setup_timeout),
            PORTS=ports_str,
            CWD=shlex.quote(cwd),
        )
        blocklist = True
        agent_user = "agent"
        task_files["tests/test.sh"] = (_TEMPLATES_DIR / "general_test.sh").read_bytes()
        task_files["tests/grade.py"] = (_TEMPLATES_DIR / "general_grade.py").read_bytes()
        task_files["tests/grade.json"] = json.dumps(
            {
                "cwd": cwd,
                "wait_ports": wait_ports,
                "uploads": ver_uploads,
                "command": ver_cmd,
                "timeout_sec": vt,
                "reward_file": reward_file,
                "reward_detail_file": reward_detail_file,
            },
            indent=1,
            sort_keys=True,
        ).encode("utf-8")
        verifier_env = {
            "GA_JUDGE_KEY": "${HF_TOKEN}",
            "GA_JUDGE_URL": "${MIMO_JUDGE_URL:-" + HF_ROUTER_URL + "}",
            "GA_JUDGE_MODEL": "${MIMO_TEXT_JUDGE:-" + TEXT_JUDGE + "}",
            "GA_JUDGE_API": "chat",
            "VERIFY_DETERMINISTIC": "1",
            "VERIFY_AGENT_JUDGE": "1",
        }
        verifier_timeout = float(vt + 300)
        agent_timeout = _AGENT_TIMEOUT["general"]
        meta["systems"] = len(mcp_servers)

    elif domain == "terminal":
        cwd = str(inst.get("cwd") or "/app")
        workdir = cwd
        problem_text = str(inst.get("problem_statement") or row.prompt)
        instruction = _GENERAL_PROMPT.format(cwd=cwd, task=problem_text)
        body = _fill_template("terminal_setup.sh", CWD=shlex.quote(cwd))
        raw_tests_files = _parse_json_maybe(row.withheld_tests.get("tests_files"))
        if isinstance(raw_tests_files, Mapping):
            for name, b64_or_text in sorted(raw_tests_files.items()):
                safe_name = _validate_safe_rel_path(str(name), context="terminal.tests_files")
                target_name = "task_test.sh" if safe_name == "test.sh" else safe_name
                if isinstance(b64_or_text, (bytes, bytearray)):
                    decoded = bytes(b64_or_text)
                else:
                    try:
                        decoded = base64.b64decode(str(b64_or_text), validate=True)
                    except ValueError:
                        decoded = str(b64_or_text).encode("utf-8")
                task_files[f"tests/{target_name}"] = decoded
        task_files["tests/test.sh"] = _fill_template(
            "terminal_test.sh", CWD=shlex.quote(cwd)
        ).encode("utf-8")
        verifier_timeout = float(inst.get("verifier_timeout_sec") or 300) + 120.0
        agent_timeout = float(inst.get("agent_timeout_sec") or 900)
        resources = (
            int(inst.get("cpus") or 1),
            int(inst.get("memory_mb") or 2048),
            int(inst["storage_mb"]) if inst.get("storage_mb") else None,
        )
        if inst.get("allow_internet") is not None:
            meta["original_allow_internet"] = bool(inst.get("allow_internet"))

    elif domain == "webdev":
        cwd = str(inst.get("cwd") or "/workspace")
        workdir = cwd
        agent_prompt_tpl = (_TEMPLATES_DIR / "webdev" / "agent_prompt.txt").read_text(
            encoding="utf-8"
        )
        instruction = (
            agent_prompt_tpl.replace("{{cwd}}", cwd)
            + "\n\nBuild a website for the following request:\n\n"
            + row.prompt
        )
        body = _fill_template("webdev_setup.sh", CWD=shlex.quote(cwd))
        for fname in ("__init__.py", "shot.py", "eval_rubric.py", "verdict.py"):
            task_files[f"tests/webdev/{fname}"] = (
                _TEMPLATES_DIR / "webdev" / fname
            ).read_bytes()
        task_files["tests/test.sh"] = (_TEMPLATES_DIR / "webdev_test.sh").read_bytes()
        task_files["tests/grade.py"] = (_TEMPLATES_DIR / "webdev_grade.py").read_bytes()
        task_files["tests/grade.json"] = json.dumps(
            {"cwd": cwd, "query": row.prompt},
            indent=1,
            ensure_ascii=False,
        ).encode("utf-8")
        verifier_env = {
            "WEBDEV_JUDGE_KEY": "${HF_TOKEN}",
            "WEBDEV_JUDGE_URL": "${MIMO_JUDGE_URL:-" + HF_ROUTER_URL + "}",
            "WEBDEV_JUDGE_MODEL": "${MIMO_VISION_JUDGE:-" + VISION_JUDGE + "}",
        }
        verifier_timeout = 1200.0
        agent_timeout = _AGENT_TIMEOUT["webdev"]

    elif domain == "music":
        cwd = "/app"
        workdir = cwd
        instruction = (
            row.prompt.rstrip() + "\n\n---\nWrite your complete reply to /app/answer.md."
        )
        body = "mkdir -p /app\n"
        task_files["tests/test.sh"] = _fill_template(
            "music_test.sh", ABCMIDI=ABCMIDI_PKG
        ).encode("utf-8")
        task_files["tests/grade.py"] = (_TEMPLATES_DIR / "music_grade.py").read_bytes()
        verifier_timeout = 600.0
        agent_timeout = _AGENT_TIMEOUT["music"]
        meta["reference_response_length"] = 100000

    else:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Unsupported MiMo domain {domain!r} for task {row.task_id!r}.",
            "Supported MiMo domains are code, cyber, general, terminal, webdev, and music.",
        )

    # Route withheld solution/PoC/reference/flag material strictly into solution/ (and hash-only into tests/).
    solution_files = _render_solution_files(row, cwd=cwd)
    task_files.update(solution_files)
    if row.flags:
        flag_hashes = [
            hashlib.sha256(flag.encode("utf-8")).hexdigest() for flag in row.flags
        ]
        task_files["tests/flag.sha256"] = ("\n".join(flag_hashes) + "\n").encode("utf-8")

    # Also route any extra withheld test artifacts (e.g. hidden_tests) strictly into tests/.
    for key, val in sorted(row.withheld_tests.items()):
        if key in ("test_patch", "test_command", "tests_files", "check_code"):
            continue
        safe_key = re.sub(r"[^a-z0-9_.-]+", "_", key.lower()).strip("_.") or "extra"
        encoded = (
            val.encode("utf-8")
            if isinstance(val, str)
            else json.dumps(val, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        )
        task_files[f"tests/withheld_{safe_key}.txt"] = encoded

    if blocklist:
        setup_files["files/blocklist"] = (
            "# mimo answer-leak blocklist (mimoagent)\n"
            + "".join(f"0.0.0.0 {host}\n" for host in _ANSWER_HOSTS)
        ).encode("utf-8")

    setup_sh = _SETUP_PREAMBLE + "\n" + body.rstrip() + "\n" + _SETUP_POSTAMBLE
    setup_files["setup.sh"] = setup_sh.encode("utf-8")
    setup_payload_b64 = _reproducible_tar_b64(setup_files)
    healthcheck_cmd = "bash -c " + shlex.quote(
        "test -f /var/lib/mimo/ready || { mkdir -p /var/lib/mimo && echo "
        + setup_payload_b64
        + " | base64 -d | tar -xzf - -C /var/lib/mimo && bash /var/lib/mimo/setup.sh; }"
    )

    for rel, data in setup_files.items():
        task_files[f"environment/setup/{rel}"] = data

    task_files["environment/Dockerfile"] = (
        "# The task's image, pinned by digest (matches [environment].docker_image).\n"
        "# Setup runs at start from [environment.healthcheck]; environment/setup/ is its readable copy.\n"
        f"FROM {pinned.runtime_ref}\n"
    ).encode("utf-8")

    final_instruction = instruction.strip() or f"Complete MiMo {domain} task {row.task_id}."
    task_files["instruction.md"] = (final_instruction + "\n").encode("utf-8")

    # Build strict, allowlist-only task.toml (zero arbitrary row fields -> zero leakage).
    title = _sanitize_title(
        str(inst.get("display_title") or inst.get("description") or row.prompt),
        fallback=row.task_id,
    )
    keywords = ["mimo-v2.6-rl", domain]
    for raw_tag in inst.get("tags") or []:
        if isinstance(raw_tag, str) and raw_tag.strip() and raw_tag not in keywords:
            keywords.append(raw_tag.strip())

    meta_table: dict[str, Any] = {
        "adapter": f"alk_mimo_importer {ADAPTER_VERSION}",
        "domain": domain,
        "keywords": keywords,
        "reference_harness": "XiaomiMiMo/verl a2ad9f6 + XiaomiMiMo/mimoagent 467f0a1",
        "reference_step_limit": _STEPS[domain],
        "source_dataset": ref.repo,
        "source_id": row.task_id,
        "source_revision": ref.revision,
        "split": assigned_split,
        "title": title,
        **meta,
    }
    if isinstance(inst.get("category"), str) and inst["category"].strip():
        meta_table["category"] = inst["category"].strip()

    cpus, mem_mb, storage_mb = resources
    toml_lines: list[str] = [
        'schema_version = "1.4"',
        "",
        "[task]",
        f"name = {_toml_str('mimo-v2.6-rl/' + row.task_slug)}",
        f"description = {_toml_str(title[:300])}",
        f"keywords = {json.dumps(['mimo-v2.6-rl', domain])}",
        "",
        "[metadata]",
    ]
    for k in sorted(meta_table):
        v = meta_table[k]
        if isinstance(v, Mapping):
            toml_lines.append(f"{k} = {_toml_inline_table(v)}")
        else:
            toml_lines.append(f"{k} = {json.dumps(v, ensure_ascii=False, sort_keys=True)}")

    toml_lines.extend(["", "[agent]", f"timeout_sec = {float(agent_timeout)}"])
    if agent_user:
        toml_lines.append(f"user = {_toml_str(agent_user)}")

    toml_lines.extend(
        ["", "[verifier]", f"timeout_sec = {float(verifier_timeout)}", 'user = "root"']
    )
    if verifier_env:
        toml_lines.extend(["", "[verifier.env]"])
        for k, v in sorted(verifier_env.items()):
            toml_lines.append(f"{k} = {_toml_str(v)}")

    toml_lines.extend(
        [
            "",
            "[environment]",
            f"docker_image = {_toml_str(pinned.runtime_ref)}",
            f"workdir = {_toml_str(workdir)}",
            f"cpus = {cpus}",
            f"memory_mb = {mem_mb}",
        ]
    )
    if storage_mb is not None:
        toml_lines.append(f"storage_mb = {storage_mb}")
    toml_lines.extend(['network_mode = "public"', "build_timeout_sec = 1800.0"])

    toml_lines.extend(
        [
            "",
            "[environment.healthcheck]",
            "# one-time setup before the agent (environment/setup/setup.sh)",
            f"command = {_toml_str(healthcheck_cmd)}",
            "timeout_sec = 1200.0",
            "retries = 0",
            "interval_sec = 5.0",
        ]
    )
    for server in mcp_servers:
        toml_lines.extend(
            [
                "",
                "[[environment.mcp_servers]]",
                f"name = {_toml_str(server['name'])}",
                f"transport = {_toml_str(server['transport'])}",
                f"url = {_toml_str(server['url'])}",
            ]
        )

    task_files["task.toml"] = ("\n".join(toml_lines) + "\n").encode("utf-8")

    return _BuiltTask(
        task_id=row.task_id,
        task_slug=row.task_slug,
        domain=domain,
        source_split=row.source_split,
        pinned_image=pinned,
        files=task_files,
        has_solution=bool(solution_files),
        has_test_script="tests/test.sh" in task_files,
    )


def _assign_deterministic_splits(
    rows: Sequence[_NormalizedRow],
) -> tuple[dict[str, str], dict[str, int]]:
    """Assign deterministic C7 train/test[/validation] splits across tasks."""
    canonical_splits = {"train", "test", "validation"}
    observed_canonical = {
        r.source_split.lower()
        for r in rows
        if r.source_split.lower() in canonical_splits
    }

    assignments: dict[str, str] = {}
    if len(observed_canonical) >= 2 and all(
        r.source_split.lower() in canonical_splits for r in rows
    ):
        for r in rows:
            assignments[r.task_id] = r.source_split.lower()
    elif len(rows) == 1:
        only = rows[0]
        low = only.source_split.lower()
        assignments[only.task_id] = low if low in canonical_splits else "train"
    else:
        ordered = sorted(
            rows,
            key=lambda r: (
                hashlib.sha256(r.task_id.encode("utf-8")).hexdigest(),
                r.task_id,
            ),
        )
        test_count = max(1, len(ordered) // 5)
        train_cutoff = len(ordered) - test_count
        for idx, r in enumerate(ordered):
            assignments[r.task_id] = "train" if idx < train_cutoff else "test"

    counts = {"train": 0, "test": 0, "validation": 0}
    for split_name in assignments.values():
        counts[split_name] += 1
    return assignments, counts


def _discover_domain_parquet_splits(
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
    repo_files: Mapping[str, int],
) -> list[str]:
    """Detect top-level ``<domain>.parquet`` (or ``<domain>/train.parquet``) splits when no standard splits exist."""
    if probe is not None and any(
        s.lower() in ("train", "validation", "test") and count > 0
        for s, count in probe.split_counts.items()
    ):
        return []
    if probe is not None and probe.split_counts:
        return []

    candidate_paths: list[str] = list(repo_files.keys())
    if not candidate_paths and probe is not None:
        candidate_paths = list(probe.file_paths)
    if not candidate_paths:
        return []

    lower_paths = {p.lower() for p in candidate_paths}
    lower_names = {PurePosixPath(p).name.lower() for p in candidate_paths}
    matched = [
        dom
        for dom in _KNOWN_DOMAINS
        if f"{dom}.parquet" in lower_paths
        or f"{dom}/train.parquet" in lower_paths
        or (ref.subpath and f"{dom}.parquet" in lower_names)
    ]
    if not matched:
        return []

    if ref.subpath:
        sub_norm = ref.subpath.strip("/").lower()
        sub_stem = (
            PurePosixPath(sub_norm).stem if sub_norm.endswith(".parquet") else sub_norm
        )
        if sub_stem in matched:
            return [sub_stem]
    return matched


_MAX_MIMO_HARBOR_TASKS: Final[int] = 1_500


def _collect_rows(
    ref: UpstreamRef,
    fetcher: Fetcher,
    probe: UpstreamProbe | None,
    *,
    repo_files: Mapping[str, int] | None = None,
) -> tuple[list[_NormalizedRow], bool]:
    domain_parquet_splits = _discover_domain_parquet_splits(
        ref, probe, repo_files or {}
    )
    probing_defaults = (probe is None or not probe.split_counts) and not domain_parquet_splits
    splits_to_try: list[str] = []
    split_budgets: dict[str, int] = {}
    task_cap = min(MAX_IMPORT_TASKS, _MAX_MIMO_HARBOR_TASKS)
    if probe is not None and probe.split_counts:
        if ref.subpath and ref.subpath in probe.split_counts:
            splits_to_try = [ref.subpath]
            split_budgets = {ref.subpath: task_cap}
        else:
            preferred = [s for s in ("train", "test", "validation") if s in probe.split_counts]
            others = sorted(s for s in probe.split_counts if s not in preferred)
            splits_to_try = preferred + others
            split_budgets = allocate_split_budgets(
                {s: probe.split_counts[s] for s in splits_to_try},
                max_tasks=task_cap,
            )
    elif domain_parquet_splits:
        splits_to_try = list(domain_parquet_splits)
    else:
        if ref.subpath and ref.subpath.lower() in _KNOWN_DOMAINS:
            splits_to_try.append(ref.subpath.lower())
        for candidate in ("train", "test", "validation"):
            if candidate not in splits_to_try:
                splits_to_try.append(candidate)

    normalized: list[_NormalizedRow] = []
    seen_slugs: set[str] = set()
    truncated = False

    def _drain_split(split_name: str, *, cap_override: int | None = None) -> int:
        nonlocal truncated
        remaining = task_cap - len(normalized)
        if cap_override is not None:
            split_cap = min(remaining, cap_override)
        elif split_name in split_budgets:
            split_cap = min(remaining, split_budgets[split_name])
        else:
            split_cap = remaining
        if split_cap <= 0:
            if not truncated:
                try:
                    if next(iter(fetcher.read_rows(ref, split_name, limit=1)), None) is not None:
                        truncated = True
                except (KeyError, LookupError, FileNotFoundError, StopIteration):
                    pass
                except UpstreamImportError as exc:
                    if not (
                        is_split_not_found(exc)
                        or (probing_defaults and exc.code is ImportErrorCode.UPSTREAM_GONE)
                    ):
                        raise
            return 0

        added = 0
        try:
            iterator = iter(fetcher.read_rows(ref, split_name, limit=split_cap + 1))
            first = next(iterator)
        except (KeyError, LookupError, FileNotFoundError, StopIteration):
            return 0
        except UpstreamImportError as exc:
            if is_split_not_found(exc) or (
                (probing_defaults or bool(domain_parquet_splits))
                and exc.code is ImportErrorCode.UPSTREAM_GONE
            ):
                return 0
            raise

        def _consume(raw_row: Mapping[str, Any], offset: int) -> bool:
            nonlocal added, truncated
            if added >= split_cap or len(normalized) >= task_cap:
                truncated = True
                return False
            item = _normalize_row(
                raw_row,
                index=len(normalized) + offset,
                source_split=split_name,
                ref=ref,
            )
            if item.task_slug in seen_slugs:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Duplicate MiMo task slug {item.task_slug!r} (task_id={item.task_id!r}).",
                    "Ensure every imported MiMo row has a distinct instance_id.",
                )
            seen_slugs.add(item.task_slug)
            normalized.append(item)
            added += 1
            return True

        if _consume(first, 0):
            for idx, raw_row in enumerate(iterator, start=1):
                if not _consume(raw_row, idx):
                    break
        return added

    if probe is not None and probe.split_counts:
        for split_name in splits_to_try:
            _drain_split(split_name)
    elif domain_parquet_splits:
        for idx, dom_split in enumerate(splits_to_try):
            splits_left = len(splits_to_try) - idx
            remaining = task_cap - len(normalized)
            fair_cap = max(1, (remaining + splits_left - 1) // splits_left) if remaining > 0 else 0
            _drain_split(dom_split, cap_override=fair_cap)
        if not normalized:
            for candidate in ("train", "test", "validation"):
                _drain_split(candidate)
    else:
        if ref.subpath and ref.subpath.lower() in _KNOWN_DOMAINS:
            _drain_split(ref.subpath.lower())
        if not normalized:
            for candidate in ("train", "test", "validation"):
                _drain_split(candidate)
        if not normalized:
            for dom in ("code", "cyber", "general", "webdev", "music"):
                if dom != ref.subpath.lower():
                    _drain_split(dom)

    if not normalized:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"No MiMo rows found in {ref.repo!r} at revision {ref.revision}.",
            "Verify the dataset split names and that rows follow MiMo verl format.",
        )

    return normalized, truncated


def _select_package_domain(rows: Sequence[_NormalizedRow]) -> tuple[str, EnvDomain]:
    counts = Counter(r.domain for r in rows)
    top_domain, top_count = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    if len(counts) == 1 or top_count * 2 > len(rows):
        return top_domain, MIMO_DOMAIN_MAP[top_domain]
    return "general", EnvDomain.GENERAL


def _select_modalities(rows: Sequence[_NormalizedRow]) -> list[EnvModality]:
    seen: list[EnvModality] = []
    for r in rows:
        for mod in _DOMAIN_MODALITIES[r.domain]:
            if mod not in seen:
                seen.append(mod)
    return seen or [EnvModality.TEXT]


def _render_manifest_toml(
    *,
    name: str,
    title: str,
    summary: str,
    domain: EnvDomain,
    modalities: Sequence[EnvModality],
    answer_exposure: AnswerExposure,
    spdx: str,
    holder: str,
    source_url: str,
    splits: Mapping[str, int],
    max_turns: int,
    call_timeout_seconds: int,
    memory_mb: int,
) -> str:
    lines: list[str] = [
        f"schema = {_toml_str(MANIFEST_SCHEMA_ID)}",
        'api = "1"',
        f"name = {_toml_str(name)}",
        'version = "1.0.0"',
        f"kind = {_toml_str(PackageKind.HARBOR.value)}",
        f"title = {_toml_str(title)}",
        f"summary = {_toml_str(summary)}",
        f"domain = {_toml_str(domain.value)}",
        f"modalities = {json.dumps([m.value for m in modalities])}",
        "withheld = []",
        f"answer_exposure = {_toml_str(answer_exposure.value)}",
        "",
        "[license]",
        f"package = {_toml_str(spdx)}",
        f"holder = {_toml_str(holder)}",
        f"source_url = {_toml_str(source_url)}",
        'notice = "NOTICE"',
        "",
        "[harbor]",
        'root = "tasks"',
        "",
        "[splits]",
        f"train = {int(splits['train'])}",
        f"test = {int(splits['test'])}",
    ]
    if splits.get("validation", 0) > 0:
        lines.append(f"validation = {int(splits['validation'])}")

    lines.extend(
        [
            "",
            "[limits]",
            f"max_turns = {max(1, min(500, int(max_turns)))}",
            f"call_timeout_seconds = {max(1, min(600, int(call_timeout_seconds)))}",
            f"memory_mb = {max(64, min(16384, int(memory_mb)))}",
        ]
    )
    return "\n".join(lines) + "\n"


def _render_notice(
    *,
    ref: UpstreamRef,
    spdx: str,
    domains: Sequence[str],
) -> str:
    domain_list = ", ".join(sorted(set(domains)))
    return (
        f"MiMo Environment Package ({ref.repo})\n"
        f"Upstream Reference: {ref.canonical_ref}\n"
        f"Upstream URL: {ref.upstream_url}\n"
        f"Domains: {domain_list}\n"
        f"Upstream License: {spdx}\n\n"
        "Third-Party Attributions:\n"
        "- Upstream dataset rows and specifications from the pinned repository above.\n"
        "- Harbor setup/verification templates adapted from FineEnvs mimo-rl-explorer "
        "(mimo_harbor, Apache-2.0), XiaomiMiMo/verl (a2ad9f6, Apache-2.0), and "
        "XiaomiMiMo/mimoagent (467f0a1, MIT).\n"
    )


def _validate_pin_sidecar(pin: Mapping[str, Any]) -> None:
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        jsonschema.validate(instance=dict(pin), schema=schema)
    except jsonschema.ValidationError as exc:
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Generated {UPSTREAM_LOCK_FILENAME} failed schema validation: {exc.message}",
            "Check UpstreamRef fields and OCI digests.",
        ) from exc


class MiMoImporter:
    """Importer for XiaomiMiMo/MiMo-V2.6-RL-oss and MiMo verl-shaped datasets."""

    ecosystem: ClassVar[Ecosystem] = Ecosystem.MIMO

    def detect(self, probe: UpstreamProbe) -> float:
        """Score how strongly ``probe`` matches the MiMo RL ecosystem."""
        repo = probe.ref.repo
        if (
            repo.lower() == MIMO_CANONICAL_REPO.lower()
            or MIMO_HARBOR_REPO_RE.fullmatch(repo) is not None
        ):
            return 0.98

        cols = {col.lower() for col in probe.columns}
        verl_shaped = {"data_source", "ability", "agent_name", "extra_info"} <= cols
        has_instance_json = (
            "instance_json" in cols
            or "extra_info.instance_json" in cols
            or ("extra_info" in cols and "instance_json" in probe.readme_excerpt.lower())
        )
        has_mimo_tag = any(_MIMO_TAG_RE.search(tag) for tag in probe.tags)
        has_mimo_parquets = any(
            path in _MIMO_PARQUET_FILES for path in probe.file_paths
        )

        if has_instance_json and (verl_shaped or "extra_info" in cols or "instance_json" in cols):
            return 0.97
        if verl_shaped and (has_mimo_tag or has_mimo_parquets):
            return 0.90
        if has_mimo_tag and not any(
            path.endswith("task.toml") for path in probe.file_paths
        ):
            return 0.90
        return 0.0

    def materialize(
        self,
        ref: UpstreamRef,
        dest: Path,
        *,
        fetcher: Fetcher,
        license_ack: str | None = None,
        probe: UpstreamProbe | None = None,
    ) -> ImportResult:
        """Materialize a pinned MiMo upstream ref into a valid ALK Harbor package."""
        spdx, tier = _evaluate_upstream_license(
            ref=ref,
            probe=probe,
            fetcher=fetcher,
            license_ack=license_ack,
        )

        try:
            repo_files = {
                path: size for path, size in fetcher.list_files(ref)
            }
        except UpstreamImportError as exc:
            repo_files = {}
            if exc.code is ImportErrorCode.SIZE_LIMIT:
                list_top_level = getattr(fetcher, "list_top_level_files", None)
                list_sample = getattr(fetcher, "list_files_sample", None)
                try:
                    if callable(list_top_level):
                        repo_files = {
                            path: size for path, size in list_top_level(ref)
                        }
                    elif callable(list_sample):
                        repo_files = {
                            path: size
                            for path, size in list_sample(ref, max_items=1000)
                        }
                except Exception:
                    repo_files = {}
        except Exception:
            repo_files = {}

        rows, truncated = _collect_rows(ref, fetcher, probe, repo_files=repo_files)
        split_map, split_counts = _assign_deterministic_splits(rows)

        image_lock = load_image_lock()
        built_tasks: list[_BuiltTask] = []
        oci_digests: dict[str, str] = dict(ref.oci_digests)

        for row in rows:
            built = _build_harbor_task(
                row,
                assigned_split=split_map[row.task_id],
                ref=ref,
                fetcher=fetcher,
                repo_files=repo_files,
                image_lock=image_lock,
            )
            built_tasks.append(built)
            # Preserve original (un-mirrored) image key + sha256 digest in upstream.lock.json.
            oci_digests[built.pinned_image.original_lock_key] = built.pinned_image.digest

        dominant_key, env_domain = _select_package_domain(rows)
        modalities = _select_modalities(rows)
        pkg_name = _package_name(ref, dominant_key)
        holder = ref.repo.split("/", 1)[0]
        title = _sanitize_title(
            f"MiMo {dominant_key} ({ref.repo})",
            fallback="MiMo Harbor Environment",
        )
        summary = (
            f"Imported {len(built_tasks)} MiMo task(s) ({', '.join(sorted({t.domain for t in built_tasks}))}) "
            f"from {ref.repo}@{ref.revision[:12]} as digest-pinned Harbor tasks."
        )[:280]
        answer_exposure = (
            AnswerExposure.WITHHELD
            if (probe is not None and probe.private)
            else AnswerExposure.PUBLIC_UPSTREAM
        )
        max_turns = max(_STEPS[t.domain] for t in built_tasks)
        max_mem = max(_RESOURCES[t.domain][1] for t in built_tasks)

        manifest_toml = _render_manifest_toml(
            name=pkg_name,
            title=title,
            summary=summary,
            domain=env_domain,
            modalities=modalities,
            answer_exposure=answer_exposure,
            spdx=spdx,
            holder=holder,
            source_url=ref.upstream_url,
            splits=split_counts,
            max_turns=max_turns,
            call_timeout_seconds=300,
            memory_mb=max_mem,
        )
        notice_text = _render_notice(
            ref=ref,
            spdx=spdx,
            domains=[t.domain for t in built_tasks],
        )

        pin_payload: dict[str, Any] = {
            "schema": PIN_SCHEMA_ID,
            "ecosystem": self.ecosystem.value,
            "source_kind": ref.source_kind.value,
            "repo": ref.repo,
            "revision": ref.revision,
            "subpath": ref.subpath,
            "oci_digests": dict(sorted(oci_digests.items())),
            "upstream_url": ref.upstream_url,
            "license": {
                "spdx": spdx,
                "source_url": ref.upstream_url,
            },
            "tier": int(tier),
            "imported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "alk_version": str(ALK_VERSION or "0.0.0"),
        }
        _validate_pin_sidecar(pin_payload)

        dest_path = Path(dest)
        if dest_path.exists():
            if not dest_path.is_dir():
                raise UpstreamImportError(
                    ImportErrorCode.PATH_UNSAFE,
                    f"Destination path {str(dest_path)!r} exists and is not a directory.",
                    "Pass a new or empty directory to --dest.",
                    exit_code=2,
                )
            if any(dest_path.iterdir()):
                raise UpstreamImportError(
                    ImportErrorCode.PATH_UNSAFE,
                    f"Destination directory {str(dest_path)!r} is not empty.",
                    "Pass a new or empty directory to --dest so existing files are not overwritten.",
                    exit_code=2,
                )
        dest_path.mkdir(parents=True, exist_ok=True)

        (dest_path / MANIFEST_FILENAME).write_text(manifest_toml, encoding="utf-8")
        (dest_path / "NOTICE").write_text(notice_text, encoding="utf-8")
        (dest_path / UPSTREAM_LOCK_FILENAME).write_text(
            json.dumps(pin_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        for built in sorted(built_tasks, key=lambda t: t.task_slug):
            task_root = dest_path / "tasks" / built.task_slug
            for rel_path, content in sorted(built.files.items()):
                file_path = task_root / rel_path
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_bytes(content)
                if rel_path.endswith(".sh"):
                    file_path.chmod(0o755)

        loaded_manifest: EnvPackageManifest = load_manifest(dest_path)
        env_files.select(dest_path, loaded_manifest)

        notes: list[str] = []
        has_music = any(t.domain == "music" for t in built_tasks)
        all_have_solution_and_tests = all(
            t.has_solution and t.has_test_script for t in built_tasks
        )
        if has_music:
            certifiable = False
            notes.append(
                "MiMo 'music' domain relies on the external music_scorer/abcmidi scorer "
                "and is marked certifiable=False."
            )
        elif not all_have_solution_and_tests:
            certifiable = False
            notes.append(
                "One or more MiMo tasks lack a reference solution under solution/ or "
                "tests/test.sh; marked certifiable=False."
            )
        else:
            certifiable = True

        mirror_val = os.environ.get(MIRROR_ENV_VAR, "").strip()
        if mirror_val:
            notes.append(
                f"Container image references rewritten via {MIRROR_ENV_VAR}={mirror_val!r}; "
                f"original digests preserved in {UPSTREAM_LOCK_FILENAME}."
            )
        if truncated:
            notes.append(
                f"Upstream dataset truncated to {MAX_IMPORT_TASKS} tasks to satisfy "
                f"ALK certification limit (MAX_PACKAGE_TASKS={MAX_IMPORT_TASKS})."
            )

        return ImportResult(
            package_dir=dest_path,
            manifest=loaded_manifest,
            pin=pin_payload,
            certifiable=certifiable,
            tier=tier,
            notes=tuple(notes),
        )


register(MiMoImporter())
