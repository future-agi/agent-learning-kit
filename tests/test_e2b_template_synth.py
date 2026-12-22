"""Wave 3 single-hosted-image tests for synthetic modality assets, licenses, and E2B certification."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@pytest.fixture
def script():
    path = ROOT / "scripts" / "e2b-template.py"
    spec = importlib.util.spec_from_file_location("e2b_template_synth_script", path)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    try:
        spec.loader.exec_module(loaded)
        yield loaded
    finally:
        sys.modules.pop(spec.name, None)


def _parse_dockerfile_run_blocks(dockerfile_text: str) -> list[str]:
    """Return logical RUN command strings with backslash line-continuations joined."""
    blocks: list[str] = []
    lines = dockerfile_text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("RUN "):
            parts = [stripped[4:].rstrip("\\").rstrip()]
            while lines[i].rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                parts.append(lines[i].strip().rstrip("\\").rstrip())
            blocks.append(" ".join(p for p in parts if p))
        i += 1
    return blocks


def _extract_heredoc_py(cmd: str) -> str:
    body = cmd.split("<<'PY'\n", 1)[1]
    return body.rsplit("\nPY", 1)[0]


def test_dockerfile_hosted_synth_fonts_katex_notice_and_zero_forbidden_tokens(script) -> None:
    hosted_df = (ROOT / "Dockerfile.hosted").read_text(encoding="utf-8")
    lower = hosted_df.lower()

    # 1. OFL fonts + fc-cache installed via apt-get
    assert "fonts-noto-core" in hosted_df
    assert "fonts-liberation2" in hosted_df
    assert "fc-cache -f" in hosted_df

    # 2. Pinned-SHA KaTeX dist into read-only /opt/katex
    assert script.KATEX_DIR == "/opt/katex"
    assert script.KATEX_TARBALL_URL.startswith("https://")
    assert HEX64_RE.fullmatch(script.KATEX_TARBALL_SHA256)
    assert script.KATEX_TARBALL_URL in hosted_df
    assert script.KATEX_TARBALL_SHA256 in hosted_df
    assert script.KATEX_LICENSE_URL in hosted_df
    assert "ENV ALK_KATEX_DIR=/opt/katex" in hosted_df
    assert "/opt/katex/licenses.json" in hosted_df
    assert "chmod -R a+rX,a-w /opt/katex" in hosted_df

    assert set(script.KATEX_VENDOR_ASSETS) == {"katex.min.js", "katex.min.css", "LICENSE"}
    for name, spec in script.KATEX_VENDOR_ASSETS.items():
        assert HEX64_RE.fullmatch(spec["sha256"]), f"invalid sha256 for {name}: {spec['sha256']!r}"
        assert spec["spdx"] == "MIT"
        assert spec["sha256"] in hosted_df, f"missing SHA-256 in Dockerfile.hosted for {name}"

    # Structural verification of the KaTeX fetch RUN block (no error swallowing, strict sha256sum -c -)
    run_blocks = _parse_dockerfile_run_blocks(hosted_df)
    katex_blocks = [b for b in run_blocks if "/opt/katex/LICENSE" in b and "curl " in b]
    assert len(katex_blocks) == 1, f"expected 1 katex fetch RUN block, got {len(katex_blocks)}"
    katex_block = katex_blocks[0]
    assert "|| true" not in katex_block and "|| :" not in katex_block
    sha_matches = re.findall(
        r"&&\s*printf\s+'%s\\n'\s+(.+?)\s*\|\s*sha256sum\s+-c\s+-\s*&&",
        katex_block,
    )
    assert len(sha_matches) == 2, (
        f"expected 2 strict sha256sum -c - chains (download + extracted files), got {len(sha_matches)}"
    )
    assert f"'{script.KATEX_TARBALL_SHA256}  /tmp/katex-v{script.KATEX_VERSION}.tar.gz'" in sha_matches[0]
    assert f"'{script.KATEX_VENDOR_ASSETS['LICENSE']['sha256']}  /opt/katex/LICENSE'" in sha_matches[0]
    for name, spec in script.KATEX_VENDOR_ASSETS.items():
        assert f"'{spec['sha256']}  /opt/katex/{name}'" in sha_matches[1]
    assert "katex/fonts/*.woff2" in katex_block
    assert "chmod -R a+rX,a-w /opt/katex" in katex_block

    # 3. /opt/alk/NOTICE updated with KaTeX (MIT), Noto & Liberation (OFL-1.1), and ENABLE (Public Domain)
    notice_pos = hosted_df.index(">> /opt/alk/NOTICE")
    readonly_alk = re.search(r"chmod -R a-w /opt/alk(?:\s|$)", hosted_df)
    assert readonly_alk is not None
    assert notice_pos < readonly_alk.start()
    notice_line = next(line for line in hosted_df.splitlines() if ">> /opt/alk/NOTICE" in line)
    for token in ("KaTeX", "MIT", "fonts-noto-core", "fonts-liberation2", "OFL-1.1", "ENABLE", "Public Domain"):
        assert token in notice_line, f"missing {token!r} in /opt/alk/NOTICE append line"
    # Existing Watercolour/DesignWorld notices remain intact
    for existing_token in ("p5.js v2.3.2", "LGPL-2.1-or-later", "p5.brush v2.2.1", "DesignWorld OFL-1.1"):
        assert existing_token in notice_line

    # 4. Preserves claude_agent_sdk/_bundled/claude assertion
    assert 'pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"' in hosted_df

    # 5. Strictly ZERO banned heavy/GPL/proprietary TTS or solver tokens anywhere in Dockerfile.hosted
    for forbidden in (
        "kokoro",
        "onnxruntime",
        "ortools",
        "highspy",
        "espeak",
        "phonemizer",
        "num2words",
        "elevenlabs",
    ):
        assert forbidden not in lower, f"forbidden token {forbidden!r} found in Dockerfile.hosted"


def test_zero_committed_katex_or_font_binaries() -> None:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    forbidden_names = {"katex.min.js", "katex.min.css", "katex.tar.gz"}
    bad = [p for p in tracked if Path(p).name in forbidden_names]
    assert bad == [], f"forbidden committed KaTeX binaries: {bad}"


def test_e2b_template_keeps_single_hosted_profile_safety_gates_and_four_synth_checks(script) -> None:
    # Approved Founder Decision #2: SINGLE hosted template only — ZERO synth profile!
    assert script.SUPPORTED_PROFILES == ("hosted", "lean4")
    assert set(script.PROFILE_TEMPLATE_IDENTITIES) == {"hosted", "lean4"}
    assert "synth" not in script.SUPPORTED_PROFILES
    assert script.HOSTED_RUNTIME_ENV["ALK_KATEX_DIR"] == "/opt/katex"

    parser = script._parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--profile", "synth"])

    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    # Preserved safety gates (UNTOUCHED)
    assert "no-ortools-no-highspy" in checks
    assert "no-heavy-ml-packages" in checks
    assert "claude-agent-sdk-bundled-cli" in checks
    cli_harness_src = inspect.getsource(script._verify_cli_harnesses)
    assert "cli-harness-no-bundled-claude" in cli_harness_src

    # All 4 new synth-* certification checks wired into hosted profile & run as svc-control
    assert script.SYNTH_HOSTED_CERT_CHECKS == (
        "synth-no-gpl",
        "synth-katex-assets",
        "synth-fonts-ofl",
        "synth-document-and-multimodal-e2e",
    )
    for label in script.SYNTH_HOSTED_CERT_CHECKS:
        assert label in checks, f"missing synth certification check {label!r}"
        assert script._base_check_user(label) == "svc-control"
        py_src = _extract_heredoc_py(checks[label])
        compile(py_src, f"<{label}>", "exec")


def test_synth_check_bodies_cover_all_required_assertions(script) -> None:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    # 1. synth-no-gpl
    no_gpl = checks["synth-no-gpl"]
    for pkg in (
        "phonemizer",
        "phonemizer-fork",
        "espeakng-loader",
        "piper-tts",
        "kokoro",
        "kokoro-onnx",
        "num2words",
        "soxr",
        "soundfile",
    ):
        assert f'"{pkg}"' in no_gpl, f"synth-no-gpl missing blocked package {pkg!r}"
    assert "libespeak-ng*" in no_gpl

    # 2. synth-katex-assets
    katex_cmd = checks["synth-katex-assets"]
    assert "/opt/katex" in katex_cmd
    assert "katex.min.js" in katex_cmd
    assert "katex.min.css" in katex_cmd
    assert "LICENSE" in katex_cmd
    assert "render_latex_expression_png" in katex_cmd
    assert r"\\frac{a}{b}" in katex_cmd or r"\frac{a}{b}" in katex_cmd

    # 3. synth-fonts-ofl
    fonts_cmd = checks["synth-fonts-ofl"]
    assert "fc-list" in fonts_cmd
    assert "check_font_cmap_coverage" in fonts_cmd
    assert "resolve_pinned_font_paths" in fonts_cmd
    assert "image_width=100" in fonts_cmd
    assert "image_height=100" in fonts_cmd
    for fam in ("Noto Sans Devanagari", "Noto Sans Tamil", "Noto Sans Bengali", "Liberation Sans"):
        assert fam in fonts_cmd

    # 4. synth-document-and-multimodal-e2e
    e2e_cmd = checks["synth-document-and-multimodal-e2e"]
    assert 'modality="ocr_document"' in e2e_cmd
    assert "count=6" in e2e_cmd
    assert 'modality="multimodal_vqa"' in e2e_cmd
    assert "count=4" in e2e_cmd
    assert "fi.alk.harness.corpora" in e2e_cmd
    assert '"verify"' in e2e_cmd
    assert '"--hosted"' in e2e_cmd


def test_synth_no_gpl_check_body_catches_libespeak_on_filesystem(script, tmp_path: Path) -> None:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    clean_root = tmp_path / "fs"
    (clean_root / "lib").mkdir(parents=True)
    py_body = _extract_heredoc_py(checks["synth-no-gpl"]).replace(
        'scan_roots = ("/usr", "/lib", "/lib64", "/opt")',
        f"scan_roots = ({str(clean_root)!r},)",
    )
    ok = subprocess.run([sys.executable, "-c", py_body], capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stderr

    # Planting a libespeak-ng shared library must fail certification loudly.
    (clean_root / "lib" / "libespeak-ng.so.1").write_bytes(b"fake-gpl-so")
    bad = subprocess.run([sys.executable, "-c", py_body], capture_output=True, text=True, check=False)
    assert bad.returncode != 0
    assert "libespeak-ng" in bad.stderr


def test_synth_katex_asset_verification_catches_tampering_and_writability(
    script, tmp_path: Path
) -> None:
    catalog = json.loads((ROOT / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    checks = dict(script._base_checks(catalog))

    katex_dir = tmp_path / "katex"
    fonts_dir = katex_dir / "fonts"
    fonts_dir.mkdir(parents=True)

    manifest_files: dict[str, dict[str, str]] = {}
    overrides: dict[str, dict[str, str]] = {}
    for name, spec in script.KATEX_VENDOR_ASSETS.items():
        payload = b"The MIT License (MIT)\n" if name == "LICENSE" else f"// synthetic {name}\n".encode("utf-8")
        p = katex_dir / name
        p.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        manifest_files[name] = {**spec, "sha256": digest}
        overrides[name] = {**spec, "sha256": digest}
    for i in range(20):
        (fonts_dir / f"KaTeX_Font_{i:02d}.woff2").write_bytes(b"wOF2")
    (katex_dir / "licenses.json").write_text(
        json.dumps({"spdx": "MIT", "files": manifest_files}), encoding="utf-8"
    )

    notice = tmp_path / "NOTICE"
    notice.write_text(
        "KaTeX (MIT)\nNoto & Liberation (OFL-1.1)\nENABLE (Public Domain)\n",
        encoding="utf-8",
    )

    # Strip the live Chromium render tail so we test the asset/digest/readonly/NOTICE gates offline.
    full_py = _extract_heredoc_py(checks["synth-katex-assets"])
    asset_only_py = (
        full_py.split("rendered = render_latex_expression_png", 1)[0]
        .replace("from fi.alk.synth.document.latex import render_latex_expression_png\n", "")
        .replace(repr(script.KATEX_DIR), repr(str(katex_dir)))
        .replace(repr(script.ALK_NOTICE_PATH), repr(str(notice)))
        .replace(
            repr(json.dumps(script.KATEX_VENDOR_ASSETS, sort_keys=True)),
            repr(json.dumps(overrides, sort_keys=True)),
        )
    )

    # Writable directory/files MUST fail.
    writable = subprocess.run(
        [sys.executable, "-c", asset_only_py], capture_output=True, text=True, check=False
    )
    assert writable.returncode != 0

    # Make tree read-only (matching `chmod -R a+rX,a-w /opt/katex`) -> MUST pass.
    try:
        for p in sorted(katex_dir.rglob("*"), reverse=True):
            os.chmod(p, 0o555 if p.is_dir() else 0o444)
        os.chmod(katex_dir, 0o555)

        ok = subprocess.run(
            [sys.executable, "-c", asset_only_py], capture_output=True, text=True, check=False
        )
        assert ok.returncode == 0, ok.stderr

        # Tampering with katex.min.js (even while keeping it read-only) MUST fail SHA-256 check.
        os.chmod(katex_dir, 0o755)
        os.chmod(katex_dir / "katex.min.js", 0o644)
        (katex_dir / "katex.min.js").write_bytes(b"tampered")
        os.chmod(katex_dir / "katex.min.js", 0o444)
        os.chmod(katex_dir, 0o555)

        tampered = subprocess.run(
            [sys.executable, "-c", asset_only_py], capture_output=True, text=True, check=False
        )
        assert tampered.returncode != 0
        assert "sha256 mismatch" in tampered.stderr
    finally:
        os.chmod(katex_dir, 0o755)
        for p in sorted(katex_dir.rglob("*")):
            os.chmod(p, 0o755 if p.is_dir() else 0o644)


def test_e2b_template_dry_run_allow_dirty_exits_zero() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "e2b-template.py"),
            "--dry-run",
            "--allow-dirty",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "E2B_TEMPLATE_PROFILE=hosted" in proc.stdout
    assert "DRY_RUN ok" in proc.stdout
