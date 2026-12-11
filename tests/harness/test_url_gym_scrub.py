"""Unit tests for URL-to-Gym deterministic scrubbing and sealed-artifact byte scanning."""

from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.url_gym.scrub import (
    ScrubContext,
    assert_sealed_artifact_clean,
    extract_credential_secret_values,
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
    assert "#frag" in req_headers["Referer"]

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

    # URL scrubbing: preserves benign query and fragment, strips userinfo, masks token param.
    cleaned_url = scrub_url(
        "https://alice:hunter2@app.example.com/search?q=shoes&access_token=tok_secret_1#top",
        ctx,
    )
    assert "alice" not in cleaned_url
    assert "hunter2" not in cleaned_url
    assert "tok_secret_1" not in cleaned_url
    assert cleaned_url.endswith("#top")
    assert "q=shoes" in cleaned_url
    assert scrub_url("https://a:b@app.example.com/x?q=1#h", ctx, strip_query=True) == (
        "https://app.example.com/x"
    )


def test_replay_content_preservation_html_amp_fragment_short_secret_json_numbers() -> None:
    # 1. HTML-escaped &amp; and #fragment preserved cleanly without &amp%3B corruption.
    ctx = ScrubContext(secret_values=("admin", "VaultPass!2026"))
    html_link = '<a href="https://docs.example.com/guide?page=2&amp;sort=asc#top">Guide</a>'
    scrubbed_html = scrub_body_bytes(
        html_link.encode("utf-8"), "text/html; charset=utf-8", ctx
    ).decode("utf-8")
    assert scrubbed_html == html_link
    assert "&amp%3B" not in scrubbed_html

    # Direct scrub_url preserves &amp; and #top while still scrubbing secret query/fragment values.
    direct_clean = scrub_url(
        "https://docs.example.com/guide?page=2&amp;sort=asc#top", ctx
    )
    assert direct_clean == "https://docs.example.com/guide?page=2&amp;sort=asc#top"
    direct_with_secret = scrub_url(
        "https://docs.example.com/guide?page=2&amp;token=raw_tok_xyz&amp;sort=asc#access_token=oauth_raw_99",
        ctx,
    )
    assert "raw_tok_xyz" not in direct_with_secret
    assert "oauth_raw_99" not in direct_with_secret
    assert "&amp;sort=asc#" in direct_with_secret
    assert "&amp%3B" not in direct_with_secret

    # 2. Short declared secret (< 8 chars, e.g. username "admin") does NOT rewrite paths or prose,
    #    while >= 8 char secrets are still replaced.
    assert ctx.scrub_text("/admin/panel?section=admin") == "/admin/panel?section=admin"
    assert scrub_url("https://app.example.com/admin/panel", ctx) == (
        "https://app.example.com/admin/panel"
    )
    assert "VaultPass!2026" not in ctx.scrub_text("pw=VaultPass!2026 path=/admin/panel")
    assert "/admin/panel" in ctx.scrub_text("pw=VaultPass!2026 path=/admin/panel")

    # 3. Benign JSON integers/floats stay strictly numeric while numeric PCI/OTP/secret fields are scrubbed.
    json_payload = {
        "id": 1001,
        "count": 5,
        "timestamp": 1700000000,
        "non_luhn_ref": 4111111111111112,
        "price": 19.99,
        "active": True,
        "card_str": "4111-1111-1111-1111",
    }
    scrubbed_json = json.loads(
        scrub_body_bytes(
            json.dumps(json_payload).encode("utf-8"), "application/json", ctx
        ).decode("utf-8")
    )
    assert scrubbed_json["id"] == 1001
    assert isinstance(scrubbed_json["id"], int)
    assert scrubbed_json["count"] == 5
    assert isinstance(scrubbed_json["count"], int)
    assert scrubbed_json["timestamp"] == 1700000000
    assert isinstance(scrubbed_json["timestamp"], int)
    assert scrubbed_json["non_luhn_ref"] == 4111111111111112
    assert isinstance(scrubbed_json["non_luhn_ref"], int)
    assert scrubbed_json["price"] == 19.99
    assert isinstance(scrubbed_json["price"], float)
    assert scrubbed_json["active"] is True
    # String card value IS still scrubbed.
    assert scrubbed_json["card_str"] == "XXXX-XXXX-XXXX-0001"


def test_scrub_json_numeric_pci_and_otp_while_preserving_benign_ints() -> None:
    ctx = ScrubContext()
    payload = {
        "card_number": 4111111111111111,
        "cvv": 123,
        "otp": 987654,
        "pin": 4321,
        "ssn": 123456789,
        "passcode": 555666,
        "security_code": 789,
        "api_key": 1234567890123456,
        "unlabeled_luhn_pan": 4532015112830366,
        "price": 42,
        "count": 5,
        "id": 1001,
        "timestamp": 1700000000,
        "ok": True,
        "flag": False,
        "nextPageToken": "page_cursor_2",
    }
    scrubbed = json.loads(
        scrub_body_bytes(
            json.dumps(payload).encode("utf-8"), "application/json", ctx
        ).decode("utf-8")
    )

    # Luhn card numbers become deterministic card placeholders.
    assert scrubbed["card_number"] == "XXXX-XXXX-XXXX-0001"
    assert scrubbed["unlabeled_luhn_pan"] == "XXXX-XXXX-XXXX-0002"
    # Numeric PCI/OTP/secret fields are redacted to string placeholders.
    for sensitive_key, raw_num in (
        ("cvv", 123),
        ("otp", 987654),
        ("pin", 4321),
        ("ssn", 123456789),
        ("passcode", 555666),
        ("security_code", 789),
        ("api_key", 1234567890123456),
    ):
        assert isinstance(scrubbed[sensitive_key], str), sensitive_key
        assert str(raw_num) not in scrubbed[sensitive_key], sensitive_key
        assert scrubbed[sensitive_key].startswith("alk_sim_secret_"), sensitive_key

    # Benign numbers, booleans, and pagination tokens remain intact.
    assert scrubbed["price"] == 42 and type(scrubbed["price"]) is int
    assert scrubbed["count"] == 5 and type(scrubbed["count"]) is int
    assert scrubbed["id"] == 1001 and type(scrubbed["id"]) is int
    assert scrubbed["timestamp"] == 1700000000 and type(scrubbed["timestamp"]) is int
    assert scrubbed["ok"] is True
    assert scrubbed["flag"] is False
    assert scrubbed["nextPageToken"] == "page_cursor_2"


def test_extract_credential_secret_values_ssot_consistency(tmp_path: Path) -> None:
    # Non-generic short username (< 8 chars, >= 4 chars) like "rhada77" IS included and scrubbed.
    cred_user = {
        "username": "rhada77",
        "password": "pw!9",
        "cookies": [
            {"name": "sid", "value": "sess_tok_abcd"},
            {"name": "short", "value": "xy"},
        ],
        "local_storage": {"auth": "ls_secret_999", "flag": "1"},
    }
    secrets = extract_credential_secret_values(cred_user)
    assert "rhada77" in secrets
    assert "pw!9" in secrets
    assert "sess_tok_abcd" in secrets
    assert "ls_secret_999" in secrets
    assert "xy" not in secrets
    assert "1" not in secrets

    ctx = ScrubContext(secret_values=secrets)
    scrubbed_dom = ctx.scrub_text("Welcome back, rhada77! Visit /admin/panel")
    assert "rhada77" not in scrubbed_dom
    assert "/admin/panel" in scrubbed_dom
    scrubbed_json = ctx.scrub_json_value({"greeting": "Welcome back, rhada77", "path": "/admin/panel"})
    assert "rhada77" not in scrubbed_json["greeting"]
    assert scrubbed_json["path"] == "/admin/panel"

    # Sealed artifact containing scrubbed output passes assert_sealed_artifact_clean with the same SSOT list.
    out_dir = tmp_path / "sealed_rhada"
    out_dir.mkdir()
    (out_dir / "index.html").write_text(scrubbed_dom, encoding="utf-8")
    (out_dir / "data.json").write_text(json.dumps(scrubbed_json), encoding="utf-8")
    assert_sealed_artifact_clean(out_dir, secrets)

    # Generic short route usernames ("admin", "user", "test", "demo", "guest", "root", "staff", "login")
    # are excluded so "/admin/panel" is never corrupted and compile/runtime scan the exact same list.
    for generic in ("admin", "user", "test", "demo", "guest", "root", "staff", "login"):
        cred_generic = {"username": generic, "password": "RealPassword#2026"}
        gen_secrets = extract_credential_secret_values(cred_generic)
        assert generic not in gen_secrets
        assert "RealPassword#2026" in gen_secrets
        gen_ctx = ScrubContext(secret_values=gen_secrets)
        assert gen_ctx.scrub_text(f"/{generic}/panel pw=RealPassword#2026") == (
            f"/{generic}/panel pw=alk_sim_secret_1"
        )
        gen_dir = tmp_path / f"sealed_{generic}"
        gen_dir.mkdir()
        (gen_dir / "route.html").write_text(
            gen_ctx.scrub_text(f'<a href="/{generic}/panel">Panel</a>'),
            encoding="utf-8",
        )
        assert_sealed_artifact_clean(gen_dir, gen_secrets)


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

    # Symlinks inside root MUST fail closed with ReleaseError.
    outside = tmp_path / "outside_secret.txt"
    outside.write_text(secret, encoding="utf-8")
    symlink_root = tmp_path / "with_symlink"
    (symlink_root / "site").mkdir(parents=True)
    (symlink_root / "site" / "escape_link").symlink_to(outside)
    with pytest.raises(ReleaseError) as sym_exc:
        assert_sealed_artifact_clean(symlink_root, (secret,))
    assert sym_exc.value.code == "url_gym_secret_leak"

    # Symlinked subdirectory MUST fail closed too.
    symdir_root = tmp_path / "with_symlink_dir"
    symdir_root.mkdir(parents=True)
    (symdir_root / "linked_dir").symlink_to(clean_root)
    with pytest.raises(ReleaseError) as symdir_exc:
        assert_sealed_artifact_clean(symdir_root, (secret,))
    assert symdir_exc.value.code == "url_gym_secret_leak"

    # Nonexistent root MUST fail closed (never silently pass).
    with pytest.raises(ReleaseError) as missing_exc:
        assert_sealed_artifact_clean(tmp_path / "does_not_exist", (secret,))
    assert missing_exc.value.code == "url_gym_secret_leak"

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


def test_assert_sealed_artifact_clean_adversarial_encodings_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "Hunter2/Secret!+9"
    secret_bytes = secret.encode("utf-8")

    # Independent adversarial payloads (never constructed via scanner internals).
    adversarial_cases: list[tuple[str, str, bytes]] = [
        ("raw", "site/a.txt", b"hello " + secret_bytes + b" world"),
        ("uppercase", "site/u.txt", b"VAL=" + secret.upper().encode("utf-8")),
        ("lowercase", "site/l.txt", b"val=" + secret.lower().encode("utf-8")),
        # Base64 embedded inside a larger blob at all 3 byte offsets (0, 1, 2).
        ("b64_off0", "replay/b0.txt", base64.b64encode(b"AAA" + secret_bytes + b"ZZZ")),
        ("b64_off1", "replay/b1.txt", base64.b64encode(b"A" + secret_bytes + b"ZZ")),
        ("b64_off2", "replay/b2.txt", base64.b64encode(b"AA" + secret_bytes + b"Z")),
        # URL-safe base64 embedded inside a larger blob at all 3 offsets (force - and _ chars).
        (
            "b64url_off0",
            "replay/u0.txt",
            base64.urlsafe_b64encode(b"\xfb\xff\xfe" + secret_bytes + b"\xff\xfe"),
        ),
        (
            "b64url_off1",
            "replay/u1.txt",
            base64.urlsafe_b64encode(b"\xfb" + secret_bytes + b"\xff\xfe"),
        ),
        (
            "b64url_off2",
            "replay/u2.txt",
            base64.urlsafe_b64encode(b"\xfb\xff" + secret_bytes + b"\xff"),
        ),
        # HTML decimal and hex entities (both full and partial).
        (
            "html_dec_full",
            "site/hdec.html",
            "".join(f"&#{ord(c)};" for c in secret).encode("ascii"),
        ),
        (
            "html_hex_full",
            "site/hhex.html",
            "".join(f"&#x{ord(c):x};" for c in secret).encode("ascii"),
        ),
        (
            "html_dec_partial",
            "site/hpart.html",
            b"<p>&#72;unter2/Secret!+9</p>",
        ),
        # JSON \uXXXX (full and partial) and \/ slash escapes.
        (
            "json_unicode_full",
            "blueprint/ju.json",
            ('{"v":"' + "".join(f"\\u{ord(c):04x}" for c in secret) + '"}').encode("ascii"),
        ),
        (
            "json_unicode_partial",
            "blueprint/jup.json",
            b'{"v":"Hunter2/\\u0053ecret!+9"}',
        ),
        (
            "json_escaped_slash",
            "blueprint/jslash.json",
            b'{"v":"Hunter2\\/Secret!+9"}',
        ),
        # JS encodeURIComponent leaves ! unencoded while encoding / and + (upper and lower hex).
        (
            "encode_uri_component_upper",
            "site/qs1.txt",
            b"q=Hunter2%2FSecret!%2B9",
        ),
        (
            "encode_uri_component_lower",
            "site/qs2.txt",
            b"q=Hunter2%2fSecret!%2b9",
        ),
        # Gzip with .gz extension AND raw gzip content without .gz extension.
        (
            "gzip_ext",
            "replay/body.json.gz",
            gzip.compress(b'{"leak": "' + secret_bytes + b'"}'),
        ),
        (
            "gzip_magic_no_ext",
            "replay/bodies/deadbeef01",
            gzip.compress(b"<html>" + secret_bytes + b"</html>"),
        ),
    ]

    for label, rel, payload in adversarial_cases:
        case_dir = tmp_path / f"adv_{label}"
        target = case_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        with pytest.raises(ReleaseError) as exc_info:
            assert_sealed_artifact_clean(case_dir, (secret,))
        assert exc_info.value.code == "url_gym_secret_leak", f"failed case {label}"
        assert secret not in str(exc_info.value)

    # Short 4-char secret MUST be caught by assert_sealed_artifact_clean.
    short_dir = tmp_path / "short_secret_case"
    short_dir.mkdir()
    (short_dir / "note.txt").write_text("value=K9z! ok", encoding="utf-8")
    with pytest.raises(ReleaseError) as short_exc:
        assert_sealed_artifact_clean(short_dir, ("K9z!",))
    assert short_exc.value.code == "url_gym_secret_leak"
    assert "K9z!" not in str(short_exc.value)

    # Secret ONLY in filename (clean file contents) MUST be caught without echoing secret.
    fname_dir = tmp_path / "fname_leak"
    (fname_dir / "site").mkdir(parents=True)
    (fname_dir / "site" / "Hunter2Secret.txt").write_text("clean content", encoding="utf-8")
    with pytest.raises(ReleaseError) as fname_exc:
        assert_sealed_artifact_clean(fname_dir, ("Hunter2Secret",))
    assert fname_exc.value.code == "url_gym_secret_leak"
    assert "Hunter2Secret" not in str(fname_exc.value)

    # Secret ONLY in directory name MUST be caught without echoing secret.
    dname_dir = tmp_path / "dname_leak"
    (dname_dir / "Hunter2Secret").mkdir(parents=True)
    (dname_dir / "Hunter2Secret" / "index.html").write_text("clean", encoding="utf-8")
    with pytest.raises(ReleaseError) as dname_exc:
        assert_sealed_artifact_clean(dname_dir, ("Hunter2Secret",))
    assert dname_exc.value.code == "url_gym_secret_leak"
    assert "Hunter2Secret" not in str(dname_exc.value)

    # I/O error during file read MUST fail closed (never swallowed).
    io_dir = tmp_path / "io_err_dir"
    io_dir.mkdir()
    bad_file = io_dir / "a.txt"
    bad_file.write_text("clean", encoding="utf-8")
    real_open = Path.open

    def _boom_open(self: Path, *args: object, **kwargs: object) -> object:
        if self == bad_file:
            raise PermissionError("simulated unreadable file")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _boom_open)
    with pytest.raises(ReleaseError) as io_exc:
        assert_sealed_artifact_clean(io_dir, ("Hunter2Secret",))
    assert io_exc.value.code == "url_gym_secret_leak"


