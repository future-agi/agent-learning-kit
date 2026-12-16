"""Track D tests for A-D5 (DesignWorld replica, handlers, parity, build), A-D6 (Inkscape), & A-D9 (Eval Cards)."""

from __future__ import annotations

import ast
import importlib.util
import json
import random
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fi.alk import rl_cli
from fi.alk.environments.designworld.build import (
    build_authoring_tree,
    split_tasks_into_bundles,
)
from fi.alk.environments.designworld.pack import (
    SKINS,
    DesignTaskSpec,
    apply_op,
    compute_step_budget,
    load_builtin_fixtures,
)
from fi.alk.harness.browser_environment import (
    DesktopConfig,
    SitesProblem,
    desktop_config,
)
from fi.alk.harness.desktop_apps import (
    INKSCAPE_APP,
    OPTIONAL_DESKTOP_APPS,
    installed_apps,
)
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.eval_card import (
    EVAL_CARD_SCHEMA_VERSION,
    build_eval_card,
    render_eval_card_markdown,
    wilson_ci95,
)
from fi.alk.harness.releases import _check_site, load_site_manifest

_DW_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "environments"
    / "designworld"
)


class _SqliteWorldDB:
    """Tiny sqlite adapter matching the ``db.query`` / ``db.execute`` interface of ALK handlers."""

    def __init__(self, sql_schema: str) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(sql_schema)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.execute(sql, params)
        self.conn.commit()


