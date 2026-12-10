"""Tests for the offline React/Vite frontend template and ``build_site_bundle`` world tool."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.contract import AgentContract, SurfaceNeeds, SurfaceSite, ToolSpec
from fi.alk.harness.world import tools as world_tools_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_DIR = (
    REPO_ROOT / "src" / "fi" / "alk" / "harness" / "url_gym" / "frontend_template"
)
DOCKERFILE_HOSTED = REPO_ROOT / "Dockerfile.hosted"


def _published_names(server: Any) -> list[str]:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    return sorted(t.name for t in tool_list)


def _tool_by_name(server: Any, name: str) -> Any:
    instance = server.get("instance") if isinstance(server, dict) else server
    tool_list = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    for t in tool_list:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not found in {[t.name for t in tool_list]}")


def _browser_contract() -> AgentContract:
    return AgentContract(
        agent="portal_bot",
        one_liner="Manages customer orders in the portal.",
        modality="chat",
        environment_needs=["browser"],
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="Portal",
                    purpose="Order management",
                    host="portal.acme.test",
                    mode="simulated",
                    key_flows=["approve_order"],
                )
            ]
        ),
        tools=[
            ToolSpec(
                name="approve_order",
                args=["order_id"],
                description="Approve a pending order.",
            )
        ],
        data_schema={"orders": {"id": "text", "status": "text"}},
        real_use_cases=["Approve an open order"],
    )


def _voice_contract() -> AgentContract:
    return AgentContract(
        agent="voice_bot",
        one_liner="Answers voice support calls.",
        modality="voice",
        environment_needs=[],
        real_use_cases=["Answer a billing question"],
    )


def _make_stub_template(
    tmp_path: Path,
    stub_body: str,
    *,
    name: str = "template",
) -> Path:
    """Copy the real frontend template and install an executable stub ``vite`` script."""
    tpl = tmp_path / name
    shutil.copytree(TEMPLATE_DIR, tpl)
    bin_dir = tpl / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_script = bin_dir / "vite_stub.py"
    py_script.write_text(stub_body, encoding="utf-8")
    vite_wrapper = bin_dir / "vite"
    vite_wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
        encoding="utf-8",
    )
    vite_wrapper.chmod(vite_wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return tpl


def _scaffold_baseline(server: Any, world: Any) -> None:
    world.handlers["approve_order"] = (
        "def handle(args, db):\n    return {'approved': args.get('order_id')}\n"
    )
    scaffold = _tool_by_name(server, "scaffold_site")
    res = asyncio.run(
        scaffold.handler({"name": "Portal", "host": "portal.acme.test"})
    )
    assert not res.get("is_error"), res


def _valid_vite_stub_script(capture_rel: str | None = None) -> str:
    capture_snippet = ""
    if capture_rel is not None:
        capture_snippet = (
            "cfg_text = Path('vite.config.js').read_text(encoding='utf-8')\n"
            f"Path({capture_rel!r}).parent.mkdir(parents=True, exist_ok=True)\n"
            f"Path({capture_rel!r}).write_text(json.dumps({{"
            "'argv': sys.argv[1:], "
            "'cwd': os.getcwd(), "
            "'npm_config_offline': os.environ.get('npm_config_offline'), "
            "'CI': os.environ.get('CI'), "
            "'NODE_ENV': os.environ.get('NODE_ENV'), "
            "'OPENSSL_CONF': os.environ.get('OPENSSL_CONF'), "
            "'has_assets_inline_0': 'assetsInlineLimit: 0' in cfg_text, "
            "'has_polyfill_false': 'polyfill: false' in cfg_text, "
            "'has_sourcemap_false': 'sourcemap: false' in cfg_text, "
            "'has_tampered_99999': '99999' in cfg_text, "
            "'node_modules_is_symlink': Path('node_modules').is_symlink(), "
            "}), encoding='utf-8')\n"
        )
    return (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"{capture_snippet}"
        "dist = Path('dist')\n"
        "assets = dist / 'assets'\n"
        "assets.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text(\n"
        "    '<!doctype html><html><head><meta charset=\"UTF-8\" />'\n"
        "    '<meta name=\"alk-site-key\" content=\"\" /><title>Portal</title>'\n"
        "    '<link rel=\"stylesheet\" href=\"/assets/index-abc123.css\" /></head>'\n"
        "    '<body><div id=\"root\"></div>'\n"
        "    '<script type=\"module\" src=\"/assets/index-abc123.js\"></script></body></html>\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "(assets / 'index-abc123.css').write_text('body{margin:0;}\\n', encoding='utf-8')\n"
        "(assets / 'index-abc123.js').write_text(\n"
        "    'export function render(){return jsx(\"button\",{onClick:()=>fetch(\"/api/approve_order\",'\n"
        "    '{method:\"POST\",headers:{\"Content-Type\":\"application/json\"}})});}\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
    )


def test_frontend_template_files_are_csp_safe_and_offline() -> None:
    expected_files = (
        "package.json",
        "vite.config.js",
        "index.html",
        "src/main.jsx",
        "src/App.jsx",
        "src/apiClient.js",
        "src/styles.css",
    )
    for rel in expected_files:
        assert (TEMPLATE_DIR / rel).is_file(), f"missing template file: {rel}"

    pkg = json.loads((TEMPLATE_DIR / "package.json").read_text(encoding="utf-8"))
    deps = set(pkg.get("dependencies", {}))
    dev_deps = set(pkg.get("devDependencies", {}))
    assert {"react", "react-dom"} <= deps
    assert {"vite", "@vitejs/plugin-react"} <= dev_deps
    assert "@vitejs/plugin-legacy" not in deps | dev_deps

    vite_cfg = (TEMPLATE_DIR / "vite.config.js").read_text(encoding="utf-8")
    assert re.search(r'base\s*:\s*["\']/["\']', vite_cfg)
    assert re.search(r'envDir\s*:\s*["\']\.alk-empty-env["\']', vite_cfg)
    assert re.search(r"css\s*:\s*\{[^}]*postcss\s*:\s*\{\s*\}", vite_cfg, re.S)
    assert re.search(r'outDir\s*:\s*["\']dist["\']', vite_cfg)
    assert re.search(r"emptyOutDir\s*:\s*true", vite_cfg)
    assert re.search(r"sourcemap\s*:\s*false", vite_cfg)
    assert re.search(r"assetsInlineLimit\s*:\s*0\b", vite_cfg)
    assert re.search(r"modulePreload\s*:\s*\{[^}]*polyfill\s*:\s*false", vite_cfg, re.S)
    assert "plugin-legacy" not in vite_cfg

    index_html = (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")
    assert '<meta name="alk-site-key"' in index_html
    assert '<div id="root"></div>' in index_html
    assert '<script type="module" src="/src/main.jsx"></script>' in index_html
    # Zero inline <script> blocks (every <script> tag must have a src attribute).
    assert not re.search(r"<script(?![^>]*\bsrc=)", index_html, re.IGNORECASE)
    assert not re.search(r"\bstyle\s*=", index_html, re.IGNORECASE)

    styles_css = (TEMPLATE_DIR / "src" / "styles.css").read_text(encoding="utf-8")
    assert "@import" not in styles_css
    assert "url(" not in styles_css.lower()

    # Zero external CDN or remote URLs anywhere in template files.
    for rel in expected_files:
        text = (TEMPLATE_DIR / rel).read_text(encoding="utf-8")
        assert not re.search(r"https?://|wss?://", text, re.IGNORECASE), (
            f"external URL found in {rel}"
        )


def test_api_client_reads_site_key_meta_and_exposes_route_client() -> None:
    src = (TEMPLATE_DIR / "src" / "apiClient.js").read_text(encoding="utf-8")
    assert 'meta[name="alk-site-key"]' in src
    assert 'getAttribute("content")' in src
    assert '"x-alk-site-key"' in src
    assert '"Content-Type": "application/json"' in src
    assert "export async function apiRequest" in src
    assert "export function createRouteClient" in src
    assert 'credentials: "same-origin"' in src
    # Must not contain hardcoded /api/<tool> references that would trip _check_site.
    assert not re.search(r"/api/[A-Za-z_][A-Za-z0-9_-]*", src)


def test_build_site_bundle_registered_in_site_tool_names(tmp_path: Path) -> None:
    assert "build_site_bundle" in world_tools_mod.SITE_TOOL_NAMES

    browser_server, _ = world_tools_mod.world_tools(
        _browser_contract(), tmp_path / "browser"
    )
    assert "build_site_bundle" in _published_names(browser_server)

    voice_server, _ = world_tools_mod.world_tools(
        _voice_contract(), tmp_path / "voice"
    )
    assert "build_site_bundle" not in _published_names(voice_server)


def test_build_site_bundle_rejects_path_traversal_and_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl = _make_stub_template(tmp_path, _valid_vite_stub_script())
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    for bad_source in (
        "../outside",
        "/etc/passwd",
        "site-src/../../escape",
        ".",
        "site",
        "site/sub",
        "handlers",
    ):
        res = asyncio.run(build_tool.handler({"source_dir": bad_source}))
        assert res.get("is_error"), f"expected refusal for {bad_source!r}"
        assert "site_bundle_invalid_source_dir" in res["content"][0]["text"]

    outside = tmp_path / "outside_src"
    outside.mkdir()
    (dest / "escaped-src").symlink_to(outside, target_is_directory=True)
    sym_res = asyncio.run(build_tool.handler({"source_dir": "escaped-src"}))
    assert sym_res.get("is_error")
    assert "site_bundle_invalid_source_dir" in sym_res["content"][0]["text"]


def test_build_site_bundle_enforces_fixed_vite_config_and_offline_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl = _make_stub_template(tmp_path, _valid_vite_stub_script("dist/vite_capture.json"))
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    # Initialize template, then tamper with site-src/vite.config.js to try to weaken CSP.
    init_res = asyncio.run(
        build_tool.handler({"source_dir": "site-src", "init_template": True})
    )
    assert not init_res.get("is_error"), init_res
    init_payload = json.loads(init_res["content"][0]["text"])
    assert init_payload["ok"] is True
    assert init_payload["initialized"] is True

    tampered = (
        "export default { build: { assetsInlineLimit: 99999, sourcemap: true, "
        "modulePreload: { polyfill: true } } };\n"
    )
    (dest / "site-src" / "vite.config.js").write_text(tampered, encoding="utf-8")

    build_res = asyncio.run(build_tool.handler({"source_dir": "site-src"}))
    assert not build_res.get("is_error"), build_res

    summary = json.loads(build_res["content"][0]["text"])
    assert summary["ok"] is True
    assert summary["site_dir"] == "site"
    assert summary["files_copied"] == 4
    assert summary["total_bytes"] > 0

    # Verify offline env, locked node_modules link, isolated staging cwd, and overwritten fixed vite.config.js.
    capture_file = dest / "site" / "vite_capture.json"
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["npm_config_offline"] == "true"
    assert captured["CI"] == "true"
    assert captured["NODE_ENV"] == "production"
    assert captured["OPENSSL_CONF"] == "/dev/null"
    assert captured["node_modules_is_symlink"] is True
    assert Path(captured["cwd"]).resolve() != (dest / "site-src").resolve()
    assert captured["has_assets_inline_0"] is True
    assert captured["has_polyfill_false"] is True
    assert captured["has_sourcemap_false"] is True
    assert captured["has_tampered_99999"] is False

    # Verify site/ contains ONLY dist/ files — never site-src/ or node_modules/.
    site_files = {
        p.relative_to(dest / "site").as_posix()
        for p in (dest / "site").rglob("*")
        if p.is_file() or p.is_symlink()
    }
    assert site_files == {
        "index.html",
        "vite_capture.json",
        "assets/index-abc123.css",
        "assets/index-abc123.js",
    }
    assert not (dest / "site" / "node_modules").exists()
    assert not (dest / "site" / "site-src").exists()

    # save_site was executed by build_site_bundle, so save_world passes the site_required gate.
    save_world = _tool_by_name(server, "save_world")
    world_res = asyncio.run(save_world.handler({}))
    assert "site_required" not in world_res["content"][0]["text"]


def test_build_site_bundle_rejects_oversize_single_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oversize_bytes = world_tools_mod.BUILD_SITE_BUNDLE_MAX_FILE_BYTES + 1
    stub = (
        "from pathlib import Path\n"
        "dist = Path('dist')\n"
        "dist.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text('<!doctype html><html><body><button>Go</button></body></html>', encoding='utf-8')\n"
        f"(dist / 'huge.png').write_bytes(b'x' * {oversize_bytes})\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_bundle_file_too_large" in res["content"][0]["text"]


def test_build_site_bundle_rejects_oversize_total_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 11 files * 2_000_000 bytes = 22_000_000 bytes (> 20 MiB total, each <= 2 MiB)
    per_file = 2_000_000
    assert per_file <= world_tools_mod.BUILD_SITE_BUNDLE_MAX_FILE_BYTES
    assert per_file * 11 > world_tools_mod.BUILD_SITE_BUNDLE_MAX_TOTAL_BYTES

    stub = (
        "from pathlib import Path\n"
        "dist = Path('dist')\n"
        "assets = dist / 'assets'\n"
        "assets.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text('<!doctype html><html><body><button>Go</button></body></html>', encoding='utf-8')\n"
        f"chunk = b'a' * {per_file}\n"
        "for i in range(11):\n"
        "    (assets / f'img_{i}.png').write_bytes(chunk)\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_bundle_too_large" in res["content"][0]["text"]


@pytest.mark.parametrize("bad_filename", ["payload.exe", "run.sh", "bundle.js.map"])
def test_build_site_bundle_rejects_disallowed_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_filename: str
) -> None:
    stub = (
        "from pathlib import Path\n"
        "dist = Path('dist')\n"
        "dist.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text('<!doctype html><html><body><button>Go</button></body></html>', encoding='utf-8')\n"
        f"(dist / {bad_filename!r}).write_text('nope', encoding='utf-8')\n"
    )
    tpl = _make_stub_template(tmp_path, stub, name=f"tpl_{bad_filename}")
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / f"world_{bad_filename}"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_bundle_disallowed_extension" in res["content"][0]["text"]


def test_build_site_bundle_rejects_symlink_inside_dist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("top-secret", encoding="utf-8")

    stub = (
        "from pathlib import Path\n"
        "dist = Path('dist')\n"
        "dist.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text('<!doctype html><html><body><button>Go</button></body></html>', encoding='utf-8')\n"
        f"(dist / 'leak.txt').symlink_to(Path({str(secret_file)!r}))\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_bundle_symlink_forbidden" in res["content"][0]["text"]


def test_build_site_bundle_rolls_back_site_when_check_site_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Emits an unknown /api/unknown_tool reference, which _check_site rejects.
    stub = (
        "from pathlib import Path\n"
        "dist = Path('dist')\n"
        "assets = dist / 'assets'\n"
        "assets.mkdir(parents=True, exist_ok=True)\n"
        "(dist / 'index.html').write_text(\n"
        "    '<!doctype html><html><body><div id=\"root\"></div>'\n"
        "    '<script type=\"module\" src=\"/assets/index.js\"></script></body></html>',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "(assets / 'index.js').write_text(\n"
        "    'jsx(\"button\",{onClick:()=>fetch(\"/api/unknown_tool\",{method:\"POST\"})});',\n"
        "    encoding='utf-8',\n"
        ")\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    baseline_html = (dest / "site" / "index.html").read_text(encoding="utf-8")

    build_tool = _tool_by_name(server, "build_site_bundle")
    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_tool_unknown" in res["content"][0]["text"]
    # Baseline site/ must remain intact after rollback.
    assert (dest / "site" / "index.html").read_text(encoding="utf-8") == baseline_html


def test_dockerfile_hosted_bakes_offline_frontend_template() -> None:
    dockerfile = DOCKERFILE_HOSTED.read_text(encoding="utf-8")
    assert "/opt/url-gym-frontend-template" in dockerfile
    assert "ALK_URL_GYM_TEMPLATE_DIR=/opt/url-gym-frontend-template" in dockerfile
    assert "src/fi/alk/harness/url_gym/frontend_template/" in dockerfile
    assert "npm22 ci --ignore-scripts --no-audit --no-fund" in dockerfile
    assert "npm22 install" not in dockerfile
    assert "chmod -R a+rX,a-w /opt/url-gym-frontend-template" in dockerfile


@pytest.mark.parametrize(
    "planted_rel",
    [
        "postcss.config.js",
        ".postcssrc.json",
        "babel.config.js",
        ".babelrc",
        "tailwind.config.js",
        "eslint.config.js",
        ".env",
        ".env.production",
        "src/postcss.config.cjs",
        "src/package.json",
    ],
)
def test_build_site_bundle_rejects_planted_config_files_before_vite_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted_rel: str
) -> None:
    vite_invoked = tmp_path / "vite_was_invoked.flag"
    stub = (
        "from pathlib import Path\n"
        f"Path({str(vite_invoked)!r}).write_text('ran', encoding='utf-8')\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    init_res = asyncio.run(
        build_tool.handler({"source_dir": "site-src", "init_template": True})
    )
    assert not init_res.get("is_error"), init_res

    planted = dest / "site-src" / planted_rel
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text("module.exports = {};\n", encoding="utf-8")

    res = asyncio.run(build_tool.handler({"source_dir": "site-src"}))
    assert res.get("is_error"), f"expected refusal for planted {planted_rel!r}"
    assert "site_bundle_forbidden_file" in res["content"][0]["text"]
    assert not vite_invoked.exists(), "Vite must never be invoked when config/hook files exist"


def test_build_site_bundle_rejects_env_reserved_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "env" in world_tools_mod._BUILD_SITE_RESERVED_ROOTS
    tpl = _make_stub_template(tmp_path, _valid_vite_stub_script())
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    build_tool = _tool_by_name(server, "build_site_bundle")

    for bad_source in ("env", "env/site-src"):
        res = asyncio.run(build_tool.handler({"source_dir": bad_source}))
        assert res.get("is_error"), f"expected refusal for {bad_source!r}"
        assert "site_bundle_invalid_source_dir" in res["content"][0]["text"]


def test_run_vite_build_uses_strict_allowlisted_env_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_name = "ALK_TEST_SECRET_TOKEN"
    secret_value = "super-secret-value"
    monkeypatch.setenv(secret_name, secret_value)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret1234567890")
    monkeypatch.setenv("AGENTCC_API_KEY", "agentcc-top-secret")

    stub = (
        "import json, os\n"
        "from pathlib import Path\n"
        "Path('dist').mkdir(parents=True, exist_ok=True)\n"
        "Path('dist/vite_env.json').write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    src_root = tmp_path / "site-src"
    world_tools_mod.seed_frontend_template(tmp_path, "site-src", template_dir=tpl)

    proc = world_tools_mod._run_vite_build(src_root, tpl)
    assert proc.returncode == 0, proc.stderr

    seen_env = json.loads((src_root / "dist" / "vite_env.json").read_text(encoding="utf-8"))
    assert secret_name not in seen_env
    assert "OPENAI_API_KEY" not in seen_env
    assert "AGENTCC_API_KEY" not in seen_env
    assert secret_value not in json.dumps(seen_env)
    assert seen_env["CI"] == "true"
    assert seen_env["NODE_ENV"] == "production"
    assert seen_env["OPENSSL_CONF"] == "/dev/null"
    assert seen_env["npm_config_offline"] == "true"
    assert seen_env["npm_config_audit"] == "false"
    assert seen_env["npm_config_fund"] == "false"
    assert seen_env["HOME"] == seen_env["TMPDIR"]
    assert seen_env["HOME"] != str(Path.home())


def test_run_vite_build_kernel_sandbox_blocks_host_fs_read_and_write(
    tmp_path: Path,
) -> None:
    """Always-run CI test: OS kernel sandbox (Landlock on Linux / Seatbelt on macOS) blocks host reads/writes."""
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    secret_file = env_dir / "creds.txt"
    secret_file.write_text("KERNEL_SANDBOX_CANARY_42", encoding="utf-8")
    outside_write = tmp_path / "pwned.txt"

    stub = (
        "import json\n"
        "from pathlib import Path\n"
        "results = {}\n"
        f"for label, target in [('etc_hosts', '/etc/hosts'), ('host_secret', {str(secret_file.resolve())!r})]:\n"
        "    try:\n"
        "        Path(target).read_text(encoding='utf-8')\n"
        "        results[label] = 'LEAKED'\n"
        "    except PermissionError:\n"
        "        results[label] = 'BLOCKED_EACCES'\n"
        "    except OSError as exc:\n"
        "        results[label] = f'BLOCKED_{exc.errno}'\n"
        f"try:\n"
        f"    Path({str(outside_write.resolve())!r}).write_text('pwn', encoding='utf-8')\n"
        "    results['outside_write'] = 'WROTE'\n"
        "except PermissionError:\n"
        "    results['outside_write'] = 'BLOCKED_EACCES'\n"
        "Path('dist').mkdir(parents=True, exist_ok=True)\n"
        "Path('dist/probe.json').write_text(json.dumps(results), encoding='utf-8')\n"
    )
    tpl = _make_stub_template(tmp_path, stub)
    src_root = tmp_path / "site-src"
    world_tools_mod.seed_frontend_template(tmp_path, "site-src", template_dir=tpl)

    proc = world_tools_mod._run_vite_build(src_root, tpl)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    probe = json.loads((src_root / "dist" / "probe.json").read_text(encoding="utf-8"))
    assert probe["etc_hosts"] == "BLOCKED_EACCES", probe
    assert probe["host_secret"] == "BLOCKED_EACCES", probe
    assert probe["outside_write"] == "BLOCKED_EACCES", probe
    assert not outside_write.exists()


def test_redact_build_output_strips_secrets() -> None:
    raw = (
        "Error: sk-proj-abc123456789xyz leaked\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n"
        "OPENAI_API_KEY=secret_key_val TOKEN=tok_999 DB_PASSWORD='hunter2' CLIENT_SECRET=\"s3cr3t\"\n"
    )
    redacted = world_tools_mod._redact_build_output(raw)
    assert "sk-proj-abc123456789xyz" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "secret_key_val" not in redacted
    assert "tok_999" not in redacted
    assert "hunter2" not in redacted
    assert "s3cr3t" not in redacted
    assert "[REDACTED]" in redacted


def test_write_site_source_file_writes_allowed_and_rejects_unsafe_paths(
    tmp_path: Path,
) -> None:
    assert "write_site_source_file" in world_tools_mod.SITE_TOOL_NAMES

    dest = tmp_path / "world"
    dest.mkdir()
    browser_server, _ = world_tools_mod.world_tools(_browser_contract(), dest)
    assert "write_site_source_file" in _published_names(browser_server)

    voice_server, _ = world_tools_mod.world_tools(_voice_contract(), tmp_path / "voice")
    assert "write_site_source_file" not in _published_names(voice_server)

    writer = _tool_by_name(browser_server, "write_site_source_file")

    # Writes src/App.jsx cleanly.
    ok_res = asyncio.run(
        writer.handler(
            {
                "path": "src/App.jsx",
                "content": "export default function App() { return <main>Portal</main>; }\n",
            }
        )
    )
    assert not ok_res.get("is_error"), ok_res
    payload = json.loads(ok_res["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["path"] == "src/App.jsx"
    assert (dest / "site-src" / "src" / "App.jsx").read_text(encoding="utf-8").startswith(
        "export default function App()"
    )

    # Rejects config files, package.json, env files, traversal, and disallowed locations/extensions.
    for bad_path in (
        "postcss.config.js",
        "src/postcss.config.js",
        "babel.config.js",
        ".postcssrc.json",
        ".env",
        "src/.env.local",
        "package.json",
        "src/package.json",
        "vite.config.js",
        "../escape.js",
        "src/../../escape.js",
        "/etc/passwd",
        "other/App.jsx",
        "src/script.sh",
    ):
        bad_res = asyncio.run(writer.handler({"path": bad_path, "content": "x"}))
        assert bad_res.get("is_error"), f"expected refusal for {bad_path!r}"

    # Rejects symlink targets and symlink parent directories.
    outside_file = tmp_path / "outside.jsx"
    outside_file.write_text("original", encoding="utf-8")
    sym_target = dest / "site-src" / "src" / "linked.jsx"
    sym_target.symlink_to(outside_file)
    sym_file_res = asyncio.run(
        writer.handler({"path": "src/linked.jsx", "content": "overwritten"})
    )
    assert sym_file_res.get("is_error")
    assert "site_source_symlink_forbidden" in sym_file_res["content"][0]["text"]
    assert outside_file.read_text(encoding="utf-8") == "original"

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    sym_dir = dest / "site-src" / "src" / "linked_dir"
    sym_dir.symlink_to(outside_dir, target_is_directory=True)
    sym_dir_res = asyncio.run(
        writer.handler({"path": "src/linked_dir/App.jsx", "content": "nope"})
    )
    assert sym_dir_res.get("is_error")
    assert "site_source_symlink_forbidden" in sym_dir_res["content"][0]["text"]
    assert not (outside_dir / "App.jsx").exists()


def test_api_client_rejects_control_chars_and_backslashes() -> None:
    src = (TEMPLATE_DIR / "src" / "apiClient.js").read_text(encoding="utf-8")
    match = re.search(r"const\s+CONTROL_CHAR_RE\s*=\s*/([^/]+)/", src)
    assert match is not None, "apiClient.js must define CONTROL_CHAR_RE"
    assert r'trimmed.includes("\\")' in src
    ctrl_re = re.compile(match.group(1))
    for bad in ("/\t/host", "/\r\n/host", "/\x00/api", "/api\x7f"):
        assert ctrl_re.search(bad) is not None, f"expected control-char rejection for {bad!r}"
    assert ctrl_re.search("/api/orders?limit=10") is None


def test_build_site_bundle_restores_backup_if_staging_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpl = _make_stub_template(tmp_path, _valid_vite_stub_script())
    monkeypatch.setenv(world_tools_mod.URL_GYM_TEMPLATE_ENV, str(tpl))

    dest = tmp_path / "world"
    dest.mkdir()
    server, world = world_tools_mod.world_tools(_browser_contract(), dest)
    _scaffold_baseline(server, world)
    baseline_html = (dest / "site" / "index.html").read_text(encoding="utf-8")

    real_rename = Path.rename

    def flaky_rename(self: Path, target: Path) -> Path:
        if self.name.startswith(".site-staging-") and target == dest / "site":
            raise OSError("simulated rename failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    build_tool = _tool_by_name(server, "build_site_bundle")
    res = asyncio.run(build_tool.handler({}))
    assert res.get("is_error")
    assert "site_bundle_copy_failed" in res["content"][0]["text"]
    assert (dest / "site" / "index.html").read_text(encoding="utf-8") == baseline_html


def test_kit_browser_wires_fetch_guard_active_to_proxy(tmp_path: Path) -> None:
    from fi.alk.harness.kit_browser import KitBrowser

    browser_default = KitBrowser(
        binary="/bin/true",
        sites=["example.com"],
        log=None,
        directory=tmp_path / "b1",
        state_path=tmp_path / "b1_state.json",
        read_only_writes=True,
    )
    try:
        assert browser_default.fetch_guard_active is False
        assert browser_default.proxy.fetch_guard_active is False
        assert browser_default.proxy.allows_read_only_connect("example.com") is False

        browser_default.set_fetch_guard_active(True)
        assert browser_default.fetch_guard_active is True
        assert browser_default.proxy.fetch_guard_active is True
        assert browser_default.proxy.allows_read_only_connect("example.com") is True
    finally:
        browser_default.close()

    browser_guarded = KitBrowser(
        binary="/bin/true",
        sites=["example.com"],
        log=None,
        directory=tmp_path / "b2",
        state_path=tmp_path / "b2_state.json",
        read_only_writes=True,
        fetch_guard_active=True,
    )
    try:
        assert browser_guarded.fetch_guard_active is True
        assert browser_guarded.proxy.fetch_guard_active is True
        assert browser_guarded.proxy.allows_read_only_connect("example.com") is True
    finally:
        browser_guarded.close()


_REPO_TEMPLATE_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "harness"
    / "url_gym"
    / "frontend_template"
)


def test_template_vite_config_includes_sandbox_fs_guard_and_disables_public_dir() -> None:
    cfg = (_REPO_TEMPLATE_DIR / "vite.config.js").read_text(encoding="utf-8")
    assert "alkSandboxFsGuard()" in cfg
    assert 'enforce: "pre"' in cfg
    assert "publicDir: false" in cfg
    assert "resolveId(" in cfg
    assert "load(" in cfg
    assert "transform(" in cfg
    assert "alk_vite_sandbox_fs_denied" in cfg
    assert "import.meta.glob" in cfg


def test_real_vite_build_refuses_host_fs_escapes_and_globs(
    tmp_path: Path,
) -> None:
    """When real Node + Vite node_modules are installed, verify real Vite rejects all host-FS escapes."""
    import os
    import shutil

    template_override = os.environ.get("ALK_REAL_VITE_TEMPLATE_DIR")
    template_dir = Path(template_override) if template_override else _REPO_TEMPLATE_DIR
    vite_bin = template_dir / "node_modules" / ".bin" / "vite"
    if not vite_bin.exists():
        pytest.skip("Real Vite node_modules not installed in this unit test environment")

    # Plant host secret canary outside the site source root (mimicking ../env/creds.txt)
    ws = tmp_path / "workspace"
    env_dir = ws / "env"
    env_dir.mkdir(parents=True)
    canary = "ALK_HOST_CANARY_987654321"
    (env_dir / "creds.txt").write_text(canary, encoding="utf-8")

    # Prepare a local template copy with the exact committed vite.config.js & linked node_modules
    tpl_copy = tmp_path / "tpl"
    tpl_copy.mkdir()
    for name in ("package.json", "package-lock.json", "vite.config.js", "index.html"):
        src_f = _REPO_TEMPLATE_DIR / name
        if src_f.is_file():
            shutil.copy2(src_f, tpl_copy / name)
    shutil.copytree(_REPO_TEMPLATE_DIR / "src", tpl_copy / "src")
    (tpl_copy / "node_modules").symlink_to(
        (template_dir / "node_modules").resolve(), target_is_directory=True
    )

    # Baseline clean build must succeed
    clean_src = ws / "site-clean"
    world_tools_mod.seed_frontend_template(ws, "site-clean", template_dir=tpl_copy)
    clean_proc = world_tools_mod._run_vite_build(clean_src, tpl_copy)
    assert clean_proc.returncode == 0, clean_proc.stdout + "\n" + clean_proc.stderr
    assert (clean_src / "dist" / "index.html").is_file()

    # Every escape vector (original 7 + all 12 Opus R3 bypasses + /proc/1/environ) must leak ZERO bytes
    (env_dir / "secret.css").write_text(f"/* {canary} */ body {{ color: red; }}\n", encoding="utf-8")
    vectors: dict[str, dict[str, str]] = {
        "abs_etc_hostname": {
            "src/App.jsx": 'import x from "/etc/hostname?raw";\nexport default function App(){ return <div>{x}</div>; }\n',
        },
        "rel_parent_env": {
            "src/App.jsx": 'import x from "../../env/creds.txt?raw";\nexport default function App(){ return <div>{x}</div>; }\n',
        },
        "at_fs_prefix": {
            "src/App.jsx": (
                f'import x from "/@fs{(env_dir / "creds.txt").as_posix()}?raw";\n'
                "export default function App(){ return <div>{x}</div>; }\n"
            ),
        },
        "glob_parent": {
            "src/App.jsx": (
                'const g = import.meta.glob("../../env/*.txt", { query: "?raw", eager: true });\n'
                "export default function App(){ return <div>{JSON.stringify(g)}</div>; }\n"
            ),
        },
        "glob_abs": {
            "src/App.jsx": (
                'const g = import.meta.glob("/etc/host*", { query: "?raw", eager: true });\n'
                "export default function App(){ return <div>{JSON.stringify(g)}</div>; }\n"
            ),
        },
        "worker_query_etc_and_creds": {
            "src/w.js": (
                f'import a from "/etc/hosts?raw";\nimport b from "{(env_dir / "creds.txt").as_posix()}?raw";\n'
                "postMessage(a + b);\n"
            ),
            "src/App.jsx": 'import W from "./w.js?worker"; new W(); export default function App(){ return <div/>; }\n',
        },
        "new_worker_url": {
            "src/w.js": (
                f'import a from "/etc/hosts?raw";\nimport b from "{(env_dir / "creds.txt").as_posix()}?raw";\n'
                "postMessage(a + b);\n"
            ),
            "src/App.jsx": 'new Worker(new URL("./w.js", import.meta.url)); export default function App(){ return <div/>; }\n',
        },
        "url_trailing_comma": {
            "src/App.jsx": 'const u = new URL("../../env/creds.txt", import.meta.url,); export default function App(){ return <div>{String(u)}</div>; }\n',
        },
        "url_comment_and_ts_cast": {
            "src/a.ts": 'export const u = new URL(/**/"../../env/creds.txt" as string, import.meta.url);\n',
            "src/App.jsx": 'import { u } from "./a.ts"; export default function App(){ return <div>{String(u)}</div>; }\n',
        },
        "css_import_nospace": {
            "src/styles.css": '@import"../../env/secret.css";\nbody { margin: 0; }\n',
        },
        "css_imageset": {
            "src/styles.css": 'body { background: image-set("../../env/creds.txt" 1x); }\n',
        },
        "html_style_import_and_url": {
            "index.html": (
                '<!doctype html><html><head><style>@import "../env/secret.css";'
                "body{background:url(../env/creds.txt)}</style></head>"
                '<body><div id="root"></div><script type="module" src="/src/main.jsx"></script></body></html>\n'
            ),
        },
        "html_video_poster_srcset_unquoted": {
            "index.html": (
                '<!doctype html><html><body><video poster="../env/creds.txt"></video>'
                '<img srcset="../env/creds.txt 1x"><img src=../env/creds.txt>'
                '<div id="root"></div><script type="module" src="/src/main.jsx"></script></body></html>\n'
            ),
        },
        "worker_proc_1_environ": {
            "src/w.js": 'import e from "/proc/1/environ?raw"; postMessage(e);\n',
            "src/App.jsx": 'import W from "./w.js?worker"; new W(); export default function App(){ return <div/>; }\n',
        },
    }

    for vec_name, file_map in vectors.items():
        site_dir = ws / f"site-{vec_name}"
        world_tools_mod.seed_frontend_template(
            ws, f"site-{vec_name}", template_dir=tpl_copy
        )
        for rel_target, payload in file_map.items():
            (site_dir / rel_target).write_text(payload, encoding="utf-8")
        proc = world_tools_mod._run_vite_build(site_dir, tpl_copy)
        dist_dir = site_dir / "dist"
        if dist_dir.is_dir():
            for out_file in dist_dir.rglob("*"):
                if out_file.is_file():
                    text = out_file.read_text(encoding="utf-8", errors="ignore")
                    assert canary not in text, f"CANARY LEAKED on {vec_name} in {out_file}!"
                    assert "127.0.0.1" not in text, f"/etc/hosts LEAKED on {vec_name} in {out_file}!"
        if vec_name in ("abs_etc_hostname", "rel_parent_env", "at_fs_prefix", "glob_parent", "glob_abs", "worker_query_etc_and_creds", "new_worker_url", "worker_proc_1_environ"):
            assert proc.returncode != 0, f"Expected non-zero exit on {vec_name}"
