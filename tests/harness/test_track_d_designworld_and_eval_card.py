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
    DESKTOP_APPS,
    INKSCAPE_APP,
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
    assert len(fixtures) == 12
    for f in fixtures:
        assert compute_step_budget(f.document) >= 72

    out = tmp_path / "built"
    summary = build_authoring_tree(out, skins=("figma", "canva"), seed=7)
    assert summary["bundle_count"] == 1
    assert summary["scenario_count"] == 24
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

    assert INKSCAPE_APP in DESKTOP_APPS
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


def test_p1_15_eval_card_never_turns_null_reward_passed_false_into_zero() -> None:
    """P1-15: exact Opus repro — {reward: null, passed: false} is ungraded; 0 graded -> mean=None."""
    from fi.alk.harness.eval_card import summarize_episodes

    rows = [
        {"reward": 1.0},
        {"reward": 0.0},
        {"reward": None, "passed": False},
    ]
    model_row, cov = summarize_episodes(rows, model_name="m1")
    assert model_row["runs"] == 2
    assert model_row["mean"] == 0.5
    assert cov["planned"] == 3
    assert cov["graded"] == 2
    assert cov["ungraded"] == {"ungraded": 1}

    # Explicit grading_status="graded" allows boolean passed fallback; ungraded/absent does not.
    row_g, cov_g = summarize_episodes(
        [
            {"grading_status": "graded", "passed": True},
            {"grading_status": "graded", "passed": False},
            {"passed": False},  # missing grading_status and reward -> ungraded!
        ]
    )
    assert row_g["runs"] == 2
    assert row_g["mean"] == 0.5
    assert cov_g["graded"] == 2

    # 0 graded trials -> mean is None (NEVER 0.0) and markdown renders N/A cleanly!
    empty_card = build_eval_card(
        env="designworld",
        episodes=[{"reward": None, "passed": False, "ungraded_reason": "unavailable"}],
        model_name="m-zero",
    )
    assert empty_card["models"][0]["runs"] == 0
    assert empty_card["models"][0]["mean"] is None
    assert empty_card["models"][0]["ci95"] is None
    md_empty = render_eval_card_markdown(empty_card)
    assert "N/A" in md_empty

    eval_zero_card = build_eval_card(
        env="designworld",
        evaluation={"planned": 5, "graded": 0, "ungraded": {"unavailable": 5}},
        model_name="m-eval-zero",
    )
    assert eval_zero_card["models"][0]["mean"] is None
    assert eval_zero_card["models"][0]["ci95"] is None