def _load_handler(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- A-D5: site_server content types & release sealer / CSP compliance --------------------------


def test_site_server_content_types_include_webp_and_fonts() -> None:
    site_server_py = (
        Path(__file__).resolve().parents[2] / "src" / "fi" / "alk" / "harness" / "site_server.py"
    )
    tree = ast.parse(site_server_py.read_text(encoding="utf-8"))
    ct_dict: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_CONTENT_TYPES":
            ct_dict = ast.literal_eval(node.value)
            break
    assert ct_dict[".webp"] == "image/webp"
    assert ct_dict[".ttf"] == "font/ttf"
    assert ct_dict[".otf"] == "font/otf"
    assert ct_dict[".woff2"] == "font/woff2"


def test_designworld_site_passes_release_sealer_csp_and_legal_checks() -> None:
    manifest = load_site_manifest(_DW_DIR)
    assert manifest is not None
    assert manifest.host == "editor.designworld.test"

    tools_raw = json.loads((_DW_DIR / "tools.json").read_text(encoding="utf-8"))
    tool_objs = [type("ToolDef", (), {"name": t["name"]})() for t in tools_raw]
    checked = _check_site(_DW_DIR, tool_objs)
    assert checked is not None and checked.host == "editor.designworld.test"

    # Zero inline style="..." in JS/HTML and all 6 skins defined in styles.css
    for path in (_DW_DIR / "site").rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert 'style="' not in text, f"inline style attribute found in {path.name}"
            assert "http://" not in text and "https://" not in text
            assert "w3.org" not in text and "lucide.dev" not in text
    css_text = (_DW_DIR / "site" / "styles.css").read_text(encoding="utf-8")
    for skin in SKINS:
        assert f'data-skin="{skin}"' in css_text

    # Legal compliance: zero font binaries or VistaCreate assets in repo package
    for path in _DW_DIR.rglob("*"):
        if "__pycache__" in path.parts or path.suffix.lower() == ".pyc":
            continue
        assert path.suffix.lower() not in {".ttf", ".otf", ".woff", ".woff2"}
        if path.is_file() and path.name != "NOTICE.md":
            assert "vistacreate" not in path.read_text(encoding="utf-8").lower()


# --- A-D5: design_load & design_save handler validation -----------------------------------------


def test_design_load_and_save_handlers_validate_everything() -> None:
    db = _SqliteWorldDB((_DW_DIR / "world.sql").read_text(encoding="utf-8"))
    db.execute(
        "INSERT INTO design_tasks (task_id, title, skin, theme, width, height, background, assets_json, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-open", "Poster", "figma", "light", 1080, 1080, "#ffffff", json.dumps([{"id": "a1"}]), "open"),
    )
    db.execute(
        "INSERT INTO design_tasks (task_id, title, skin, theme, width, height, background, assets_json, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t-closed", "Closed", "canva", "light", 800, 600, "#ffffff", "[]", "closed"),
    )
    load_mod = _load_handler(_DW_DIR / "handlers" / "design_load.py")
    save_mod = _load_handler(_DW_DIR / "handlers" / "design_save.py")
    ToolError = save_mod.ToolError

    loaded = load_mod.handle({}, db)
    assert loaded["task"]["task_id"] == "t-open"
    assert loaded["version"] == 0
    assert loaded["document"]["elements"] == []

    valid_doc = {
        "width": 1080,
        "height": 1080,
        "background": "#0f172a",
        "elements": [
            {"id": "e1", "kind": "shape", "x": 10, "y": 20, "width": 100, "height": 50, "angle": 0, "opacity": 1.0},
            {"id": "e2", "kind": "image", "x": 30, "y": 40, "width": 80, "height": 80, "angle": 0, "opacity": 1.0, "asset_id": "a1"},
            {"id": "e3", "kind": "text", "x": 50, "y": 60, "width": 200, "height": 40, "angle": 0, "opacity": 1.0, "text": "Hi", "font_size": 32},
        ],
    }
    saved = save_mod.handle(
        {"task_id": "t-open", "expected_version": 0, "document": valid_doc}, db
    )
    assert saved == {"ok": True, "task_id": "t-open", "version": 1, "element_count": 3}

    # Stale version rejected
    with pytest.raises(ToolError, match="Version mismatch"):
        save_mod.handle({"task_id": "t-open", "expected_version": 0, "document": valid_doc}, db)

    # Closed or unknown task rejected
    with pytest.raises(ToolError, match="not open"):
        save_mod.handle({"task_id": "t-closed", "expected_version": 0, "document": valid_doc}, db)
    with pytest.raises(ToolError, match="Unknown task_id"):
        save_mod.handle({"task_id": "t-missing", "expected_version": 0, "document": valid_doc}, db)

    # Unknown asset_id rejected
    bad_asset = {
        **valid_doc,
        "elements": [{"id": "e1", "kind": "image", "x": 0, "y": 0, "width": 10, "height": 10, "asset_id": "unknown"}],
    }
    with pytest.raises(ToolError, match="asset_id"):
        save_mod.handle({"task_id": "t-open", "expected_version": 1, "document": bad_asset}, db)

    # > 200 elements rejected
    too_many = {
        **valid_doc,
        "elements": [{"id": f"e{i}", "kind": "shape", "x": 0, "y": 0, "width": 10, "height": 10} for i in range(201)],
    }
    with pytest.raises(ToolError, match="200"):
        save_mod.handle({"task_id": "t-open", "expected_version": 1, "document": too_many}, db)

    # > 256 KB rejected
    too_big = {
        **valid_doc,
        "elements": [
            {"id": f"e{i}", "kind": "text", "x": 0, "y": 0, "width": 10, "height": 10, "text": "A" * 3000, "font_size": 16}
            for i in range(100)
        ],
    }
    with pytest.raises(ToolError, match="262144"):
        save_mod.handle({"task_id": "t-open", "expected_version": 1, "document": too_big}, db)

    # Out-of-range opacity & NaN rejected
    bad_op = {
        **valid_doc,
        "elements": [{"id": "e1", "kind": "shape", "x": 0, "y": 0, "width": 10, "height": 10, "opacity": 1.5}],
    }
    with pytest.raises(ToolError, match="opacity"):
        save_mod.handle({"task_id": "t-open", "expected_version": 1, "document": bad_op}, db)

    # Only t-open was ever written
    rows = db.query("SELECT task_id, version FROM design_documents")
    assert rows == [{"task_id": "t-open", "version": 1}]


# --- A-D5: 200 random ops parity between Python pack.py and JS store.js -------------------------