def test_short_or_generic_cookie_values_do_not_corrupt_html_js_bodies() -> None:
    """NEW-1: Short/generic preference cookies must not corrupt HTML/JS while headers & long tokens stay scrubbed."""
    cred_cookies = {
        "cookies": [
            {"name": "consent", "value": "true"},
            {"name": "theme", "value": "dark"},
            {"name": "prefs", "value": "essential"},
            {"name": "banner", "value": "accepted"},
            {"name": "short_tok", "value": "abc1234"},  # < 8 chars
            {"name": "session", "value": "sess_secret_token_abc12345"},
        ],
        "local_storage": {
            "theme": "dark",
            "consent": "true",
            "auth_blob": "ls_session_token_xyz98765",
        },
        "refresh_token": "r!9z",
        "authorization": "a!8y",
        "token": "true",  # generic boolean flag excluded
    }
    secrets = extract_credential_secret_values(cred_cookies)
    assert "true" not in secrets
    assert "dark" not in secrets
    assert "essential" not in secrets
    assert "accepted" not in secrets
    assert "abc1234" not in secrets
    assert "sess_secret_token_abc12345" in secrets
    assert "ls_session_token_xyz98765" in secrets
    assert "r!9z" in secrets
    assert "a!8y" in secrets

    # cookie_header and headers["Cookie"] apply the exact same cookie filter.
    header_secrets = extract_credential_secret_values(
        {
            "cookie_header": "consent=true; theme=dark; mode=disabled; session=sess_secret_token_abc12345",
            "headers": {
                "Cookie": "lang=english; banner=declined; sid=header_sess_secret_98765",
            },
        }
    )
    assert header_secrets == ("sess_secret_token_abc12345", "header_sess_secret_98765")

    ctx = ScrubContext(secret_values=secrets)
    html_doc = (
        '<script>var ok=true; var tok="sess_secret_token_abc12345";</script>'
        '<div class="dark">essential accepted</div>'
    )
    scrubbed_html = scrub_body_bytes(
        html_doc.encode("utf-8"), "text/html; charset=utf-8", ctx
    ).decode("utf-8")
    assert "<script>var ok=true;" in scrubbed_html
    assert '<div class="dark">essential accepted</div>' in scrubbed_html
    assert "sess_secret_token_abc12345" not in scrubbed_html
    assert "alk_sim_secret_" in scrubbed_html

    # Cookie: and Set-Cookie: HTTP headers remain unconditionally scrubbed.
    scrubbed_req_headers = scrub_exchange_headers(
        {"Cookie": "consent=true; theme=dark; session=sess_secret_token_abc12345"},
        ctx,
        is_response=False,
    )
    assert "consent=true" not in scrubbed_req_headers["Cookie"]
    assert "theme=dark" not in scrubbed_req_headers["Cookie"]
    assert "sess_secret_token_abc12345" not in scrubbed_req_headers["Cookie"]
    assert "consent=alk_sim_session_" in scrubbed_req_headers["Cookie"]
    assert "theme=alk_sim_session_" in scrubbed_req_headers["Cookie"]
    assert "session=alk_sim_session_" in scrubbed_req_headers["Cookie"]


