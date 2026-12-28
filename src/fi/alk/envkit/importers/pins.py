"""Strict immutable upstream reference and OCI digest pinning helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from .contracts import (
    OCI_DIGEST_RE,
    REPO_RE,
    SHA40_RE,
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    UpstreamImportError,
    UpstreamRef,
    _validate_subpath,
)

__all__ = [
    "parse_floating_ref",
    "parse_pinned_ref",
    "rewrite_image_to_mirror",
    "validate_oci_image_pinned",
]

_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_OCI_REPO_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z", re.ASCII
)
_OCI_REGISTRY_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]{1,5})?\Z", re.ASCII
)
_OCI_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}\Z", re.ASCII
)
_FLOATING_REV_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z", re.ASCII
)

_SCHEME_PREFIXES: Final[tuple[tuple[str, SourceKind, str], ...]] = (
    ("hf://datasets/", SourceKind.HF_DATASET, "main"),
    ("hf://spaces/", SourceKind.HF_SPACE, "main"),
    ("gh://", SourceKind.GITHUB, "HEAD"),
)


def _split_scheme_and_subpath(
    raw: str,
    *,
    allow_floating: bool,
) -> tuple[SourceKind, str, str, str]:
    if not isinstance(raw, str) or not raw:
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            "Upstream reference must be a non-empty string.",
            "Pass 'hf://datasets/<org>/<name>@<40hex>', 'hf://spaces/<org>/<name>@<40hex>', or 'gh://<org>/<repo>@<40hex>'.",
            exit_code=2,
        )
    if raw != raw.strip() or _CONTROL_CHAR_RE.search(raw):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Upstream reference contains leading/trailing whitespace or control characters: {raw!r}.",
            "Remove whitespace and control characters from the upstream reference.",
            exit_code=2,
        )

    matched_prefix: tuple[str, SourceKind, str] | None = None
    for prefix, kind, default_branch in _SCHEME_PREFIXES:
        if raw.startswith(prefix):
            matched_prefix = (prefix, kind, default_branch)
            break

    if matched_prefix is None:
        if "://" not in raw:
            raise UpstreamImportError(
                ImportErrorCode.FLOATING_REF,
                f"Unpinned or unsupported upstream reference {raw!r} (expected pinned hf://datasets/, hf://spaces/, or gh:// ref).",
                "Pin container images with '@sha256:<64hex>' and pass upstream refs as 'hf://datasets/<org>/<name>@<40hex>', 'hf://spaces/<org>/<name>@<40hex>', or 'gh://<org>/<repo>@<40hex>'.",
                exit_code=2,
            )
        if ":latest" in raw:
            raise UpstreamImportError(
                ImportErrorCode.FLOATING_REF,
                f"Floating ':latest' reference is not allowed: {raw!r}.",
                "Resolve to a 40-character lowercase hex commit SHA first.",
                exit_code=2,
            )
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Unsupported upstream reference scheme in {raw!r}.",
            "Use 'hf://datasets/<org>/<name>@<40hex>', 'hf://spaces/<org>/<name>@<40hex>', or 'gh://<org>/<repo>@<40hex>'.",
            exit_code=2,
        )

    prefix, source_kind, default_branch = matched_prefix
    remainder = raw[len(prefix) :]

    subpath = ""
    if "#" in remainder:
        body, raw_subpath = remainder.split("#", 1)
        if not raw_subpath:
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Empty '#subpath' fragment in upstream reference {raw!r}.",
                "Either omit '#' or provide a clean relative POSIX subpath after '#'.",
                exit_code=2,
            )
        subpath = _validate_subpath(raw_subpath)
    else:
        body = remainder

    if not body:
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF if not allow_floating else ImportErrorCode.PATH_UNSAFE,
            f"Missing repository identifier in upstream reference {raw!r}.",
            "Provide '<org>/<name>@<40hex>'.",
            exit_code=2,
        )

    return source_kind, body, default_branch, subpath


def parse_pinned_ref(
    raw: str,
    *,
    ecosystem: Ecosystem | None = None,
    oci_digests: Mapping[str, str] | None = None,
) -> UpstreamRef:
    """Parse a strictly pinned upstream ref into an immutable ``UpstreamRef``.

    Accepted forms ONLY:
    - ``hf://datasets/<org>/<name>@<40hex>[#subpath]``
    - ``hf://spaces/<org>/<name>@<40hex>[#subpath]``
    - ``gh://<org>/<repo>@<40hex>[#subpath]``

    Hard-rejects floating refs (``@main``, branches, tags, missing ``@``,
    ``:latest``, unpinned OCI tags) with ``ImportErrorCode.FLOATING_REF`` (exit_code=2).
    """
    source_kind, body, _default_branch, subpath = _split_scheme_and_subpath(
        raw, allow_floating=False
    )

    if "@" not in body:
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            f"Upstream reference {raw!r} is missing an immutable '@<40hex>' commit SHA pin.",
            f"Run 'alk env import --resolve {raw}' first to resolve it to a 40-char commit SHA.",
            exit_code=2,
        )

    repo, revision = body.split("@", 1)
    if "@" in revision:
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            f"Upstream reference {raw!r} contains unexpected extra '@' characters.",
            "Pin the reference with a single '@<40hex>' commit SHA.",
            exit_code=2,
        )

    if ":" in repo:
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            f"Upstream reference {raw!r} contains a tag separator ':' instead of a pinned '@<40hex>' SHA.",
            f"Run 'alk env import --resolve {raw}' or supply a clean '<org>/<name>@<40hex>' reference.",
            exit_code=2,
        )

    if not REPO_RE.fullmatch(repo) or ".." in repo:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Invalid upstream repository identifier {repo!r} in {raw!r}.",
            "Use '<org>/<name>' with ASCII alphanumeric, '.', '_', or '-' characters only.",
            exit_code=2,
        )

    if not SHA40_RE.fullmatch(revision):
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            f"Upstream revision {revision!r} is not a 40-char lowercase hex commit SHA.",
            f"Run 'alk env import --resolve {raw}' first to resolve a floating ref to a commit SHA.",
            exit_code=2,
        )

    resolved_ecosystem = (
        ecosystem
        if isinstance(ecosystem, Ecosystem)
        else (Ecosystem(ecosystem) if ecosystem is not None else Ecosystem.HARBOR)
    )
    return UpstreamRef(
        ecosystem=resolved_ecosystem,
        source_kind=source_kind,
        repo=repo,
        revision=revision,
        subpath=subpath,
        oci_digests=oci_digests or {},
    )


def parse_floating_ref(raw: str) -> tuple[SourceKind, str, str, str]:
    """Parse a floating (or pinned) upstream ref for ``--resolve`` ONLY.

    Returns ``(source_kind, repo, branch_or_ref, subpath)``.
    """
    source_kind, body, default_branch, subpath = _split_scheme_and_subpath(
        raw, allow_floating=True
    )

    if "@" in body:
        repo, branch_or_ref = body.split("@", 1)
        if "@" in branch_or_ref or not branch_or_ref:
            raise UpstreamImportError(
                ImportErrorCode.FLOATING_REF,
                f"Malformed '@ref' in upstream reference {raw!r}.",
                "Use '<org>/<name>' or '<org>/<name>@<branch_or_tag_or_sha>'.",
                exit_code=2,
            )
    else:
        repo = body
        branch_or_ref = default_branch

    if not REPO_RE.fullmatch(repo) or ".." in repo:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Invalid upstream repository identifier {repo!r} in {raw!r}.",
            "Use '<org>/<name>' with ASCII alphanumeric, '.', '_', or '-' characters only.",
            exit_code=2,
        )

    if (
        not _FLOATING_REV_RE.fullmatch(branch_or_ref)
        or ".." in branch_or_ref
        or "//" in branch_or_ref
        or branch_or_ref.endswith("/")
    ):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Invalid upstream branch or ref name {branch_or_ref!r} in {raw!r}.",
            "Provide a clean branch, tag, or 40-char commit SHA.",
            exit_code=2,
        )

    return source_kind, repo, branch_or_ref, subpath


def _validate_oci_repo_path(repo: str, *, raw_label: str) -> str:
    if (
        not repo
        or repo != repo.strip()
        or _CONTROL_CHAR_RE.search(repo)
        or "://" in repo
        or "\\" in repo
        or repo.startswith("/")
        or repo.endswith("/")
    ):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Invalid OCI image repository in {raw_label!r}.",
            "Provide '<registry>/<repo>@sha256:<64hex>' or '<image>@sha256:<64hex>'.",
            exit_code=2,
        )

    parts = repo.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Unsafe or empty path segment in OCI image reference {raw_label!r}.",
            "Provide a clean OCI image repository with an explicit '@sha256:<64hex>' digest.",
            exit_code=2,
        )

    first = parts[0]
    if len(parts) > 1 and ("." in first or ":" in first or first == "localhost"):
        if not _OCI_REGISTRY_RE.fullmatch(first):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Invalid OCI registry host {first!r} in {raw_label!r}.",
                "Provide a valid registry host and pinned '@sha256:<64hex>' digest.",
                exit_code=2,
            )
        repo_segments = parts[1:]
    else:
        repo_segments = parts

    for segment in repo_segments:
        if not _OCI_REPO_SEGMENT_RE.fullmatch(segment):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"Invalid OCI repository segment {segment!r} in {raw_label!r}.",
                "Pin every container image with an explicit '@sha256:<64hex>' digest.",
                exit_code=2,
            )

    return repo


def validate_oci_image_pinned(image_ref: str) -> tuple[str, str]:
    """Validate an OCI image reference is immutably pinned to ``@sha256:<64hex>``.

    Returns ``(repo, "sha256:<64hex>")``. Raises ``ImportErrorCode.DIGEST_REQUIRED``
    on ``:latest``, unpinned ``:tag``, missing digest, or malformed digest.
    """
    if not isinstance(image_ref, str) or not image_ref or image_ref != image_ref.strip():
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI image reference must be a non-empty string without surrounding whitespace: {image_ref!r}.",
            "Pin every container image with an explicit '@sha256:<64hex>' digest.",
            exit_code=2,
        )
    if _CONTROL_CHAR_RE.search(image_ref) or any(ch.isspace() for ch in image_ref):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI image reference contains invalid whitespace or control characters: {image_ref!r}.",
            "Pin every container image with an explicit '@sha256:<64hex>' digest.",
            exit_code=2,
        )

    if "@" not in image_ref:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI image {image_ref!r} is not pinned by digest (unpinned tag or ':latest' is forbidden).",
            "Replace the tag with an immutable '@sha256:<64hex>' digest.",
            exit_code=2,
        )

    raw_repo, digest = image_ref.split("@", 1)
    if "@" in digest or not OCI_DIGEST_RE.fullmatch(digest):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI image {image_ref!r} has invalid or unpinned digest {digest!r}.",
            "Every container image must be pinned to '@sha256:<64 lowercase hex>'.",
            exit_code=2,
        )

    # Check if the last path segment carries an informational `:tag`
    slash_idx = raw_repo.rfind("/")
    last_segment = raw_repo[slash_idx + 1 :] if slash_idx >= 0 else raw_repo
    if ":" in last_segment:
        seg_name, tag = last_segment.rsplit(":", 1)
        if tag == "latest" or not _OCI_TAG_RE.fullmatch(tag):
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                f"OCI image {image_ref!r} uses disallowed tag {tag!r}.",
                "Remove ':latest' and pin solely by '@sha256:<64hex>'.",
                exit_code=2,
            )
        prefix = raw_repo[: slash_idx + 1] if slash_idx >= 0 else ""
        raw_repo = f"{prefix}{seg_name}"

    clean_repo = _validate_oci_repo_path(raw_repo, raw_label=image_ref)
    return clean_repo, digest


def rewrite_image_to_mirror(
    image_ref: str,
    mirror_prefix: str | None,
) -> tuple[str, str, str]:
    """Validate an OCI image is digest-pinned and optionally rewrite to a registry mirror.

    Returns ``(rewritten_ref, orig_repo, digest)``.
    """
    orig_repo, digest = validate_oci_image_pinned(image_ref)
    if mirror_prefix is None or not mirror_prefix.strip():
        return f"{orig_repo}@{digest}", orig_repo, digest

    clean_prefix = mirror_prefix.strip().rstrip("/")
    if (
        not clean_prefix
        or _CONTROL_CHAR_RE.search(clean_prefix)
        or any(ch.isspace() for ch in clean_prefix)
        or "://" in clean_prefix
        or "\\" in clean_prefix
        or ".." in clean_prefix.split("/")
    ):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Invalid OCI mirror prefix: {mirror_prefix!r}.",
            "Set ENV_HUB_REGISTRY_MIRROR to a clean '<host>[/<path>]' registry prefix without a URL scheme.",
            exit_code=2,
        )
    _validate_oci_repo_path(clean_prefix, raw_label=mirror_prefix)

    if orig_repo == clean_prefix or orig_repo.startswith(f"{clean_prefix}/"):
        rewritten_repo = orig_repo
    else:
        rewritten_repo = f"{clean_prefix}/{orig_repo}"

    return f"{rewritten_repo}@{digest}", orig_repo, digest
