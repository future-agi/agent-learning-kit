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


def _valid_vite_stub_script(capture_file: Path | None = None) -> str:
    capture_snippet = ""
    if capture_file is not None:
        capture_snippet = (
            f"Path({str(capture_file)!r}).write_text(json.dumps({{"
            "'argv': sys.argv[1:], "
            "'cwd': os.getcwd(), "
            "'npm_config_offline': os.environ.get('npm_config_offline'), "
            "'CI': os.environ.get('CI'), "
            "'NODE_ENV': os.environ.get('NODE_ENV'), "
            "'vite_config': Path('vite.config.js').read_text(encoding='utf-8'), "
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
    capture_file = tmp_path / "vite_capture.json"
    tpl = _make_stub_template(tmp_path, _valid_vite_stub_script(capture_file))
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
    assert summary["files_copied"] == 3
    assert summary["total_bytes"] > 0

    # Verify offline env, locked node_modules link, and overwritten fixed vite.config.js.
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["npm_config_offline"] == "true"
    assert captured["CI"] == "true"
    assert captured["NODE_ENV"] == "production"
    assert captured["node_modules_is_symlink"] is True
    assert "assetsInlineLimit: 0" in captured["vite_config"]
    assert "polyfill: false" in captured["vite_config"]
    assert "sourcemap: false" in captured["vite_config"]
    assert "99999" not in captured["vite_config"]

    # Verify site/ contains ONLY dist/ files — never site-src/ or node_modules/.
    site_files = {
        p.relative_to(dest / "site").as_posix()
        for p in (dest / "site").rglob("*")
        if p.is_file() or p.is_symlink()
    }
    assert site_files == {
        "index.html",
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
    assert "npm22" in dockerfile
    assert "chmod -R a+rX,a-w /opt/url-gym-frontend-template" in dockerfile