def test_scrub_json_otp_pin_2fa_camel_case_and_float_values() -> None:
    """N-P1-8: OTP/PIN/2FA camelCase/snake_case/kebab-case keys and float values must be scrubbed."""
    ctx = ScrubContext()
    payload = {
        "one_time_code": 654321,
        "pin_code": 1111,
        "oneTimeCode": 987654,
        "smsCode": 445566,
        "twoFactorCode": 112233,
        "cvv": 123.0,
        "nested": {
            "one_time_code": 654321.0,
            "two-factor-code": "778899",
            "2fa_code": 334455,
            "securityPin": 2468,
            "cardSecurityCode": 321,
            "verificationValue": 456.0,
            "loginCode": 889900,
            "totpCode": 112244,
            "cc_num": "4111-1111-1111-1111",
            "primaryAccountNumber": 4532015112830366,
            "oneTimePassword": "otp-str-99",
        },
        # Booleans under sensitive keys are not coerced to strings.
        "otp": True,
        "mfa_code": False,
        # Benign numbers remain strictly numeric.
        "page": 1,
        "id": 123456,
        "count": 42,
        "price": 19.99,
        "status_code": 200,
        "zip_code": 94107,
    }
    scrubbed = json.loads(
        scrub_body_bytes(
            json.dumps(payload).encode("utf-8"), "application/json", ctx
        ).decode("utf-8")
    )

    for top_key, forbidden in (
        ("one_time_code", "654321"),
        ("pin_code", "1111"),
        ("oneTimeCode", "987654"),
        ("smsCode", "445566"),
        ("twoFactorCode", "112233"),
        ("cvv", "123"),
    ):
        assert isinstance(scrubbed[top_key], str), top_key
        assert forbidden not in scrubbed[top_key], top_key
        assert scrubbed[top_key].startswith("alk_sim_secret_"), top_key

    nested = scrubbed["nested"]
    # Integer 654321 and float 654321.0 share the same canonical deterministic placeholder.
    assert nested["one_time_code"] == scrubbed["one_time_code"]
    for nested_key, forbidden in (
        ("two-factor-code", "778899"),
        ("2fa_code", "334455"),
        ("securityPin", "2468"),
        ("cardSecurityCode", "321"),
        ("verificationValue", "456"),
        ("loginCode", "889900"),
        ("totpCode", "112244"),
        ("oneTimePassword", "otp-str-99"),
    ):
        assert isinstance(nested[nested_key], str), nested_key
        assert forbidden not in nested[nested_key], nested_key
        assert nested[nested_key].startswith("alk_sim_secret_"), nested_key

    assert nested["cc_num"].startswith("XXXX-XXXX-XXXX-")
    assert nested["primaryAccountNumber"].startswith("XXXX-XXXX-XXXX-")

    # Booleans and benign numbers preserved cleanly.
    assert scrubbed["otp"] is True
    assert scrubbed["mfa_code"] is False
    assert scrubbed["page"] == 1 and type(scrubbed["page"]) is int
    assert scrubbed["id"] == 123456 and type(scrubbed["id"]) is int
    assert scrubbed["count"] == 42 and type(scrubbed["count"]) is int
    assert scrubbed["price"] == 19.99 and type(scrubbed["price"]) is float
    assert scrubbed["status_code"] == 200 and type(scrubbed["status_code"]) is int
    assert scrubbed["zip_code"] == 94107 and type(scrubbed["zip_code"]) is int


