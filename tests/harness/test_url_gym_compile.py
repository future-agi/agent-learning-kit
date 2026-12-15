"""End-to-end tests for URL-to-Gym replay compilation and contract synthesis."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract, validate_contract
from fi.alk.harness.releases import (
    REPLAY,
    SITE,
    SITE_MANIFEST,
    ReleaseError,
    _check_replay,
    load_site_manifest,
)
from fi.alk.harness.replay_server import build_csp
from fi.alk.harness.url_gym.blueprint import (
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_SCHEMA_VERSION,
    Exchange,
    InteractionFlow,
    MutationProbe,
    Origin,
    SiteBlueprint,
    StateCapture,
    UrlGymTrack,
    VolatileRules,
)
from fi.alk.harness.url_gym.classify import classify_track
from fi.alk.harness.url_gym.compile_replay import compile_replay_world, hoist_inline_styles
from fi.alk.harness.url_gym.contract import synthesize_contract
from fi.alk.harness.url_gym.replay_archive import ReplayArchive
from fi.alk.harness.url_gym.replay_matcher import ReplayHit, ReplayRequest, resolve


def _store_body(blueprint_root: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    body_path = blueprint_root / "bodies" / digest[:2] / digest
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_bytes(payload)
    return digest


def _multi_origin_blueprint(blueprint_root: Path) -> SiteBlueprint:
    index_html = (
        b"<!doctype html>\n"
        b"<html lang=\"en\">\n"
        b"<head>\n"
        b"  <meta charset=\"utf-8\">\n"
        b"  <title>Acme Docs</title>\n"
        b"  <script>const snippet = '<div style=\"color:blue\">untouched</div>';</script>\n"
        b"</head>\n"
        b"<body>\n"
        b"  <!-- <span style=\"color:green\">comment stays untouched</span> -->\n"
        b"  <h1 class=\"hero\" style=\"color: red; font-weight: 700\">Acme Docs</h1>\n"
        b"  <p style=\"color: red; font-weight: 700\">Same style reuses class</p>\n"
        b"  <div style=\"font-family: &quot;Inter&quot;, sans-serif\" data-info=\"a&amp;b\">Body</div>\n"
        b"  <img src=\"https://cdn.acme.com/logo.png\" style=\"width: 24px\" />\n"
        b"</body>\n"
        b"</html>\n"
    )
    logo_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
    api_json = b'{"docs":[{"id":"intro","title":"Introduction"}]}'

    html_ref = _store_body(blueprint_root, index_html)
    logo_ref = _store_body(blueprint_root, logo_bytes)
    api_ref = _store_body(blueprint_root, api_json)

    ref_dir = blueprint_root / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    (ref_dir / "state_0.png").write_bytes(b"\x89PNG\r\n\x1a\nreference-shot")

    return SiteBlueprint(
        target_url="https://docs.acme.com/",
        canonical_slug="acme-docs",
        capture_epoch_ms=1_765_238_400_000,
        prng_seed=4242,
        origins=(
            Origin(host="docs.acme.com", scheme="https", port=443),
            Origin(host="cdn.acme.com", scheme="https", port=443),
            Origin(host="api.acme.com", scheme="https", port=443),
        ),
        states=(
            StateCapture(
                id=0,
                url="https://docs.acme.com/",
                path_template="/",
                title="Acme Docs",
                screenshot_ref="reference/state_0.png",
            ),
            StateCapture(
                id=1,
                url="https://docs.acme.com/guides/start",
                path_template="/guides/start",
                title="Getting Started",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://docs.acme.com/",
                origin="https://docs.acme.com",
                path="/",
                status=200,
                resp_headers={
                    "content-type": "text/html; charset=utf-8",
                    "set-cookie": "session=alk_sim_session_1; Path=/; HttpOnly; Secure",
                },
                resp_body_ref=html_ref,
                mime="text/html",
            ),
            Exchange(
                id=1,
                method="GET",
                url="https://cdn.acme.com/logo.png",
                origin="https://cdn.acme.com",
                path="/logo.png",
                status=200,
                resp_headers={"content-type": "image/png"},
                resp_body_ref=logo_ref,
                mime="image/png",
            ),
            Exchange(
                id=2,
                method="GET",
                url="https://api.acme.com/v1/docs",
                origin="https://api.acme.com",
                path="/v1/docs",
                status=200,
                resp_headers={"content-type": "application/json"},
                resp_body_ref=api_ref,
                mime="application/json",
            ),
        ),
        flows=(
            InteractionFlow(
                id="flow-1",
                seed="Browse the Getting Started guide",
                url_before="https://docs.acme.com/",
                url_after="https://docs.acme.com/guides/start",
                exchanges=(0, 2),
            ),
        ),
        volatile_params=VolatileRules(
            volatile_params=("trace_id",),
            token_sort_params=("q",),
        ),
        spa_fallback_prefixes=("/guides",),
    )


def test_hoist_inline_styles_is_idempotent_and_preserves_scripts_and_comments() -> None:
    raw = (
        b"<html><head><script>const x = '<div style=\"color:blue\">';</script></head>"
        b"<body><!-- <b style=\"color:green\">c</b> -->"
        b"<p class=\"lead\" style=\"color:red\">Hi &amp; bye</p>"
        b"<span style=\"color:red !important\">Dup</span>"
        b"<img style=\"width:10px\" />"
        b"</body></html>"
    )
    once = hoist_inline_styles(raw)
    twice = hoist_inline_styles(once)
    assert once == twice

    text = once.decode("utf-8")
    assert '<script>const x = \'<div style="color:blue">\';</script>' in text
    assert '<!-- <b style="color:green">c</b> -->' in text
    assert '<p class="lead" data-alk-s="0">' in text
    assert '<span data-alk-s="0">' in text
    assert '<img data-alk-s="1" />' in text
    assert '[data-alk-s="0"] { color: red !important }' in text
    assert '[data-alk-s="1"] { width: 10px !important }' in text
    assert "!important !important" not in text
    assert "Hi &amp; bye" in text
    assert '<style data-alk-hoisted="1">' in text


def test_hoist_inline_styles_blocks_css_breakout_and_comment_attacks() -> None:
    raw = (
        b"<html><head></head><body>"
        b'<div style="color:red}body{display:none">Brace</div>'
        b'<div style="color:blue /*">Comment</div>'
        b'<div style="background:green">AfterComment</div>'
        b'<div style="color:purple</style><script>alert(1)</script>">CloseStyle</div>'
        b'<div style="color:orange&lt;/style&gt;&lt;script&gt;alert(2)&lt;/script&gt;">EntityClose</div>'
        b'<div style="width:expression(alert(3)); @import url(evil.css); padding:4px">ImportExpr</div>'
        b"</body></html>"
    )
    hoisted = hoist_inline_styles(raw)
    assert hoisted == hoist_inline_styles(hoisted)

    text = hoisted.decode("utf-8")
    style_start = text.index('<style data-alk-hoisted="1">')
    style_end = text.index("</style>", style_start)
    style_content = text[style_start:style_end]

    assert "display:none" not in style_content
    assert "body{" not in style_content
    assert "/*" not in style_content
    assert "*/" not in style_content
    assert "<script>" not in style_content
    assert "@import" not in style_content.lower()
    assert "expression(" not in style_content.lower()

    assert '[data-alk-s="0"] { color: red !important }' in style_content
    assert '[data-alk-s="1"] { color: blue !important }' in style_content
    assert '[data-alk-s="2"] { background: green !important }' in style_content
    assert '[data-alk-s="3"] { color: purple !important }' in style_content
    assert '[data-alk-s="4"] { color: orange !important }' in style_content
    assert '[data-alk-s="5"] { padding: 4px !important }' in style_content


def test_hoist_inline_styles_preserves_windows_1252_encoding(tmp_path: Path) -> None:
    raw_cp1252 = (
        '<html><head><meta charset="windows-1252"></head>'
        '<body><p style="color:red">café</p></body></html>'
    ).encode("windows-1252")
    assert b"caf\xe9" in raw_cp1252

    hoisted = hoist_inline_styles(
        raw_cp1252, content_type="text/html; charset=windows-1252"
    )
    assert b"\xef\xbf\xbd" not in hoisted
    assert b"caf\xe9" in hoisted
    assert hoisted == hoist_inline_styles(
        hoisted, content_type="text/html; charset=windows-1252"
    )

    decoded = hoisted.decode("windows-1252")
    assert "café" in decoded
    assert '<p data-alk-s="0">café</p>' in decoded
    assert '[data-alk-s="0"] { color: red !important }' in decoded

    # Also verify end-to-end compilation preserves windows-1252 bytes without U+FFFD.
    bp_root = tmp_path / "bp-cp1252"
    out_root = tmp_path / "world-cp1252"
    html_ref = _store_body(bp_root, raw_cp1252)
    bp = SiteBlueprint(
        target_url="https://cafe.acme.com/",
        canonical_slug="acme-cafe",
        capture_epoch_ms=1_765_238_400_000,
        prng_seed=77,
        origins=(Origin(host="cafe.acme.com", scheme="https", port=443),),
        states=(
            StateCapture(
                id=0,
                url="https://cafe.acme.com/",
                path_template="/",
                title="Cafe",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://cafe.acme.com/",
                origin="https://cafe.acme.com",
                path="/",
                status=200,
                resp_headers={"content-type": "text/html; charset=windows-1252"},
                resp_body_ref=html_ref,
                mime="text/html",
            ),
        ),
    )
    compile_replay_world(bp, bp_root, out_root)
    with ReplayArchive.open(out_root / REPLAY) as archive:
        hit = resolve(
            archive,
            ReplayRequest(method="GET", origin="https://cafe.acme.com", path="/"),
            cursors={},
        )
        assert isinstance(hit, ReplayHit)
        served_bytes = archive.read_blob(hit.exchange)
        assert b"\xef\xbf\xbd" not in served_bytes
        assert "café" in served_bytes.decode("windows-1252")


def test_compile_replay_world_windows_1252_inline_style_csp_hash(
    tmp_path: Path,
) -> None:
    """P1-16: Non-UTF-8 inline <style> CSP hashes MUST decode via charset before UTF-8 hashing."""
    style_text = "body::after{content:'café'}"
    raw_cp1252 = (
        '<html><head><meta charset="windows-1252">'
        f"<style>{style_text}</style></head>"
        "<body><p>café</p></body></html>"
    ).encode("windows-1252")
    assert b"caf\xe9" in raw_cp1252

    bp_root = tmp_path / "bp-cp1252-csp"
    out_root = tmp_path / "world-cp1252-csp"
    html_ref = _store_body(bp_root, raw_cp1252)
    bp = SiteBlueprint(
        target_url="https://cafe.acme.com/",
        canonical_slug="acme-cafe",
        capture_epoch_ms=1_765_238_400_000,
        prng_seed=77,
        origins=(Origin(host="cafe.acme.com", scheme="https", port=443),),
        states=(
            StateCapture(
                id=0,
                url="https://cafe.acme.com/",
                path_template="/",
                title="Cafe",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://cafe.acme.com/",
                origin="https://cafe.acme.com",
                path="/",
                status=200,
                resp_headers={"content-type": "text/html; charset=windows-1252"},
                resp_body_ref=html_ref,
                mime="text/html",
            ),
        ),
    )

    result = compile_replay_world(bp, bp_root, out_root)
    style_hashes = result["manifest"]["csp"]["style_hashes"]

    expected_digest = hashlib.sha256(style_text.encode("utf-8")).digest()
    expected_token = f"'sha256-{base64.b64encode(expected_digest).decode('ascii')}'"
    corrupted_digest = hashlib.sha256(
        style_text.replace("é", "\ufffd").encode("utf-8")
    ).digest()
    corrupted_token = f"'sha256-{base64.b64encode(corrupted_digest).decode('ascii')}'"

    assert expected_token in style_hashes
    assert corrupted_token not in style_hashes


def test_compile_replay_world_does_not_leave_provenance_on_secret_leak(
    tmp_path: Path,
) -> None:
    bp_root = tmp_path / "bp-leak"
    out_root = tmp_path / "world-leak"
    out_root.mkdir(parents=True, exist_ok=True)
    stale_prov = out_root / URL_GYM_PROVENANCE_FILENAME
    stale_prov.write_text('{"stale": true}\n', encoding="utf-8")

    leaked_secret = "Hunter2TopSecretValue"
    html_ref = _store_body(
        bp_root,
        f"<html><body><p>Welcome {leaked_secret}</p></body></html>".encode("utf-8"),
    )
    bp = SiteBlueprint(
        target_url="https://secret.acme.com/",
        canonical_slug="acme-secret",
        capture_epoch_ms=1_765_238_400_000,
        prng_seed=99,
        origins=(Origin(host="secret.acme.com", scheme="https", port=443),),
        states=(
            StateCapture(
                id=0,
                url="https://secret.acme.com/",
                path_template="/",
                title="Secret",
            ),
        ),
        exchanges=(
            Exchange(
                id=0,
                method="GET",
                url="https://secret.acme.com/",
                origin="https://secret.acme.com",
                path="/",
                status=200,
                resp_headers={"content-type": "text/html; charset=utf-8"},
                resp_body_ref=html_ref,
                mime="text/html",
            ),
        ),
    )

    with pytest.raises(ReleaseError, match="url_gym_secret_leak"):
        compile_replay_world(bp, bp_root, out_root, secret_values=(leaked_secret,))

    assert not stale_prov.exists()


def test_compile_replay_world_end_to_end(tmp_path: Path) -> None:
    blueprint_root = tmp_path / "blueprint"
    output_root = tmp_path / "world"
    bp = _multi_origin_blueprint(blueprint_root)

    result = compile_replay_world(bp, blueprint_root, output_root)

    assert result["canonical_host"] == "acme-docs.test"
    assert result["site_host_aliases"] == {
        "api.acme.com": "acme-docs.test",
        "cdn.acme.com": "acme-docs.test",
        "docs.acme.com": "acme-docs.test",
    }
    assert result["browser_determinism"] == {
        "capture_epoch_ms": 1_765_238_400_000,
        "seed": 4242,
        "timezone": "UTC",
        "locale": "en-US",
    }

    # site.json and site/index.html satisfy SiteManifest and Replay conventions.
    site_manifest = load_site_manifest(output_root)
    assert site_manifest is not None
    assert site_manifest.kind == "Replay"
    assert site_manifest.host == "acme-docs.test"
    assert (output_root / SITE / "index.html").is_file()
    raw_site_json = json.loads((output_root / SITE_MANIFEST).read_text(encoding="utf-8"))
    assert raw_site_json["kind"] == "Replay"

    # Reference screenshots, blueprint.json, and ax_trees copied for downstream clone_integrity checks.
    assert (output_root / "blueprint" / "reference" / "state_0.png").is_file()
    assert (output_root / "blueprint" / "blueprint.json").is_file()
    bp_doc = json.loads((output_root / "blueprint" / "blueprint.json").read_text(encoding="utf-8"))
    assert bp_doc["canonical_slug"] == "acme-docs"
    assert len(bp_doc["states"]) == 2

    # Provenance written and returned.
    provenance_path = output_root / URL_GYM_PROVENANCE_FILENAME
    assert provenance_path.is_file()
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    assert provenance["schema_version"] == URL_GYM_PROVENANCE_SCHEMA_VERSION
    assert provenance["track"] == "replay"
    assert provenance["canonical_host"] == "acme-docs.test"
    assert provenance["archive_digest"].startswith("sha256:")
    assert provenance["structural_scores"] == {}
    assert isinstance(provenance["structural_scores"], dict)
    assert result["url_gym"] == provenance

    # CSP built from manifest includes both inline script and hoisted style SHA-256 hashes,
    # with zero unsafe-inline / unsafe-hashes.
    manifest = result["manifest"]
    assert len(manifest["csp"]["script_hashes"]) == 1
    assert len(manifest["csp"]["style_hashes"]) == 1
    assert manifest["cookies_seed"] == [
        {
            "domain": "docs.acme.com",
            "httpOnly": True,
            "name": "session",
            "path": "/",
            "secure": True,
            "value": "alk_sim_session_1",
        }
    ]
    csp_header = build_csp(manifest)
    assert "'unsafe-inline'" not in csp_header
    assert "'unsafe-hashes'" not in csp_header
    assert manifest["csp"]["script_hashes"][0] in csp_header
    assert manifest["csp"]["style_hashes"][0] in csp_header

    # _check_replay validates the compiled directory cleanly.
    checked = _check_replay(output_root)
    assert checked is not None
    assert checked["canonical_host"] == "acme-docs.test"

    # ReplayArchive.open serves the compiled HTML cleanly with hoisted styles.
    with ReplayArchive.open(output_root / REPLAY) as archive:
        hit = resolve(
            archive,
            ReplayRequest(method="GET", origin="https://docs.acme.com", path="/"),
            cursors={},
        )
        assert isinstance(hit, ReplayHit)
        served_html = archive.read_blob(hit.exchange).decode("utf-8")
        assert '<h1 class="hero" data-alk-s="0">' in served_html
        assert '<p data-alk-s="0">' in served_html
        assert '<img src="https://cdn.acme.com/logo.png" data-alk-s="2" />' in served_html
        assert '<style data-alk-hoisted="1">' in served_html
        assert '[data-alk-s="0"] { color: red !important; font-weight: 700 !important }' in served_html
        assert '<script>const snippet = \'<div style="color:blue">untouched</div>\';</script>' in served_html
        assert '<!-- <span style="color:green">comment stays untouched</span> -->' in served_html

        # SPA fallback prefix /guides resolves to the captured HTML shell.
        spa_hit = resolve(
            archive,
            ReplayRequest(
                method="GET",
                origin="https://docs.acme.com",
                path="/guides/start",
                headers={"accept": "text/html"},
            ),
            cursors={},
        )
        assert isinstance(spa_hit, ReplayHit)
        assert spa_hit.tier == 3


def test_synthesize_contract_produces_valid_agent_contract(tmp_path: Path) -> None:
    bp = _multi_origin_blueprint(tmp_path / "bp").model_copy(
        update={
            "mutations": (
                MutationProbe(
                    method="POST",
                    url="https://api.acme.com/v1/docs/feedback",
                    origin="https://api.acme.com",
                    path="/v1/docs/feedback",
                ),
            )
        }
    )
    decision = classify_track(bp)
    assert decision.track is UrlGymTrack.HYBRID

    contract = synthesize_contract(bp, decision)
    assert isinstance(contract, AgentContract)
    assert validate_contract(contract) == []
    assert contract.modality == "chat"
    assert contract.environment_needs == ["browser"]
    assert not contract.implementation
    assert contract.surface is not None
    assert len(contract.surface.sites) == 1
    assert contract.surface.sites[0].host == "acme-docs.test"
    assert contract.surface.sites[0].mode == "simulated"

    url_gym_meta = contract.base_environment["url_gym"]
    assert url_gym_meta["track"] == "hybrid"
    assert url_gym_meta["target_url"] == "https://docs.acme.com/"
    assert url_gym_meta["canonical_slug"] == "acme-docs"
    assert url_gym_meta["capture_epoch_ms"] == 1_765_238_400_000
    assert "/" in url_gym_meta["routes"]
    assert "/guides/start" in url_gym_meta["routes"]
    assert "POST /v1/docs/feedback" in url_gym_meta["mutation_endpoints"]
    assert "POST /v1/docs/feedback" in contract.data_schema["mutation_endpoints"]
