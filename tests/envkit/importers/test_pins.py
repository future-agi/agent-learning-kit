"""Tests for immutable upstream ref and OCI digest pinning helpers."""

from __future__ import annotations

import pytest

from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    ImportErrorCode,
    SourceKind,
    UpstreamImportError,
)
from fi.alk.envkit.importers.pins import (
    parse_floating_ref,
    parse_pinned_ref,
    rewrite_image_to_mirror,
    validate_oci_image_pinned,
)

SHA_A = "a" * 40
SHA_B = "0123456789abcdef" * 2 + "01234567"
DIGEST_1 = "sha256:" + ("c" * 64)


@pytest.mark.parametrize(
    ("raw", "expected_kind", "expected_repo", "expected_rev", "expected_subpath"),
    [
        (
            f"hf://datasets/FineEnvs/sample@{SHA_A}",
            SourceKind.HF_DATASET,
            "FineEnvs/sample",
            SHA_A,
            "",
        ),
        (
            f"hf://datasets/FineEnvs/sample@{SHA_A}#tasks/set1",
            SourceKind.HF_DATASET,
            "FineEnvs/sample",
            SHA_A,
            "tasks/set1",
        ),
        (
            f"hf://spaces/org-name/space_1@{SHA_B}",
            SourceKind.HF_SPACE,
            "org-name/space_1",
            SHA_B,
            "",
        ),
        (
            f"hf://spaces/org-name/space_1@{SHA_B}#app/env",
            SourceKind.HF_SPACE,
            "org-name/space_1",
            SHA_B,
            "app/env",
        ),
        (
            f"gh://future-agi/agent-learning-kit@{SHA_A}",
            SourceKind.GITHUB,
            "future-agi/agent-learning-kit",
            SHA_A,
            "",
        ),
        (
            f"gh://future-agi/agent-learning-kit@{SHA_A}#examples/harbor",
            SourceKind.GITHUB,
            "future-agi/agent-learning-kit",
            SHA_A,
            "examples/harbor",
        ),
    ],
)
def test_parse_pinned_ref_valid(
    raw: str,
    expected_kind: SourceKind,
    expected_repo: str,
    expected_rev: str,
    expected_subpath: str,
) -> None:
    ref = parse_pinned_ref(raw, ecosystem=Ecosystem.MIMO)
    assert ref.ecosystem is Ecosystem.MIMO
    assert ref.source_kind is expected_kind
    assert ref.repo == expected_repo
    assert ref.revision == expected_rev
    assert ref.subpath == expected_subpath
    assert ref.canonical_ref == raw


def test_parse_pinned_ref_default_ecosystem() -> None:
    ref = parse_pinned_ref(f"hf://datasets/org/name@{SHA_A}")
    assert ref.ecosystem is Ecosystem.HARBOR


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "hf://datasets/FineEnvs/sample",
        "hf://datasets/FineEnvs/sample@main",
        "hf://datasets/FineEnvs/sample@HEAD",
        "hf://datasets/FineEnvs/sample@v1.0.0",
        "hf://datasets/FineEnvs/sample@refs/heads/main",
        "hf://datasets/FineEnvs/sample@",
        f"hf://datasets/FineEnvs/sample@{SHA_A[:39]}",
        f"hf://datasets/FineEnvs/sample@{SHA_A.upper()}",
        f"hf://datasets/FineEnvs/sample@{SHA_A}@extra",
        "hf://datasets/FineEnvs/sample:latest",
        "hf://spaces/org/space@main",
        "gh://org/repo",
        "gh://org/repo@main",
        "gh://org/repo@v2.3.4",
        "ubuntu:latest",
        "python:3.11",
        "ghcr.io/foo/bar:latest",
        "ghcr.io/foo/bar:v1.2.3",
        "docker.io/library/python:3.12-slim",
        "org/repo@main",
        "https://huggingface.co/datasets/org/repo:latest",
    ],
)
def test_parse_pinned_ref_hard_rejects_floating_refs(bad_ref: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        parse_pinned_ref(bad_ref)
    assert exc_info.value.code is ImportErrorCode.FLOATING_REF
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    "unsupported_scheme_ref",
    [
        f"hf://models/org/name@{SHA_A}",
        f"https://huggingface.co/datasets/org/name@{SHA_A}",
        f"http://github.com/org/repo@{SHA_A}",
        f"file:///etc/passwd@{SHA_A}",
    ],
)
def test_parse_pinned_ref_rejects_unsupported_schemes(unsupported_scheme_ref: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        parse_pinned_ref(unsupported_scheme_ref)
    assert exc_info.value.code is ImportErrorCode.FORMAT_UNRECOGNIZED
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    "unsafe_ref",
    [
        f" hf://datasets/org/name@{SHA_A}",
        f"hf://datasets/org/name@{SHA_A}\n",
        f"hf://datasets/org/name@{SHA_A}#",
        f"hf://datasets/org/name@{SHA_A}#../escape",
        f"hf://datasets/org/name@{SHA_A}#/abs",
        f"hf://datasets/org/name@{SHA_A}#a\\b",
        f"hf://datasets/../etc@{SHA_A}",
        f"gh://onlyone@{SHA_A}",
    ],
)
def test_parse_pinned_ref_rejects_unsafe_paths(unsafe_ref: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        parse_pinned_ref(unsafe_ref)
    assert exc_info.value.code is ImportErrorCode.PATH_UNSAFE
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "hf://datasets/FineEnvs/sample",
            (SourceKind.HF_DATASET, "FineEnvs/sample", "main", ""),
        ),
        (
            "hf://datasets/FineEnvs/sample@main#tasks/a",
            (SourceKind.HF_DATASET, "FineEnvs/sample", "main", "tasks/a"),
        ),
        (
            "hf://spaces/org/app@v1.0",
            (SourceKind.HF_SPACE, "org/app", "v1.0", ""),
        ),
        (
            "gh://future-agi/alk",
            (SourceKind.GITHUB, "future-agi/alk", "HEAD", ""),
        ),
        (
            "gh://future-agi/alk@release/v2#sub/dir",
            (SourceKind.GITHUB, "future-agi/alk", "release/v2", "sub/dir"),
        ),
        (
            f"gh://future-agi/alk@{SHA_A}",
            (SourceKind.GITHUB, "future-agi/alk", SHA_A, ""),
        ),
    ],
)
def test_parse_floating_ref_valid(
    raw: str,
    expected: tuple[SourceKind, str, str, str],
) -> None:
    assert parse_floating_ref(raw) == expected


