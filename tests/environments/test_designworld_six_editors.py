"""C8 DesignWorld tests: 6 distinct replica editors, 12 Apache-2.0 templates, OFL-1.1 font manifest, 72x document_verifier (v1+v3), and legal/CSP hygiene."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from fi.alk.environments.designworld.build import build_authoring_tree
from fi.alk.environments.designworld.pack import (
    DESIGN_DOCUMENT_SCHEMA,
    FILE_DIALOG_OS,
    LAYOUT_MODES,
    OFL_FONT_FAMILIES,
    OFL_FONTS_RUNTIME_DIR,
    SKIN_BEHAVIOR_FLAGS,
    SKIN_LABELS,
    SKINS,
    THEMES,
    compute_step_budget,
    load_builtin_fixtures,
    load_font_manifest,
)
from fi.alk.harness.run.document_verifier import verify_document
from fi.alk.harness.surface_artifacts import ArtifactFile, SurfaceArtifacts

_DW_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "environments"
    / "designworld"
)
_SITE_DIR = _DW_DIR / "site"
_EDITORS_DIR = _SITE_DIR / "editors"

_EXPECTED_SKINS = ("figma", "canva", "photoshop", "powerpoint", "slides", "inkscape")
_EXPECTED_NEUTRAL_LABELS = {
    "figma": "Studio layout",
    "canva": "Template layout",
    "photoshop": "Pixel layout",
    "powerpoint": "Deck layout",
    "slides": "Web deck layout",
    "inkscape": "Vector layout",
}
_EXPECTED_BEHAVIOR_FLAGS = {
    "figma": {
        "frameLabel": "Frame 1",
        "fitPadding": 56,
        "rotateHandle": False,
        "alwaysShowSize": True,
        "floatingToolbar": False,
        "fill": "#d9d9d9",
    },
    "canva": {
        "frameLabel": "",
        "fitPadding": 48,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": True,
        "fill": "#c1c1c1",
    },
    "photoshop": {
        "frameLabel": "",
        "fitPadding": 36,
        "rotateHandle": False,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#5b8def",
    },
    "slides": {
        "frameLabel": "",
        "fitPadding": 32,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#9aa0a6",
    },
    "powerpoint": {
        "frameLabel": "",
        "fitPadding": 32,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#4472c4",
    },
    "inkscape": {
        "frameLabel": "",
        "fitPadding": 40,
        "rotateHandle": False,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#c3c3c3",
    },
}
_TRADEMARK_UI_STRINGS = (
    "Figma",
    "Canva",
    "Photoshop",
    "PowerPoint",
    "Google Slides",
    "Inkscape",
    "Sketch",
    "Illustrator",
)


def _seal_document_artifacts(out_dir: Path, doc: dict[str, Any]) -> SurfaceArtifacts:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    (out_dir / "document.json").write_bytes(raw)
    return SurfaceArtifacts(
        document=doc,
        files=(
            ArtifactFile(
                role="document",
                path="document.json",
                media_type="application/json",
                sha256=hashlib.sha256(raw).hexdigest(),
                size=len(raw),
            ),
        ),
        root=out_dir,
        problem="",
    )


def test_six_skins_exact_behavior_flags_and_neutral_ui_labels() -> None:
    assert SKINS == _EXPECTED_SKINS
    assert "sketch" not in SKINS
    assert "illustrator" not in SKINS
    assert SKIN_LABELS == _EXPECTED_NEUTRAL_LABELS
    assert SKIN_BEHAVIOR_FLAGS == _EXPECTED_BEHAVIOR_FLAGS

    # No third-party product names in neutral UI labels
    for label in SKIN_LABELS.values():
        for brand in _TRADEMARK_UI_STRINGS:
            assert brand.lower() not in label.lower()

    # Validate site/skins.js exports the exact same table and labels
    node = shutil.which("node")
    if node:
        script = (
            f"const s = require({json.dumps(str(_SITE_DIR / 'skins.js'))});"
            "const flags = {};"
            "for (const [k, v] of Object.entries(s.SKINS)) {"
            "  flags[k] = { frameLabel: v.frameLabel, fitPadding: v.fitPadding,"
            "    rotateHandle: v.rotateHandle, alwaysShowSize: v.alwaysShowSize,"
            "    floatingToolbar: v.floatingToolbar, fill: v.fill };"
            "}"
            "process.stdout.write(JSON.stringify({ labels: s.SKIN_LABELS, flags }));"
        )
        res = subprocess.run([node, "-e", script], capture_output=True, check=True, timeout=10.0)
        js_data = json.loads(res.stdout.decode("utf-8"))
        assert js_data["labels"] == _EXPECTED_NEUTRAL_LABELS
        assert js_data["flags"] == _EXPECTED_BEHAVIOR_FLAGS

    # Confirm index.html loads core + all 6 editor modules
    index_html = (_SITE_DIR / "index.html").read_text(encoding="utf-8")
    for script_path in (
        "/store.js",
        "/widgets.js",
        "/commands.js",
        "/stage.js",
        "/panels.js",
        "/skins.js",
        "/app.js",
        "/editors/figma.js",
        "/editors/canva.js",
        "/editors/photoshop.js",
        "/editors/powerpoint.js",
        "/editors/slides.js",
        "/editors/inkscape.js",
    ):
        assert f'src="{script_path}"' in index_html

    # Confirm styles.css styles all 6 skins and layout mirroring
    styles_css = (_SITE_DIR / "styles.css").read_text(encoding="utf-8")
    for skin in _EXPECTED_SKINS:
        assert f'data-skin="{skin}"' in styles_css
    assert 'data-layout="swap"' in styles_css
    assert 'data-theme="dark"' in styles_css


def test_all_js_modules_pass_syntax_check_and_editor_unique_interactions() -> None:
    core_files = [
        _SITE_DIR / name
        for name in ("store.js", "widgets.js", "commands.js", "stage.js", "panels.js", "skins.js", "app.js")
    ]
    editor_files = [_EDITORS_DIR / f"{skin}.js" for skin in _EXPECTED_SKINS]
    for path in core_files + editor_files:
        assert path.is_file(), f"Missing JS module: {path}"

    # Structural assertions for each editor's distinct interaction model
    figma_src = (_EDITORS_DIR / "figma.js").read_text(encoding="utf-8")
    assert "beside: SIDE" in figma_src
    assert '"Hex", "RGB", "HSL", "HSB"' in figma_src
    assert "dropList" in figma_src and "flip-up" in figma_src

    canva_src = (_EDITORS_DIR / "canva.js").read_text(encoding="utf-8")
    assert "CANVA_PALETTE" in canva_src
    assert "pxToThousandthsEm" in canva_src
    assert "floatingContextBar" in canva_src
    assert 'createElement("span")' in canva_src

    photoshop_src = (_EDITORS_DIR / "photoshop.js").read_text(encoding="utf-8")
    assert "rgbToLab" in photoshop_src and "labToRgb" in photoshop_src
    assert "rgbToCmyk" in photoshop_src and "cmykToRgb" in photoshop_src
    assert "Add to Swatches" in photoshop_src
    assert 'ev.key === "Enter"' in photoshop_src

    powerpoint_src = (_EDITORS_DIR / "powerpoint.js").read_text(encoding="utf-8")
    assert "Theme Colors" in powerpoint_src and "Standard Colors" in powerpoint_src
    assert "Recent Colors" in powerpoint_src and "More Colors..." in powerpoint_src
    assert "Shape Options" in powerpoint_src and "Text Options" in powerpoint_src
    assert "Fill & Line" in powerpoint_src and "Size & Properties" in powerpoint_src
    assert "commandSearch" in powerpoint_src

    slides_src = (_EDITORS_DIR / "slides.js").read_text(encoding="utf-8")
    assert "menuBar" in slides_src and "menuSearch" in slides_src
    assert "CUSTOM" in slides_src and "customColorDialog" in slides_src
    assert "My fonts" in slides_src and "Alphabetical" in slides_src
    assert "Size & Rotation" in slides_src and "Adjustments" in slides_src

    inkscape_src = (_EDITORS_DIR / "inkscape.js").read_text(encoding="utf-8")
    assert "dock" in inkscape_src and "ik-docktab-x" in inkscape_src
    assert "Apply" in inkscape_src and "Export" in inkscape_src
    assert "pending.font_family" in inkscape_src and 'applyBtn.addEventListener("click", commitApply)' in inkscape_src
    assert "CMYK" in inkscape_src and "RGBA:" in inkscape_src
    assert "PALETTES" in inkscape_src and "Tango" in inkscape_src and "Gray" in inkscape_src

    # Syntax check via node --check and live functional verification in Node
    node = shutil.which("node")
    if node:
        for path in core_files + editor_files:
            subprocess.run([node, "--check", str(path)], capture_output=True, check=True, timeout=10.0)

        # Functional test of color math, Canva 28-swatch + CSS name + milli-em, Photoshop Lab/CMYK roundtrip,
        # PowerPoint themeVariants, Inkscape CMYK channels + GPL palettes
        probe = f"""
        const assert = require('assert');
        const fg = require({json.dumps(str(_EDITORS_DIR / 'figma.js'))});
        const cv = require({json.dumps(str(_EDITORS_DIR / 'canva.js'))});
        const ps = require({json.dumps(str(_EDITORS_DIR / 'photoshop.js'))});
        const pp = require({json.dumps(str(_EDITORS_DIR / 'powerpoint.js'))});
        const sl = require({json.dumps(str(_EDITORS_DIR / 'slides.js'))});
        const ik = require({json.dumps(str(_EDITORS_DIR / 'inkscape.js'))});

        // Figma Hex/RGB/HSL/HSB roundtrip
        assert.deepStrictEqual(fg.MODELS, ['Hex', 'RGB', 'HSL', 'HSB']);
        const hslVals = fg.hexToModelValues('HSL', '#3b82f6');
        const backHex = fg.convertModelToHex('HSL', hslVals);
        assert.ok(/^#[0-9a-f]{{6}}$/.test(backHex));

        // Canva 28-swatch palette, colour search, thousandths-of-em
        assert.strictEqual(cv.CANVA_PALETTE.length, 28);
        assert.strictEqual(cv.parseColor('#00c4cc'), '#00c4cc');
        assert.strictEqual(cv.parseColor('blue'), '#0000ff');
        assert.strictEqual(cv.pxToThousandthsEm(3.2, 32), 100);
        assert.strictEqual(cv.thousandthsEmToPx(100, 32), 3.2);

        // Photoshop CIE Lab (D65) & CMYK round-tripping
        const lab = ps.rgbToLab(91, 141, 239);
        const rgbLab = ps.labToRgb(lab[0], lab[1], lab[2]);
        assert.ok(Math.abs(rgbLab[0] - 91) <= 1 && Math.abs(rgbLab[1] - 141) <= 1 && Math.abs(rgbLab[2] - 239) <= 1);
        const cmyk = ps.rgbToCmyk(91, 141, 239);
        const rgbCmyk = ps.cmykToRgb(cmyk[0], cmyk[1], cmyk[2], cmyk[3]);
        assert.ok(Math.abs(rgbCmyk[0] - 91) <= 1 && Math.abs(rgbCmyk[1] - 141) <= 1 && Math.abs(rgbCmyk[2] - 239) <= 1);

        // PowerPoint gallery theme tints/shades
        assert.strictEqual(pp.THEME_COLORS.length, 10);
        assert.strictEqual(pp.STANDARD_COLORS.length, 10);
        assert.strictEqual(pp.themeVariants('#156082').length, 5);

        // Slides 10 theme + 80 palette swatches
        assert.strictEqual(sl.THEME_COLORS.length, 10);
        assert.strictEqual(sl.PALETTE_COLORS.length, 80);

        // Inkscape CMYK channel roundtrip + GPL palettes
        assert.deepStrictEqual(ik.COLOR_MODES, ['RGB', 'HSL', 'HSV', 'CMYK']);
        const cmykCh = ik.rgbToChannels('CMYK', '#1d4ed8').map(c => c[1]);
        const ikHex = ik.channelsToHex('CMYK', cmykCh);
        assert.strictEqual(ikHex, '#1d4ed8');
        assert.ok(ik.PALETTES['Vector default'].length >= 60);
        assert.ok(ik.PALETTES['Tango'].length >= 20);
        assert.strictEqual(ik.PALETTES['Gray'].length, 21);
        """
        subprocess.run([node, "-e", probe], capture_output=True, check=True, timeout=10.0)


def test_ofl_font_manifest_and_12_apache2_templates_9_train_3_test() -> None:
    assert OFL_FONT_FAMILIES == ("Inter", "Source Serif 4", "JetBrains Mono", "Noto Sans")
    assert OFL_FONTS_RUNTIME_DIR == "/opt/designworld-fonts"

    manifest = load_font_manifest()
    site_manifest = json.loads((_SITE_DIR / "fonts.json").read_text(encoding="utf-8"))
    assert manifest == site_manifest
    assert manifest["license"] == "OFL-1.1"
    assert manifest["runtime_dir"] == "/opt/designworld-fonts"
    assert manifest["bundled_binaries"] is False
    assert tuple(f["family"] for f in manifest["families"]) == OFL_FONT_FAMILIES
    for fam in manifest["families"]:
        assert fam["license"] == "OFL-1.1"

    fixtures = load_builtin_fixtures()
    assert len(fixtures) == 12
    train_count = sum(1 for fx in fixtures if fx.split == "train")
    test_count = sum(1 for fx in fixtures if fx.split == "test")
    assert train_count == 9
    assert test_count == 3

    seen_fonts: set[str] = set()
    for fx_path in sorted((_DW_DIR / "fixtures").glob("*.json")):
        raw = json.loads(fx_path.read_text(encoding="utf-8"))
        assert raw.get("license") == "Apache-2.0", f"{fx_path.name} missing Apache-2.0 license"
        doc = raw["document"]
        assert doc["schema_version"] == DESIGN_DOCUMENT_SCHEMA
        assert doc["width"] > 0 and doc["height"] > 0
        assert len(doc["elements"]) >= 4
        assert compute_step_budget(doc) >= 72
        for el in doc["elements"]:
            if el["kind"] == "text":
                assert el["font_family"] in OFL_FONT_FAMILIES, (
                    f"{fx_path.name} element {el['id']} uses non-OFL font {el['font_family']!r}"
                )
                seen_fonts.add(el["font_family"])
    # All 4 OFL-1.1 font families are exercised across the 12 templates
    assert seen_fonts == set(OFL_FONT_FAMILIES)


def test_all_72_editor_template_combinations_seal_and_score_perfect_v1_and_v3(
    tmp_path: Path,
) -> None:
    built = tmp_path / "dw_all_72"
    summary = build_authoring_tree(built, skins=SKINS, seed=42)
    assert summary["bundle_count"] == 1
    assert summary["scenario_count"] == 72
    assert (built / "fonts.json").is_file()
    assert (built / "site" / "editors" / "photoshop.js").is_file()
    assert (built / "site" / "editors" / "inkscape.js").is_file()

    scenarios_dir = built / "scenarios"
    scenario_dirs = sorted(p for p in scenarios_dir.iterdir() if p.is_dir())
    assert len(scenario_dirs) == 72

    seen_skins: set[str] = set()
    seen_themes: set[str] = set()
    seen_layouts: set[str] = set()
    seen_os: set[str] = set()

    for idx, sdir in enumerate(scenario_dirs):
        scen = json.loads((sdir / "scenario.json").read_text(encoding="utf-8"))
        assert (sdir / "target.png").is_file()
        parsed_url = urlparse(scen["surface_task"]["start_url"])
        qs = parse_qs(parsed_url.query)
        skin = qs["skin"][0]
        theme = qs["theme"][0]
        layout = qs["layout"][0]
        dialog_os = qs["os"][0]
        assert skin in SKINS
        assert theme in THEMES
        assert layout in LAYOUT_MODES
        assert dialog_os in FILE_DIALOG_OS
        seen_skins.add(skin)
        seen_themes.add(theme)
        seen_layouts.add(layout)
        seen_os.add(dialog_os)

        ref_doc = scen["solution"][0]["arguments"]["document"]
        assert ref_doc["source"]["app"] == skin
        artifacts = _seal_document_artifacts(tmp_path / "sealed" / f"case_{idx:03d}", ref_doc)

        for ver in ("v1", "v3"):
            verdict = verify_document({"reward_version": ver}, artifacts, ref_doc)
            assert verdict.measured is True, f"{sdir.name} ({ver}) unmeasured: {verdict.reason}"
            assert verdict.passed is True, f"{sdir.name} ({ver}) failed: {verdict.reason}"
            assert verdict.score == pytest.approx(1.0, abs=1e-4), (
                f"{sdir.name} ({ver}) score={verdict.score}"
            )
            assert verdict.breakdown["editor"] == skin
            assert verdict.breakdown["reward_version"] == ver

    assert seen_skins == set(SKINS)
    assert seen_themes == set(THEMES)
    assert seen_layouts == set(LAYOUT_MODES)
    assert seen_os == set(FILE_DIALOG_OS)


def test_designworld_legal_and_csp_hygiene() -> None:
    forbidden_re = re.compile(r"vistacreate|canvasvae|cdla", re.IGNORECASE)
    font_binary_exts = {".ttf", ".otf", ".woff", ".woff2"}

    for path in _DW_DIR.rglob("*"):
        if "__pycache__" in path.parts or path.suffix.lower() == ".pyc":
            continue
        assert path.suffix.lower() not in font_binary_exts, f"Forbidden font binary in git: {path}"
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if path.name != "NOTICE.md":
            assert not forbidden_re.search(text), f"Forbidden reference in {path.relative_to(_DW_DIR)}"

    # Strict CSP hygiene across all files under site/
    for path in _SITE_DIR.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert 'style="' not in text, f"Inline style attribute in {path.relative_to(_SITE_DIR)}"
        assert "http://" not in text and "https://" not in text, (
            f"External URL in {path.relative_to(_SITE_DIR)}"
        )
        assert "w3.org" not in text and "lucide.dev" not in text