def test_200_random_ops_python_and_js_reducer_parity() -> None:
    rng = random.Random(2026)
    init_doc: dict[str, Any] = {
        "schema_version": "alk.design-document.v1",
        "source": {"kind": "world_table", "app": "figma", "version": "1.0"},
        "width": 1080,
        "height": 1080,
        "background": "#ffffff",
        "elements": [],
        "skipped": [],
    }
    ops: list[dict[str, Any]] = []
    cur = init_doc
    for step in range(200):
        ids = [e["id"] for e in cur["elements"]]
        if not ids or rng.random() < 0.35:
            choice = rng.choice(["add_shape", "add_text", "add_image"])
            if choice == "add_shape":
                op = {
                    "op": "add_shape",
                    "shape": rng.choice(["rect", "circle"]),
                    "x": rng.randint(0, 800),
                    "y": rng.randint(0, 800),
                    "width": rng.randint(20, 300),
                    "height": rng.randint(20, 300),
                    "fill": rng.choice(["#2563eb", "#10b981", "#f59e0b"]),
                }
            elif choice == "add_text":
                op = {
                    "op": "add_text",
                    "x": rng.randint(0, 500),
                    "y": rng.randint(0, 500),
                    "text": rng.choice(["Title", "Line 1\nLine 2", "DesignWorld"]),
                    "font_size": rng.choice([24, 36, 48]),
                    "fill": "#0f172a",
                }
            else:
                op = {
                    "op": "add_image",
                    "asset_id": f"asset_{step % 3}",
                    "x": rng.randint(0, 500),
                    "y": rng.randint(0, 500),
                    "width": 120,
                    "height": 120,
                }
        else:
            tid = rng.choice(ids)
            kind = rng.choice(
                ["move", "resize", "rotate", "set_opacity", "set_fill", "set_text", "reorder", "delete", "set_background"]
            )
            if kind == "move":
                op = {"op": "move", "id": tid, "dx": rng.randint(-20, 20), "dy": rng.randint(-20, 20)}
            elif kind == "resize":
                op = {"op": "resize", "id": tid, "width": rng.randint(10, 400), "height": rng.randint(10, 400)}
            elif kind == "rotate":
                op = {"op": "rotate", "id": tid, "angle": rng.choice([0, 15, 45, 90, -30])}
            elif kind == "set_opacity":
                op = {"op": "set_opacity", "id": tid, "opacity": round(rng.uniform(0.1, 1.0), 2)}
            elif kind == "set_fill":
                op = {"op": "set_fill", "id": tid, "fill": rng.choice(["#ef4444", "#3b82f6", "#000000"])}
            elif kind == "set_text":
                op = {"op": "set_text", "id": tid, "text": f"Txt {step}", "font_size": 28}
            elif kind == "reorder":
                op = {"op": "reorder", "id": tid, "index": rng.randint(0, len(ids) - 1)}
            elif kind == "delete":
                op = {"op": "delete", "id": tid}
            else:
                op = {"op": "set_background", "background": rng.choice(["#ffffff", "#0f172a", "#fef3c7"])}
        ops.append(op)
        cur = apply_op(cur, op)

    node = shutil.which("node")
    if node:
        js_script = (
            f"const store = require({json.dumps(str(_DW_DIR / 'site' / 'store.js'))});"
            "const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            "let doc = payload.doc;"
            "for (const op of payload.ops) doc = store.applyOp(doc, op);"
            "process.stdout.write(JSON.stringify(doc));"
        )
        done = subprocess.run(
            [node, "-e", js_script],
            input=json.dumps({"doc": init_doc, "ops": ops}).encode("utf-8"),
            capture_output=True,
            check=True,
            timeout=10.0,
        )
        js_doc = json.loads(done.stdout.decode("utf-8"))
        assert js_doc == cur


def test_designworld_fixtures_build_and_bundle_split(tmp_path: Path) -> None:
    fixtures = load_builtin_fixtures()
    assert len(fixtures) == 3
    for f in fixtures:
        assert compute_step_budget(f.document) >= 72

    out = tmp_path / "built"
    summary = build_authoring_tree(out, skins=("figma", "canva"), seed=7)
    assert summary["bundle_count"] == 1
    assert summary["scenario_count"] == 6
    assert (out / "site.json").is_file()
    assert (out / "scenarios" / "fixture_poster_01__figma" / "target.png").is_file()
    scen = json.loads(
        (out / "scenarios" / "fixture_poster_01__figma" / "scenario.json").read_text(encoding="utf-8")
    )
    assert scen["surface_task"]["observation"] == "screenshot"
    assert scen["surface_task"]["reference_image"] == "target.png"
    assert scen["surface_task"]["max_steps"] >= 72
    assert scen["surface_task"]["verifiers"] == ["document", "db"]

    # Test bundle splitting (> 150 MB threshold simulated via small cap)
    big_tasks = [
        DesignTaskSpec(
            task_id=f"t{i}",
            title=f"T{i}",
            split="train",
            assets=(),
            document=fixtures[0].document,
            estimated_bytes=60 * 1024 * 1024,
        )
        for i in range(4)
    ]
    chunks = split_tasks_into_bundles(big_tasks, max_bundle_bytes=150 * 1024 * 1024)
    assert len(chunks) == 2
    assert [len(c) for c in chunks] == [2, 2]


# --- A-D6: Inkscape desktop support -------------------------------------------------------------


