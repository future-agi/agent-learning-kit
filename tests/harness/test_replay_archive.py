"""Tests for `fi.alk.harness.url_gym.replay_archive`: ArchiveWriter, ReplayArchive, and alias validation."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.url_gym.replay_archive import (
    MAX_REPLAY_ALIASES,
    REPLAY_ARCHIVE_SCHEMA,
    ArchiveWriter,
    ReplayArchive,
    ReplayIntegrityError,
    extract_inline_csp_hashes,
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


def test_corrupted_blobs_pack_fails_sha256_verification_on_open_and_read(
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

    # Flip one byte inside blobs.pack -> ReplayArchive.open() must reject pack_sha256 mismatch immediately.
    pack_path = replay_dir / "blobs.pack"
    raw = bytearray(pack_path.read_bytes())
    raw[0] ^= 0xFF
    pack_path.write_bytes(bytes(raw))

    with pytest.raises(ReplayIntegrityError, match="blobs.pack sha256 mismatch"):
        ReplayArchive.open(replay_dir)

    # Even if manifest.json's pack_sha256 is forged to match the tampered blobs.pack,
    # per-blob verification in read_blob() must still catch the mismatch.
    manifest_path = replay_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["pack_sha256"] = hashlib.sha256(bytes(raw)).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with ReplayArchive.open(replay_dir) as archive:
        hit = resolve(
            archive,
            ReplayRequest(method="GET", origin="docs.acme.com", path="/hello.txt"),
        )
        assert isinstance(hit, ReplayHit)
        with pytest.raises(ReplayIntegrityError, match="blob digest mismatch"):
            archive.read_blob(hit.exchange)


def test_tampered_index_sqlite_or_missing_manifest_digests_rejected_on_open(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "tampered_index"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/a",
            status=200,
            resp_body=b"payload-a",
        )
        writer.finalize(canonical_host="acme-docs.test")

    # Tamper index.sqlite bytes without updating manifest.json
    index_path = replay_dir / "index.sqlite"
    orig_index = index_path.read_bytes()
    tampered_index = bytearray(orig_index)
    tampered_index[-1] ^= 0x01
    index_path.write_bytes(bytes(tampered_index))

    with pytest.raises(ReplayIntegrityError, match="index.sqlite sha256 mismatch"):
        ReplayArchive.open(replay_dir)

    # Restore index.sqlite and remove pack_sha256 from manifest.json
    index_path.write_bytes(orig_index)
    manifest_path = replay_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("pack_sha256", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ReplayIntegrityError, match="pack_sha256"):
        ReplayArchive.open(replay_dir)


def test_verified_cache_keyed_by_offset_len_and_sha_blocks_slice_aliasing_exploit(
    tmp_path: Path,
) -> None:
    """Two rows sharing blob_sha256 at different (blob_off, blob_len) slices must verify each slice."""
    replay_dir = tmp_path / "alias_exploit"
    legit = b"legit-payload-111"
    evil = b"evil-payload-2222"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/legit",
            status=200,
            resp_headers={"Content-Type": "text/plain"},
            resp_body=legit,
        )
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/evil",
            status=200,
            resp_headers={"Content-Type": "text/plain"},
            resp_body=evil,
        )
        writer.finalize(canonical_host="acme-docs.test")

    # Forge index.sqlite so /evil claims the same blob_sha256 as /legit while still pointing
    # at evil's (blob_off, blob_len) slice in blobs.pack, and re-sign index_sha256.
    legit_sha = hashlib.sha256(legit).hexdigest()
    index_path = replay_dir / "index.sqlite"
    conn = sqlite3.connect(str(index_path))
    try:
        conn.execute(
            "UPDATE exchanges SET blob_sha256 = ? WHERE path = '/evil'",
            (legit_sha,),
        )
        conn.commit()
    finally:
        conn.close()

    manifest_path = replay_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["index_sha256"] = hashlib.sha256(index_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with ReplayArchive.open(replay_dir) as archive:
        hit_legit = resolve(
            archive, ReplayRequest(method="GET", origin="docs.acme.com", path="/legit")
        )
        hit_evil = resolve(
            archive, ReplayRequest(method="GET", origin="docs.acme.com", path="/evil")
        )
        assert isinstance(hit_legit, ReplayHit)
        assert isinstance(hit_evil, ReplayHit)
        # First read caches (off_legit, len_legit, legit_sha).
        assert archive.read_blob(hit_legit.exchange) == legit
        # Second read has the SAME blob_sha256 but different (blob_off, blob_len) -> MUST NOT hit cache!
        with pytest.raises(ReplayIntegrityError, match="blob digest mismatch"):
            archive.read_blob(hit_evil.exchange)


def test_replay_archive_open_rejects_symlinks_and_oversized_archives(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "symlink_test"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/",
            status=200,
            resp_body=b"x" * 64,
        )
        writer.finalize(canonical_host="acme-docs.test")

    # Size ceiling enforcement
    with pytest.raises(ReplayIntegrityError, match="exceeds limit"):
        ReplayArchive.open(replay_dir, max_bytes=32)

    # Symlinked archive root
    root_link = tmp_path / "replay_link"
    root_link.symlink_to(replay_dir)
    with pytest.raises(ReplayIntegrityError, match="symlink"):
        ReplayArchive.open(root_link)

    # Planted symlink blobs.pack -> /etc/hosts (or target file)
    target_file = Path("/etc/hosts") if Path("/etc/hosts").exists() else tmp_path / "secret.txt"
    if not target_file.exists():
        target_file.write_text("secret", encoding="utf-8")
    pack_path = replay_dir / "blobs.pack"
    pack_path.unlink()
    pack_path.symlink_to(target_file)

    with pytest.raises(ReplayIntegrityError, match="symlink"):
        ReplayArchive.open(replay_dir)


def test_inline_csp_hash_extractor_normalizes_crlf_and_cr_to_lf() -> None:
    lf_html = b"<html><head><style>body {\n  color: red;\n}</style><script>const a = 1;\nconst b = 2;</script></head></html>"
    crlf_html = b"<html><head><style>body {\r\n  color: red;\r\n}</style><script>const a = 1;\r\nconst b = 2;</script></head></html>"
    cr_html = b"<html><head><style>body {\r  color: red;\r}</style><script>const a = 1;\rconst b = 2;</script></head></html>"

    lf_hashes = extract_inline_csp_hashes(lf_html)
    assert extract_inline_csp_hashes(crlf_html) == lf_hashes
    assert extract_inline_csp_hashes(cr_html) == lf_hashes


def _csp_sha256(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def test_inline_csp_hash_extractor_whatwg_charset_bom_and_windows_1252() -> None:
    """NEW-2 / P1-16: HTML decoding for CSP hashes matches WHATWG Encoding + Chromium byte-for-byte."""
    # 1. ISO-8859-1 maps to WHATWG windows-1252 (0x93 -> U+201C, 0x80 -> U+20AC, NOT Python latin-1).
    iso_html = b'<html><head><script>var s = "\x93\x80";</script></head></html>'
    iso_scripts, _ = extract_inline_csp_hashes(
        iso_html, content_type="text/html; charset=ISO-8859-1"
    )
    assert iso_scripts == [_csp_sha256('var s = "\u201c\u20ac";')]
    assert iso_scripts != [_csp_sha256('var s = "\x93\x80";')]

    # 2. windows-1252 undefined bytes (0x81, 0x8D, 0x8F, 0x90, 0x9D) decode as U+0081..U+009D without error.
    undef_html = b'<html><head><script>var u = "\x81\x8d\x8f\x90\x9d";</script></head></html>'
    undef_scripts, _ = extract_inline_csp_hashes(
        undef_html, content_type="text/html; charset=windows-1252"
    )
    assert undef_scripts == [_csp_sha256('var u = "\u0081\u008d\u008f\u0090\u009d";')]

    # 3. BOM sniffing takes precedence over HTTP Content-Type charset (UTF-8 BOM beats windows-1252).
    bom_utf8_html = (
        b'\xef\xbb\xbf<html><head><script>var cur = "\xe2\x82\xac";</script></head></html>'
    )
    bom_scripts, _ = extract_inline_csp_hashes(
        bom_utf8_html, content_type="text/html; charset=windows-1252"
    )
    assert bom_scripts == [_csp_sha256('var cur = "\u20ac";')]

    # UTF-16LE BOM beats Content-Type: text/html; charset=utf-8.
    bom_utf16le_html = b"\xff\xfe" + '<html><head><script>var p = "€";</script></head></html>'.encode(
        "utf-16-le"
    )
    bom16_scripts, _ = extract_inline_csp_hashes(
        bom_utf16le_html, content_type="text/html; charset=utf-8"
    )
    assert bom16_scripts == [_csp_sha256('var p = "€";')]

    # 4. <meta charset="utf-16"> on UTF-8 bytes without BOM or HTTP charset -> decoded as UTF-8 per WHATWG HTML.
    meta_utf16_html = (
        '<html><head><meta charset="utf-16"><script>var m = "€";</script></head></html>'.encode(
            "utf-8"
        )
    )
    meta16_scripts, _ = extract_inline_csp_hashes(meta_utf16_html)
    assert meta16_scripts == [_csp_sha256('var m = "€";')]

    # 5. UTF-8 page (default OR declared charset=utf-8) with invalid UTF-8 byte 0xff -> U+FFFD (NOT cp1252 ÿ).
    bad_utf8_html = b'<html><head><script>var x = "\xff";</script></head></html>'
    expected_fffd = [_csp_sha256('var x = "\ufffd";')]
    wrong_cp1252 = [_csp_sha256('var x = "\u00ff";')]
    default_scripts, _ = extract_inline_csp_hashes(bad_utf8_html)
    declared_scripts, _ = extract_inline_csp_hashes(
        bad_utf8_html, content_type="text/html; charset=utf-8"
    )
    assert default_scripts == expected_fffd
    assert declared_scripts == expected_fffd
    assert default_scripts != wrong_cp1252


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