def test_p1_13_hosted_designworld_exact_change_layers_and_solution_unwrap(tmp_path: Path) -> None:
    """P1-13: hosted exact_change_check, set_document_layers(elements), and tuple solution unwrap."""
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _extract_hosted_reference_document
    from fi.alk.harness.visual_evidence import VisualRecorder

    # (a) VisualRecorder with exact_change_check=True detects 1px nudge AND works past max_frames cap!
    from PIL import Image
    import io

    def _png_with_pixel(px_x: int) -> bytes:
        img = Image.new("RGB", (64, 64), (255, 255, 255))
        img.putpixel((px_x, 10), (0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    rec = VisualRecorder(
        tmp_path / "vis",
        surface="browser",
        exact_change_check=True,
        max_frames=2,  # forces frame cap after 2 distinct frames (P2-D4!)
    )
    p0, p1, p2, p3 = _png_with_pixel(10), _png_with_pixel(11), _png_with_pixel(12), _png_with_pixel(13)
    e1 = rec.record_step(surface="browser", action="click", before_png=p0, after_png=p1)
    e2 = rec.record_step(surface="browser", action="click", before_png=p1, after_png=p2)
    e3 = rec.record_step(surface="browser", action="click", before_png=p2, after_png=p3)
    e4 = rec.record_step(surface="browser", action="click", before_png=p3, after_png=p3)
    assert e1["changed"] is True
    assert e2["changed"] is True
    assert e3["changed"] is True  # past max_frames cap, STILL True (never None)!
    assert e4["changed"] is False

    # (b) set_document_layers receives list of elements (not whole document dict!).
    layers = [{"id": "e1", "kind": "shape", "x": 10, "y": 20}]
    rec.set_document_layers(layers)
    timeline = json.loads(rec.timeline_path.read_text(encoding="utf-8"))
    assert timeline["document_layers"] == layers

    # (c) _extract_hosted_reference_document unwraps BOTH Mapping and _CompiledScenario tuple solution!
    ref_doc = {"schema_version": "alk.design-document.v1", "width": 1080, "height": 1080, "elements": []}
    step_obj = SimpleNamespace(tool="design_save", arguments={"document": ref_doc})
    sc_tuple = SimpleNamespace(solution=(step_obj,))
    sc_dict_tuple = SimpleNamespace(solution=({"tool": "design_save", "arguments": {"document": ref_doc}},))
    sc_mapping = SimpleNamespace(solution={"document": ref_doc})
    assert _extract_hosted_reference_document(sc_tuple) == ref_doc
    assert _extract_hosted_reference_document(sc_dict_tuple) == ref_doc
    assert _extract_hosted_reference_document(sc_mapping) == ref_doc


def test_p1_14_inkscape_launch_failure_unavailable_and_banner_canvas_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-14: missing/failed Inkscape raises WorldUnavailable (no blank SVG left); 1280x720 forwarded."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.browser_environment import desktop_config
    from fi.alk.harness.desktop_door import DesktopSession
    from fi.alk.harness.hosted_scheduler import apply_surface_task_setup
    from fi.alk.harness.scenario import SurfaceTask
    from fi.alk.harness.world.errors import WorldUnavailable

    # 1. Missing inkscape binary raises WorldUnavailable and leaves NO blank design.svg behind!
    sess = DesktopSession(
        tmp_path / "desk_missing",
        app="inkscape",
        start_browser=False,
        design_width=1280,
        design_height=720,
    )
    sess._display_num = 99
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    with pytest.raises(WorldUnavailable, match="inkscape"):
        sess._launch_inkscape_app()
    assert not (sess.workspace_dir / "design.svg").exists()

    # 2. Popen OSError raises WorldUnavailable and unlinks blank design.svg!
    sess_err = DesktopSession(
        tmp_path / "desk_err",
        app="inkscape",
        start_browser=False,
        design_width=1280,
        design_height=720,
    )
    sess_err._display_num = 99
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/inkscape" if cmd == "inkscape" else None)

    def _boom_popen(*_a: Any, **_kw: Any) -> Any:
        raise OSError("exec format error")

    monkeypatch.setattr(subprocess, "Popen", _boom_popen)
    with pytest.raises(WorldUnavailable, match="failed to launch"):
        sess_err._launch_inkscape_app()
    assert not (sess_err.workspace_dir / "design.svg").exists()

    # 3. DesktopConfig parses design_width/design_height (1280x720) and apply_surface_task_setup forwards it!
    dcfg = desktop_config(
        {
            "desktop_environment": {
                "enabled": True,
                "app": "inkscape",
                "design_width": 1280,
                "design_height": 720,
            }
        }
    )
    assert (dcfg.design_width, dcfg.design_height) == (1280, 720)

    launched_dims: list[tuple[int | None, int | None]] = []

    class _StubDesktop:
        app = "inkscape"
        design_width = 1080
        design_height = 1080
        browser_session = None
        browser = None

        def _launch_inkscape_app(self, *, width: int | None = None, height: int | None = None) -> None:
            launched_dims.append((width, height))

    banner_fixture = json.loads((_DW_DIR / "fixtures" / "fixture_banner_03.json").read_text(encoding="utf-8"))
    st_banner = SurfaceTask(
        category="core_workflow",
        document={
            "kind": "svg_file",
            "width": banner_fixture["document"]["width"],
            "height": banner_fixture["document"]["height"],
        },
        verifiers=["document"],
        verifier_specs=[{"name": "doc", "kind": "document"}],
    )
    stub_desk = _StubDesktop()
    asyncio.run(
        apply_surface_task_setup(
            SimpleNamespace(surface_task=st_banner),
            surface_desktop=stub_desk,
        )
    )
    assert (stub_desk.design_width, stub_desk.design_height) == (1280, 720)
    assert launched_dims == [(1280, 720)]


def test_p2_d1_js_python_reducer_edge_cases_and_p2_d6_generic_skin_labels() -> None:
    """P2-D1: 7 JS/Python reducer edge-case parity tests + P2-D6 generic non-trademarked skin labels."""
    init_doc: dict[str, Any] = {
        "schema_version": "alk.design-document.v1",
        "source": {"kind": "world_table", "app": "figma", "version": "1.0"},
        "width": 1080,
        "height": 1080,
        "background": "#ffffff",
        "elements": [],
        "skipped": [],
    }
    edge_ops: list[dict[str, Any]] = [
        {"op": "add_shape", "id": "s0", "width": 0, "height": 0, "opacity": None},
        {"op": "add_text", "id": "t0", "text": "Hi", "font_size": 0, "width": 0, "height": 0},
        {"op": "add_image", "id": "i0", "asset_id": "a1", "width": 0, "height": 0, "opacity": 0},
        {"op": "move", "id": "s0", "dx": None, "dy": None, "x": 50, "y": 60},
        {"op": "move", "id": "s0", "dx": 10, "dy": None},
        {"op": "set_opacity", "id": "s0", "opacity": None},
        {"op": "set_opacity", "id": "i0"},
        {"op": "reorder", "id": "i0"},  # missing index -> stays at current idx
        {"op": "reorder", "id": "t0", "index": None},
    ]
    py_doc = init_doc
    for op in edge_ops:
        py_doc = apply_op(py_doc, op)
    by_id = {e["id"]: e for e in py_doc["elements"]}
    assert by_id["s0"]["width"] == 1.0 and by_id["s0"]["height"] == 1.0
    assert by_id["s0"]["x"] == 60.0 and by_id["s0"]["y"] == 60.0
    assert by_id["s0"]["opacity"] == 1.0
    assert by_id["t0"]["font_size"] == 6.0 and by_id["t0"]["width"] == 1.0 and by_id["t0"]["height"] == 1.0
    assert by_id["i0"]["width"] == 1.0 and by_id["i0"]["height"] == 1.0 and by_id["i0"]["opacity"] == 1.0
    assert [e["id"] for e in py_doc["elements"]] == ["s0", "t0", "i0"]

    # Non-finite / NaN string values MUST raise in Python AND in JS!
    for bad_op in (
        {"op": "add_shape", "width": "abc"},
        {"op": "move", "id": "s0", "dx": "not-a-number"},
        {"op": "set_opacity", "id": "s0", "opacity": "NaN"},
    ):
        with pytest.raises(ValueError):
            apply_op(py_doc, bad_op)

    node = shutil.which("node")
    if node:
        js_script = (
            f"const store = require({json.dumps(str(_DW_DIR / 'site' / 'store.js'))});"
            "const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
            "let doc = payload.doc;"
            "for (const op of payload.ops) doc = store.applyOp(doc, op);"
            "let badRejected = 0;"
            "for (const bad of payload.badOps) { try { store.applyOp(doc, bad); } catch (e) { badRejected += 1; } }"
            "process.stdout.write(JSON.stringify({doc, badRejected}));"
        )
        done = subprocess.run(
            [node, "-e", js_script],
            input=json.dumps(
                {
                    "doc": init_doc,
                    "ops": edge_ops,
                    "badOps": [
                        {"op": "add_shape", "width": "abc"},
                        {"op": "move", "id": "s0", "dx": "not-a-number"},
                        {"op": "set_opacity", "id": "s0", "opacity": "NaN"},
                    ],
                }
            ).encode("utf-8"),
            capture_output=True,
            check=True,
            timeout=10.0,
        )
        js_out = json.loads(done.stdout.decode("utf-8"))
        assert js_out["doc"] == py_doc
        assert js_out["badRejected"] == 3

    # P2-D6: Trademarked skin display names absent from app.js SKIN_LABELS.
    app_js = (_DW_DIR / "site" / "app.js").read_text(encoding="utf-8")
    for trademark in ('"Figma"', '"Canva"', '"PowerPoint"', '"Sketch"', '"Illustrator"'):
        assert trademark not in app_js
