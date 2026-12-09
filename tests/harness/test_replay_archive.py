"""Tests for `fi.alk.harness.url_gym.replay_archive`: ArchiveWriter, ReplayArchive, and alias validation."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.url_gym.replay_archive import (
    MAX_REPLAY_ALIASES,
    REPLAY_ARCHIVE_SCHEMA,
    ArchiveWriter,
    ReplayArchive,
    ReplayIntegrityError,
    validate_replay_aliases,
)
from fi.alk.harness.url_gym.replay_matcher import (
    EmptyResultStub,
    ReplayHit,
    ReplayRequest,
    ReplayRules,
    ReplayStub,
    resolve,
)


def test_archive_writer_roundtrip_dedup_csp_hashes_and_replay_store(
    tmp_path: Path,
) -> None:
    inline_js = "window.__boot = true;"
    inline_css = "body { color: #111; }"
    expected_js_hash = (
        "'sha256-"
        + base64.b64encode(hashlib.sha256(inline_js.encode("utf-8")).digest()).decode(
            "ascii"
        )
        + "'"
    )
    expected_css_hash = (
        "'sha256-"
        + base64.b64encode(hashlib.sha256(inline_css.encode("utf-8")).digest()).decode(
            "ascii"
        )
        + "'"
    )
    html_body = (
        "<!doctype html><html><head>"
        f"<style>{inline_css}</style>"
        '<script src="https://cdn.acme.com/app.js"></script>'
        f"<script>{inline_js}</script>"
        '<script type="application/json">{"ignored":true}</script>'
        "</head><body><h1>Docs</h1></body></html>"
    ).encode("utf-8")
    shared_json = b'{"items":["a","b"],"total":2}'

    rules = ReplayRules(
        volatile_params=frozenset({"session_nonce"}),
        token_sort_params=frozenset({"q"}),
        empty_result_stubs=(
            EmptyResultStub(path_glob="/api/search*", body=b'{"items":[],"total":0}'),
        ),
    )

    replay_dir = tmp_path / "replay"
    with ArchiveWriter(replay_dir, rules=rules) as writer:
        shell_tok = writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/",
            status=200,
            resp_headers={"Content-Type": "text/html; charset=utf-8"},
            resp_body=html_body,
        )
        writer.add_spa_shell("docs.acme.com", "/", shell_tok)
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/api/items",
            query="q=beta+alpha&session_nonce=xyz",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=shared_json,
        )
        # Duplicate response body must be deduplicated in blobs.pack.
        writer.add_exchange(
            method="GET",
            origin="https://cdn.acme.com",
            path="/mirror/items.json",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=shared_json,
        )
        writer.add_not_found_page("docs.acme.com", b"<h1>Custom 404</h1>")
        manifest = writer.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=1337,
            start_url="https://docs.acme.com/",
            canonical_host="acme-docs.test",
            site_host_aliases={
                "docs.acme.com": "acme-docs.test",
                "cdn.acme.com": "acme-docs.test",
            },
        )

    assert manifest["schema_version"] == REPLAY_ARCHIVE_SCHEMA
    assert manifest["csp"]["script_hashes"] == [expected_js_hash]
    assert manifest["csp"]["style_hashes"] == [expected_css_hash]
    assert manifest["csp"]["origins"] == [
        "https://cdn.acme.com",
        "https://docs.acme.com",
    ]
    assert manifest["stats"]["exchanges"] == 3
    assert manifest["stats"]["origins"] == 2
    # Deduplicated blobs.pack holds html_body + shared_json once, not twice.
    assert (replay_dir / "blobs.pack").stat().st_size == len(html_body) + len(
        shared_json
    )

    with ReplayArchive.open(replay_dir) as archive:
        # Exact hit
        hit = resolve(
            archive,
            ReplayRequest(method="GET", origin="docs.acme.com", path="/"),
        )
        assert isinstance(hit, ReplayHit)
        assert archive.read_blob(hit.exchange) == html_body

        # Tier 2 rule key (token-sorted query + volatile param stripped)
        rule_hit = resolve(
            archive,
            ReplayRequest(
                method="GET",
                origin="docs.acme.com",
                path="/api/items",
                query="q=alpha+beta&session_nonce=other",
            ),
        )
        assert isinstance(rule_hit, ReplayHit)
        assert archive.read_blob(rule_hit.exchange) == shared_json

        # Deduplicated second exchange resolves to the same bytes
        mirror_hit = resolve(
            archive,
            ReplayRequest(
                method="GET", origin="cdn.acme.com", path="/mirror/items.json"
            ),
        )
        assert isinstance(mirror_hit, ReplayHit)
        assert archive.read_blob(mirror_hit.exchange) == shared_json

        # Tier 3 SPA shell fallback
        spa_hit = resolve(
            archive,
            ReplayRequest(
                method="GET",
                origin="docs.acme.com",
                path="/guides/getting-started",
                headers={"Accept": "text/html"},
            ),
        )
        assert isinstance(spa_hit, ReplayHit)
        assert archive.read_blob(spa_hit.exchange) == html_body

        # Captured 404 page
        assert archive.lookup_not_found_page("docs.acme.com") == b"<h1>Custom 404</h1>"

        # Empty result stub from serialized ReplayRules
        stub = resolve(
            archive,
            ReplayRequest(method="GET", origin="docs.acme.com", path="/api/search"),
        )
        assert isinstance(stub, ReplayStub)
        assert stub.kind == "empty_result_stub"
        assert stub.body == b'{"items":[],"total":0}'


def test_empty_blobs_pack_opens_and_reads_cleanly(tmp_path: Path) -> None:
    replay_dir = tmp_path / "empty_pack"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="POST",
            origin="https://docs.acme.com",
            path="/ping",
            status=204,
            resp_body=b"",
        )
        writer.finalize(canonical_host="acme-docs.test")

    assert (replay_dir / "blobs.pack").stat().st_size == 0
    with ReplayArchive.open(replay_dir) as archive:
        hit = resolve(
            archive,
            ReplayRequest(method="POST", origin="docs.acme.com", path="/ping"),
        )
        assert isinstance(hit, ReplayHit)
        assert archive.read_blob(hit.exchange) == b""


def test_corrupted_blobs_pack_fails_sha256_verification_on_read(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "tampered"
    payload = b"hello deterministic replay world"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/hello.txt",
            status=200,
            resp_headers={"Content-Type": "text/plain"},
            resp_body=payload,
        )
        writer.finalize(canonical_host="acme-docs.test")

    # Flip one byte inside blobs.pack
    pack_path = replay_dir / "blobs.pack"
    raw = bytearray(pack_path.read_bytes())
    raw[0] ^= 0xFF
    pack_path.write_bytes(bytes(raw))

    with ReplayArchive.open(replay_dir) as archive:
        hit = resolve(
            archive,
            ReplayRequest(method="GET", origin="docs.acme.com", path="/hello.txt"),
        )
        assert isinstance(hit, ReplayHit)
        with pytest.raises(ReplayIntegrityError, match="blob digest mismatch"):
            archive.read_blob(hit.exchange)


def test_archive_writer_produces_byte_identical_sqlite_and_pack_regardless_of_order(
    tmp_path: Path,
) -> None:
    exchanges = [
        dict(
            method="GET",
            origin="https://docs.acme.com",
            path="/b",
            query="z=2&a=1",
            status=200,
            resp_headers={"Content-Type": "text/plain"},
            resp_body=b"body-b",
            seq=0,
        ),
        dict(
            method="GET",
            origin="https://cdn.acme.com",
            path="/a.js",
            query="",
            status=200,
            resp_headers={"Content-Type": "application/javascript"},
            resp_body=b"console.log('a');",
            seq=0,
        ),
        dict(
            method="GET",
            origin="https://docs.acme.com",
            path="/poll",
            query="",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"step":1}',
            seq=0,
        ),
        dict(
            method="GET",
            origin="https://docs.acme.com",
            path="/poll",
            query="",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"step":2}',
            seq=1,
        ),
    ]

    dir_a = tmp_path / "run_a"
    with ArchiveWriter(dir_a) as w_a:
        for ex in exchanges:
            w_a.add_exchange(**ex)
        w_a.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=42,
            start_url="https://docs.acme.com/",
            canonical_host="acme-docs.test",
        )

    dir_b = tmp_path / "run_b"
    with ArchiveWriter(dir_b) as w_b:
        for ex in reversed(exchanges):
            w_b.add_exchange(**ex)
        w_b.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=42,
            start_url="https://docs.acme.com/",
            canonical_host="acme-docs.test",
        )

    assert (dir_a / "blobs.pack").read_bytes() == (dir_b / "blobs.pack").read_bytes()
    assert (dir_a / "index.sqlite").read_bytes() == (
        dir_b / "index.sqlite"
    ).read_bytes()
    assert json.loads((dir_a / "manifest.json").read_text(encoding="utf-8")) == (
        json.loads((dir_b / "manifest.json").read_text(encoding="utf-8"))
    )


def test_archive_writer_enforces_max_bytes_limit(tmp_path: Path) -> None:
    replay_dir = tmp_path / "oversized"
    with ArchiveWriter(replay_dir, max_bytes=128) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/big",
            resp_body=b"x" * 256,
        )
        with pytest.raises(ReleaseError) as exc:
            writer.finalize(canonical_host="acme-docs.test")
    assert exc.value.code == "replay_archive_too_large"


def test_validate_replay_aliases_accepts_valid_and_max_64() -> None:
    aliases = {f"h{i}.acme.com": "acme-docs.test" for i in range(MAX_REPLAY_ALIASES)}
    validated = validate_replay_aliases(
        aliases,
        "acme-docs.test",
        manifest_origins=set(aliases),
    )
    assert len(validated) == MAX_REPLAY_ALIASES
    assert validated["h0.acme.com"] == "acme-docs.test"


@pytest.mark.parametrize(
    "bad_aliases,canonical,origins",
    [
        # IP literals (IPv4, IMDS, IPv6, numeric last label)
        ({"127.0.0.1": "acme.test"}, "acme.test", None),
        ({"169.254.169.254": "acme.test"}, "acme.test", None),
        ({"10.0.0.1": "acme.test"}, "acme.test", None),
        ({"::1": "acme.test"}, "acme.test", None),
        ({"[::1]": "acme.test"}, "acme.test", None),
        ({"999.999.999.999": "acme.test"}, "acme.test", None),
        ({"app.12345": "acme.test"}, "acme.test", None),
        # localhost & metadata
        ({"localhost": "acme.test"}, "acme.test", None),
        ({"sub.localhost": "acme.test"}, "acme.test", None),
        ({"metadata": "acme.test"}, "acme.test", None),
        ({"metadata.google.internal": "acme.test"}, "acme.test", None),
        ({"metadata.acme.com": "acme.test"}, "acme.test", None),
        # Reserved TLDs
        ({"app.acme.test": "acme.test"}, "acme.test", None),
        ({"printer.local": "acme.test"}, "acme.test", None),
        ({"bad.invalid": "acme.test"}, "acme.test", None),
        ({"svc.internal": "acme.test"}, "acme.test", None),
        ({"site.example": "acme.test"}, "acme.test", None),
        # Wrong target
        ({"docs.acme.com": "other.test"}, "acme.test", None),
        # Missing from manifest_origins
        ({"cdn.acme.com": "acme.test"}, "acme.test", {"docs.acme.com"}),
        # Wildcard / scheme / port
        ({"*.acme.com": "acme.test"}, "acme.test", None),
        ({"https://docs.acme.com": "acme.test"}, "acme.test", None),
        ({"docs.acme.com:443": "acme.test"}, "acme.test", None),
        # Exceeds 64 keys
        (
            {f"h{i}.acme.com": "acme.test" for i in range(MAX_REPLAY_ALIASES + 1)},
            "acme.test",
            None,
        ),
    ],
)
def test_validate_replay_aliases_rejects_invalid_entries(
    bad_aliases: dict[str, str],
    canonical: str,
    origins: set[str] | None,
) -> None:
    with pytest.raises(ReleaseError) as exc:
        validate_replay_aliases(bad_aliases, canonical, manifest_origins=origins)
    assert exc.value.code == "replay_aliases_invalid"
