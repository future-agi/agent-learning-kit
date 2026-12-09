"""Unit tests for URL-to-Gym deterministic scrubbing and sealed-artifact byte scanning."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.url_gym.scrub import (
    ScrubContext,
    assert_sealed_artifact_clean,
    scrub_body_bytes,
    scrub_exchange_headers,
    scrub_url,
    synthesize_cookies_seed,
)

SAMPLE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiJ1c2VyXzQ2IiwiZW1haWwiOiJhbGljZUBhY21lLmNvbSJ9"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


def test_deterministic_email_phone_card_jwt_scrubbing() -> None:
    ctx = ScrubContext(secret_values=("VaultPass!2026",))

    # Emails: deterministic per-capture mapping and case-insensitive consistency.
    first_email = ctx.scrub_text("Contact alice@acme.com or bob@acme.com")
    assert first_email == "Contact user1@example.test or user2@example.test"
    repeat_email = ctx.scrub_text("Reply to ALICE@ACME.COM")
    assert repeat_email == "Reply to user1@example.test"
    # Idempotent when scrubbed twice.
    assert ctx.scrub_text(first_email) == first_email

    # Phone numbers: deterministic, preserves dates and semver strings.
    phone_text = ctx.scrub_text(
        "Call (415) 555-2671 or +1-212-555-0199 on 2026-12-09 v1.2.3"
    )
    assert "+1-555-0100" in phone_text
    assert "+1-555-0101" in phone_text
    assert "415" not in phone_text
    assert "212" not in phone_text
    assert "2026-12-09" in phone_text
    assert "v1.2.3" in phone_text
    assert ctx.scrub_text("Same number: 415-555-2671") == "Same number: +1-555-0100"
    assert ctx.scrub_text(phone_text) == phone_text

    # Luhn card numbers: valid Luhn masked deterministically; non-Luhn preserved.
    card_text = ctx.scrub_text(
        "Card 4111-1111-1111-1111 repeat 4111111111111111 nonluhn 4111-1111-1111-1112"
    )
    assert "4111-1111-1111-1111" not in card_text
    assert "4111111111111111" not in card_text
    assert card_text.count("XXXX-XXXX-XXXX-0001") == 2
    assert "4111-1111-1111-1112" in card_text

    # JWTs: exact same length, opaque, deterministic, and idempotent.
    jwt_out = ctx.scrub_text(f"token={SAMPLE_JWT}")
    replaced_jwt = jwt_out.split("token=", 1)[1]
    assert replaced_jwt != SAMPLE_JWT
    assert len(replaced_jwt) == len(SAMPLE_JWT)
    assert replaced_jwt.count(".") == 2
    assert not replaced_jwt.startswith("eyJ")
    assert ctx.scrub_text(f"again={SAMPLE_JWT}") == f"again={replaced_jwt}"
    assert ctx.scrub_text(jwt_out) == jwt_out


def test_header_cookie_rewriting_and_cookies_seed_synthesis() -> None:
    ctx = ScrubContext(secret_values=("MyVaultSecret#99",))

    resp_headers = scrub_exchange_headers(
        {
            "Set-Cookie": (
                "sid=raw_session_token_abc; Path=/; HttpOnly; Secure; SameSite=Lax\n"
                "theme=dark; Path=/"
            ),
            "X-CSRF-Token": "real_csrf_xyz",
            "Content-Type": "text/html; charset=utf-8",
        },
        ctx,
        is_response=True,
    )
    assert "raw_session_token_abc" not in resp_headers["Set-Cookie"]
    assert "sid=alk_sim_session_1" in resp_headers["Set-Cookie"]
    assert "theme=alk_sim_session_2" in resp_headers["Set-Cookie"]
    assert resp_headers["X-CSRF-Token"] == "alk_sim_csrf_1"

    # Cross-reference consistency: same raw session/CSRF values in request map identically.
    req_headers = scrub_exchange_headers(
        {
            "Authorization": "Bearer raw_session_token_abc",
            "Cookie": "sid=raw_session_token_abc; extra=other_val",
            "X-XSRF-Token": "real_csrf_xyz",
            "Referer": "https://user:pw@app.example.com/login?token=raw_session_token_abc&next=%2Fhome#frag",
        },
        ctx,
        is_response=False,
    )
    assert req_headers["Authorization"] == "Bearer alk_sim_session_1"
    assert "sid=alk_sim_session_1" in req_headers["Cookie"]
    assert "extra=alk_sim_session_3" in req_headers["Cookie"]
    assert req_headers["X-XSRF-Token"] == "alk_sim_csrf_1"
    assert "pw@" not in req_headers["Referer"]
    assert "raw_session_token_abc" not in req_headers["Referer"]
    assert "#frag" not in req_headers["Referer"]

    # Synthesize cookies_seed[] from rewritten Set-Cookie headers.
    seeds = synthesize_cookies_seed(
        [resp_headers["Set-Cookie"]], "https://app.example.com"
    )
    assert len(seeds) == 2
    by_name = {c["name"]: c for c in seeds}
    assert by_name["sid"] == {
        "name": "sid",
        "value": "alk_sim_session_1",
        "domain": "app.example.com",
        "path": "/",
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    assert by_name["theme"]["value"] == "alk_sim_session_2"
    assert by_name["theme"]["domain"] == "app.example.com"


def test_body_scrubbing_json_html_form_and_vault_encodings() -> None:
    secret = "S3cr3t/Vault+Pass=2026"
    ctx = ScrubContext(secret_values=(secret,))

    # JSON body: vault secret, email, JWT, named_secret key, and benign URL preserved.
    raw_json = json.dumps(
        {
            "email": "ops@company.org",
            "jwt": SAMPLE_JWT,
            "api_key": "live_key_abcdef123456",
            "note": f"plain={secret} url={quote(secret, safe='')} b64={base64.b64encode(secret.encode()).decode()}",
            "docs_url": "https://docs.example.com/guide?page=2&sort=asc",
        }
    ).encode("utf-8")
    scrubbed_json_bytes = scrub_body_bytes(raw_json, "application/json", ctx)
    parsed = json.loads(scrubbed_json_bytes.decode("utf-8"))
    assert parsed["email"] == "user1@example.test"
    assert parsed["jwt"] != SAMPLE_JWT
    assert len(parsed["jwt"]) == len(SAMPLE_JWT)
    assert "live_key_abcdef123456" not in parsed["api_key"]
    assert secret not in parsed["note"]
    assert quote(secret, safe="") not in parsed["note"]
    assert base64.b64encode(secret.encode()).decode() not in parsed["note"]
    assert parsed["docs_url"] == "https://docs.example.com/guide?page=2&sort=asc"

    # Form-urlencoded body: CSRF + password + email scrubbed.
    form_raw = (
        f"_csrf=csrf_raw_99&password={quote_plus(secret)}&email=ops%40company.org&q=widgets"
    ).encode("utf-8")
    form_out = scrub_body_bytes(
        form_raw, "application/x-www-form-urlencoded", ctx
    ).decode("utf-8")
    assert "csrf_raw_99" not in form_out
    assert "alk_sim_csrf_1" in form_out
    assert secret not in form_out
    assert quote_plus(secret) not in form_out
    assert "ops%40company.org" not in form_out
    assert "user1%40example.test" in form_out
    assert "q=widgets" in form_out

    # HTML body: keeps markup and benign links while scrubbing secrets/PII.
    html_raw = (
        f'<html><body><a href="https://docs.example.com/p?tab=1">Docs</a>'
        f"<p>Email: ops@company.org Secret: {secret}</p></body></html>"
    ).encode("utf-8")
    html_out = scrub_body_bytes(html_raw, "text/html", ctx).decode("utf-8")
    assert 'href="https://docs.example.com/p?tab=1"' in html_out
    assert "user1@example.test" in html_out
    assert secret not in html_out

    # URL scrubbing: preserves benign query, strips userinfo/fragment, masks token param.
    cleaned_url = scrub_url(
        "https://alice:hunter2@app.example.com/search?q=shoes&access_token=tok_secret_1#top",
        ctx,
    )
    assert "alice" not in cleaned_url
    assert "hunter2" not in cleaned_url
    assert "tok_secret_1" not in cleaned_url
    assert "#top" not in cleaned_url
    assert "q=shoes" in cleaned_url
    assert scrub_url("https://a:b@app.example.com/x?q=1#h", ctx, strip_query=True) == (
        "https://app.example.com/x"
    )


def test_assert_sealed_artifact_clean_catches_all_encodings_and_chunk_boundaries(
    tmp_path: Path,
) -> None:
    secret = "UltraSecret/Token+98765!"
    clean_root = tmp_path / "clean"
    (clean_root / "blueprint").mkdir(parents=True)
    (clean_root / "replay").mkdir(parents=True)
    (clean_root / "site").mkdir(parents=True)
    (clean_root / "scenarios").mkdir(parents=True)
    (clean_root / "blueprint" / "blueprint.json").write_text(
        '{"status": "ok", "user": "user1@example.test"}\n', encoding="utf-8"
    )
    (clean_root / "replay" / "blobs.pack").write_bytes(b"clean binary blob content")
    # Short secrets (<4 chars) are ignored cleanly.
    assert_sealed_artifact_clean(clean_root, (secret, "ab", ""))

    # Symlinks inside root are skipped cleanly (followlinks=False).
    outside = tmp_path / "outside_secret.txt"
    outside.write_text(secret, encoding="utf-8")
    (clean_root / "site" / "escape_link").symlink_to(outside)
    assert_sealed_artifact_clean(clean_root, (secret,))

    # Plain, URL-encoded (strict + plus), base64, urlsafe base64, and unpadded b64 leaks.
    b64_std = base64.b64encode(secret.encode("utf-8")).decode("ascii")
    b64_url = base64.urlsafe_b64encode(secret.encode("utf-8")).decode("ascii")
    variants = [
        ("plain", "blueprint/leak.json", secret.encode("utf-8")),
        ("quote", "replay/blobs.pack", quote(secret, safe="").encode("utf-8")),
        ("quote_plus", "site/index.html", quote_plus(secret).encode("utf-8")),
        ("b64", "scenarios/s1.json", b64_std.encode("ascii")),
        ("urlsafe_b64", "replay/manifest.json", b64_url.encode("ascii")),
        (
            "unpadded_b64",
            "blueprint/unpadded.txt",
            b64_std.rstrip("=").encode("ascii"),
        ),
    ]
    for label, rel, payload in variants:
        case_dir = tmp_path / f"case_{label}"
        target = case_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"prefix-" + payload + b"-suffix")
        with pytest.raises(ReleaseError) as exc_info:
            assert_sealed_artifact_clean(case_dir, (secret,))
        err = exc_info.value
        assert err.code == "url_gym_secret_leak"
        assert rel in err.detail
        # Must NEVER echo the secret or encoded payload in the error message.
        assert secret not in str(err)
        assert payload.decode("utf-8") not in str(err)

    # Chunk-boundary-spanning leak: secret placed right across the chunk boundary.
    boundary_dir = tmp_path / "case_boundary"
    boundary_file = boundary_dir / "replay" / "blobs.pack"
    boundary_file.parent.mkdir(parents=True, exist_ok=True)
    chunk_size = 128
    # Put first half of secret at end of chunk 0 and second half at start of chunk 1.
    prefix_len = chunk_size - (len(secret) // 2)
    boundary_bytes = (b"A" * prefix_len) + secret.encode("utf-8") + (b"B" * 200)
    boundary_file.write_bytes(boundary_bytes)
    with pytest.raises(ReleaseError) as exc_info:
        assert_sealed_artifact_clean(boundary_dir, (secret,), _chunk_size=chunk_size)
    assert exc_info.value.code == "url_gym_secret_leak"
    assert "replay/blobs.pack" in exc_info.value.detail
    assert secret not in str(exc_info.value)