@pytest.mark.parametrize(
    "bad_floating",
    [
        "hf://datasets/org/repo@",
        "hf://datasets/org/repo@a@b",
        "hf://datasets/org/repo@../main",
        "gh://org/repo@main#../escape",
        "gh://badrepo",
    ],
)
def test_parse_floating_ref_rejects_invalid(bad_floating: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        parse_floating_ref(bad_floating)
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("image_ref", "expected_repo", "expected_digest"),
    [
        (f"python@{DIGEST_1}", "python", DIGEST_1),
        (f"docker.io/library/python@{DIGEST_1}", "docker.io/library/python", DIGEST_1),
        (f"ghcr.io/org/image@{DIGEST_1}", "ghcr.io/org/image", DIGEST_1),
        (f"localhost:5000/org/image@{DIGEST_1}", "localhost:5000/org/image", DIGEST_1),
        (f"ghcr.io/org/image:1.2.3@{DIGEST_1}", "ghcr.io/org/image", DIGEST_1),
    ],
)
def test_validate_oci_image_pinned_valid(
    image_ref: str,
    expected_repo: str,
    expected_digest: str,
) -> None:
    assert validate_oci_image_pinned(image_ref) == (expected_repo, expected_digest)


@pytest.mark.parametrize(
    "bad_image",
    [
        "",
        "python",
        "python:latest",
        "python:3.11",
        "ghcr.io/org/image:latest",
        "ghcr.io/org/image:v1.0.0",
        f"ghcr.io/org/image:latest@{DIGEST_1}",
        "ghcr.io/org/image@sha256:short",
        f"ghcr.io/org/image@{DIGEST_1.upper()}",
        "ghcr.io/org/image@md5:" + ("a" * 32),
        f"https://ghcr.io/org/image@{DIGEST_1}",
        f"ghcr.io/../image@{DIGEST_1}",
        f"ghcr.io/org/image@{DIGEST_1} ",
    ],
)
def test_validate_oci_image_pinned_rejects_unpinned_or_malformed(bad_image: str) -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        validate_oci_image_pinned(bad_image)
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED
    assert exc_info.value.exit_code == 2


def test_rewrite_image_to_mirror() -> None:
    image_ref = f"ghcr.io/org/env-runner@{DIGEST_1}"

    # No mirror configured -> canonical pinned ref unchanged
    assert rewrite_image_to_mirror(image_ref, None) == (
        image_ref,
        "ghcr.io/org/env-runner",
        DIGEST_1,
    )
    assert rewrite_image_to_mirror(image_ref, "   ") == (
        image_ref,
        "ghcr.io/org/env-runner",
        DIGEST_1,
    )

    # Mirror configured -> rewritten with digest preserved
    mirror = "us-central1-docker.pkg.dev/futureagi/env-hub-mirror/"
    rewritten, orig_repo, digest = rewrite_image_to_mirror(image_ref, mirror)
    assert rewritten == (
        f"us-central1-docker.pkg.dev/futureagi/env-hub-mirror/ghcr.io/org/env-runner@{DIGEST_1}"
    )
    assert orig_repo == "ghcr.io/org/env-runner"
    assert digest == DIGEST_1

    # Already mirrored -> no double prefix
    rewritten2, orig_repo2, digest2 = rewrite_image_to_mirror(rewritten, mirror)
    assert rewritten2 == rewritten
    assert orig_repo2 == "us-central1-docker.pkg.dev/futureagi/env-hub-mirror/ghcr.io/org/env-runner"
    assert digest2 == DIGEST_1


def test_rewrite_image_to_mirror_rejects_unpinned_image_and_bad_prefix() -> None:
    with pytest.raises(UpstreamImportError) as exc_info:
        rewrite_image_to_mirror("python:latest", "mirror.example.com/oci")
    assert exc_info.value.code is ImportErrorCode.DIGEST_REQUIRED

    with pytest.raises(UpstreamImportError) as exc_info2:
        rewrite_image_to_mirror(f"python@{DIGEST_1}", "https://mirror.example.com/oci")
    assert exc_info2.value.code is ImportErrorCode.PATH_UNSAFE