def test_scrub_custom_auth_headers_oauth_query_params_and_alk_sim_prefixed_secret() -> None:
    """P1-4 & CodeQL: custom auth headers, signed/OAuth query params, and alk_sim_-prefixed secrets are scrubbed."""
    ctx = ScrubContext(secret_values=("alk_sim_my_real_secret_pw",))
    headers = scrub_exchange_headers(
        {
            "X-Shop-Session": "sess_live_987654",
            "apikey": "sb_secret_abcdef12345",
            "X-Goog-Api-Key": "AIzaSyFakeKey1234567890",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        },
        ctx,
    )
    assert headers["X-Shop-Session"].startswith("alk_sim_session_")
    assert headers["apikey"].startswith("alk_sim_session_")
    assert headers["X-Goog-Api-Key"].startswith("alk_sim_session_")
    assert headers["Content-Type"] == "application/json"
    assert headers["Accept-Encoding"] == "gzip"

    cleaned_url = scrub_url(
        "https://shop.example.com/callback?code=oauth_code_123&state=csrf_state_9&X-Amz-Signature=deadbeef&page=2",
        ctx,
        strip_query=False,
    )
    assert "oauth_code_123" not in cleaned_url
    assert "csrf_state_9" not in cleaned_url
    assert "deadbeef" not in cleaned_url
    assert "page=2" in cleaned_url

    # A real secret that happens to start with "alk_sim_" must still be replaced (never returned verbatim).
    placeholder = ctx.secret_placeholder("alk_sim_my_real_secret_pw")
    assert placeholder != "alk_sim_my_real_secret_pw"
    assert placeholder == "alk_sim_secret_1"
    # Genuine placeholder stays idempotent.
    assert ctx.secret_placeholder("alk_sim_secret_1") == "alk_sim_secret_1"