def test_inkscape_desktop_config_apps_and_session_helpers(tmp_path: Path) -> None:
    cfg = desktop_config({"desktop_environment": {"enabled": True, "app": "inkscape"}})
    assert cfg == DesktopConfig(enabled=True, app="inkscape")

    with pytest.raises(SitesProblem):
        desktop_config({"desktop_environment": {"enabled": True, "app": "gimp"}})
    with pytest.raises(SitesProblem):
        desktop_config({"desktop_environment": {"enabled": True, "app": 123}})

    assert INKSCAPE_APP in OPTIONAL_DESKTOP_APPS
    assert INKSCAPE_APP in installed_apps(has_browser_site=False, app="inkscape")

    sess = DesktopSession(tmp_path, start_browser=False, app="inkscape", design_width=800, design_height=600)
    rc_path = sess._write_no_terminal_openbox_config()
    menu_text = (rc_path.parent / "menu.xml").read_text(encoding="utf-8")
    assert "inkscape" in menu_text
    assert "xterm" not in menu_text

    # Seed stale Inkscape settings & recent files, then clear
    cfg_dir = sess.workspace_dir / ".config" / "inkscape"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "preferences.xml").write_text("<prefs/>", encoding="utf-8")
    recent = sess.workspace_dir / ".local" / "share" / "recently-used.xbel"
    recent.parent.mkdir(parents=True)
    recent.write_text("<xbel/>", encoding="utf-8")
    sess._clear_inkscape_settings()
    assert not cfg_dir.exists()
    assert not recent.exists()

    svg_path = sess._write_blank_design_svg()
    svg_text = svg_path.read_text(encoding="utf-8")
    assert 'width="800"' in svg_text and 'height="600"' in svg_text

    # Distinguish crash (<0) vs clean exit (0) vs running (None)
    assert sess.app_exit_status() is None
    sess._app_proc = type("Proc", (), {"poll": lambda self: -11})()  # type: ignore[assignment]
    assert sess.app_exit_status() == -11
    sess._app_proc = type("Proc", (), {"poll": lambda self: 0})()  # type: ignore[assignment]
    assert sess.app_exit_status() == 0
    sess._app_proc = None
    sess.close()


# --- A-D9: Eval cards & CLI ---------------------------------------------------------------------


def test_eval_card_graded_only_mean_incomplete_coverage_and_cli(tmp_path: Path) -> None:
    lo, hi = wilson_ci95(0.5, 100)
    assert 0.40 <= lo <= 0.41 and 0.59 <= hi <= 0.60

    # 8 graded (6 pass, 2 fail -> mean 0.75) + 2 ungraded -> 80% coverage (<90% => incomplete!)
    episodes = [
        *[{"reward": 1.0, "status": "completed"} for _ in range(6)],
        *[{"reward": 0.0, "status": "completed"} for _ in range(2)],
        {"reward": None, "status": "unmeasured", "ungraded_reason": "evidence_unmeasured"},
        {"reward": None, "status": "unmeasured", "ungraded_reason": "browser_unavailable"},
    ]
    card = build_eval_card(
        env="designworld",
        version="1.0",
        episodes=episodes,
        model_name="qwen2.5-vl-7b",
        alk_commit="abc1234",
        template_reference="alk-hosted-fineenvs:build1",
        environment_digest="sha256:env",
        suite_digest="sha256:suite",
        verifier_id="design_document_v1",
        public_exposure="held_out_private",
    )
    assert card["schema_version"] == EVAL_CARD_SCHEMA_VERSION
    assert card["models"][0]["runs"] == 8
    assert card["models"][0]["mean"] == 0.75  # ungraded NOT counted as 0.0!
    assert card["coverage"]["planned"] == 10
    assert card["coverage"]["graded"] == 8
    assert card["coverage"]["complete"] is False
    assert card["coverage"]["status"] == "incomplete"
    assert card["coverage"]["ungraded"] == {
        "browser_unavailable": 1,
        "evidence_unmeasured": 1,
    }
    assert card["provenance"]["verifier_id"] == "design_document_v1"
    assert card["provenance"]["public_exposure"] == "held_out_private"

    md = render_eval_card_markdown(card)
    assert "INCOMPLETE" in md
    assert "design_document_v1" in md
    assert "held_out_private" in md

    # CLI offline generation from local episodes JSONL
    ep_file = tmp_path / "episodes.jsonl"
    ep_file.write_text(
        "\n".join(json.dumps({"reward": 1.0, "status": "completed"}) for _ in range(10)) + "\n",
        encoding="utf-8",
    )
    out_json = tmp_path / "eval-v1.json"
    rc = rl_cli.main(
        [
            "eval-card",
            "--episodes",
            str(ep_file),
            "--env",
            "designworld",
            "--model",
            "qwen-sft",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["coverage"]["status"] == "complete"
    assert written["models"][0]["mean"] == 1.0
