"""Deterministic synthetic web UI screen generator with DOM ground-truth readback.

Generates four realistic screen archetypes (``dashboard``, ``settings``, ``checkout``, ``orders``)
with ``[data-gt]`` annotations, strictly disjoint CSS themes/layouts between ``train``/``validation``
and held-out ``test`` splits, offline Chromium rendering with ``DOM_GT_READBACK_JS`` overflow/bounds
rejection, and exact ground truth for:
* Structured UI field extraction (``document_fields.v1``, ``kind="fields"``)
* Interactive element localization (``layout_detection.v1``, ``kind="boxes"``)
* Action/button intent multiple-choice VQA (``mcq_vqa.v1``, ``kind="choice"``)
"""

from __future__ import annotations

import html as html_lib
import io
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from PIL import Image

from ...harness.corpora.layout import LAYOUT_LABELS, LAYOUT_POLICY
from ...harness.page_render import (
    DOM_GT_READBACK_JS,
    PageRenderError,
    RenderedPage,
    extract_dom_gt_readback,
    render_page,
)
from ..document.factory import _ensure_prompt_has_field_keys
from ..materialize import compose_framed_prompt
from ..spec import SynthSpec

ScreenType = Literal["dashboard", "settings", "checkout", "orders"]
SaasSkin = Literal[
    "cloud_console",
    "payments_dashboard",
    "issue_tracker",
    "crm",
    "metrics",
    "admin_console",
    "billing",
    "settings",
    "checkout",
    "analytics",
]
UITaskKind = Literal["fields", "layout", "mcq", "grounding", "table_qa"]
UIViewportPreset = Literal["default", "desktop", "desktop_1440", "mobile", "mobile_375"]

SCREEN_TYPES: tuple[ScreenType, ...] = ("dashboard", "settings", "checkout", "orders")
SAAS_SKINS: tuple[SaasSkin, ...] = (
    "cloud_console",
    "payments_dashboard",
    "issue_tracker",
    "crm",
    "metrics",
    "admin_console",
    "billing",
    "settings",
    "checkout",
    "analytics",
)
UI_TASK_TYPES: tuple[UITaskKind, ...] = ("fields", "layout", "mcq")
ALL_UI_TASK_TYPES: tuple[UITaskKind, ...] = ("fields", "layout", "mcq", "grounding", "table_qa")
UI_VIEWPORT_PRESETS: dict[str, tuple[int, int]] = {
    "default": (1280, 840),
    "desktop": (1440, 900),
    "desktop_1440": (1440, 900),
    "mobile": (375, 812),
    "mobile_375": (375, 812),
}


def normalize_viewport_preset(raw: str | None, *, default: UIViewportPreset = "desktop_1440") -> UIViewportPreset:
    """Normalize viewport preset aliases (e.g. ``desktop`` -> ``desktop_1440``, ``mobile`` -> ``mobile_375``)."""
    val = str(raw or "").strip().lower()
    if val in ("desktop", "desktop_1440", "1440x900"):
        return "desktop_1440"
    if val in ("mobile", "mobile_375", "375x812"):
        return "mobile_375"
    if val == "default":
        return "default"
    return default

TRAIN_UI_THEMES: tuple[str, ...] = ("saas_light", "warm_studio")
TEST_UI_THEMES: tuple[str, ...] = ("midnight_console", "editorial_split")

TRAIN_UI_MCQ_TEMPLATE_IDS: tuple[str, ...] = (
    "train_button_right_of",
    "train_button_primary_accent",
    "train_button_leftmost",
    "train_panel_slot",
    "train_nav_active",
)
TEST_UI_MCQ_TEMPLATE_IDS: tuple[str, ...] = (
    "test_button_left_of",
    "test_button_rightmost",
    "test_button_danger_style",
    "test_panel_neighbor",
    "test_nav_highlighted",
)
OVERLAY_UI_MCQ_TEMPLATE_IDS: tuple[str, ...] = (
    "modal_primary_action_mcq",
    "dropdown_active_option_mcq",
    "toast_message_action_mcq",
    "disabled_vs_enabled_control_mcq",
)

_EXTRA_BUTTON_DISTRACTORS: tuple[str, ...] = (
    "Archive View",
    "Duplicate Entry",
    "Schedule Sync",
    "Toggle Logs",
    "Share Snapshot",
    "Compare Runs",
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "from",
        "with",
        "that",
        "this",
        "what",
        "which",
        "into",
        "onto",
        "your",
        "its",
        "are",
        "was",
        "has",
        "per",
    }
)
_WORD_RE = re.compile(r"[a-z]+")

_SANS_STACK = (
    '"DejaVu Sans", "Noto Sans", "Liberation Sans", '
    '-apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif'
)
_SERIF_STACK = '"DejaVu Serif", "Noto Serif", Georgia, "Times New Roman", serif'
_MONO_STACK = '"DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono", Menlo, Consolas, monospace'

_OPTION_LETTERS: tuple[str, ...] = ("A", "B", "C", "D")


@dataclass(frozen=True)
class UITheme:
    """CSS visual theme and structural layout variant for synthetic web UI screens."""

    theme_id: str
    layout: Literal["sidebar_left", "topbar", "sidebar_right", "editorial_two_col"]
    page_bg: str
    surface_bg: str
    sidebar_bg: str
    sidebar_text: str
    text: str
    muted: str
    border: str
    accent: str
    accent_text: str
    secondary_bg: str
    secondary_text: str
    danger_bg: str
    danger_text: str
    badge_bg: str
    badge_text: str
    font_family: str
    mono_font_family: str
    radius_px: int


UI_THEMES: dict[str, UITheme] = {
    # --- Train / validation themes ---
    "saas_light": UITheme(
        theme_id="saas_light",
        layout="sidebar_left",
        page_bg="#f1f5f9",
        surface_bg="#ffffff",
        sidebar_bg="#0f172a",
        sidebar_text="#e2e8f0",
        text="#0f172a",
        muted="#475569",
        border="#cbd5e1",
        accent="#2563eb",
        accent_text="#ffffff",
        secondary_bg="#e2e8f0",
        secondary_text="#0f172a",
        danger_bg="#fee2e2",
        danger_text="#991b1b",
        badge_bg="#dbeafe",
        badge_text="#1e40af",
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        radius_px=8,
    ),
    "warm_studio": UITheme(
        theme_id="warm_studio",
        layout="topbar",
        page_bg="#f7f3eb",
        surface_bg="#fffdf9",
        sidebar_bg="#78350f",
        sidebar_text="#fef3c7",
        text="#292524",
        muted="#57534e",
        border="#d6cdc0",
        accent="#b45309",
        accent_text="#ffffff",
        secondary_bg="#ede6da",
        secondary_text="#292524",
        danger_bg="#fde8e8",
        danger_text="#9b1c1c",
        badge_bg="#fef3c7",
        badge_text="#92400e",
        font_family=_SANS_STACK,
        mono_font_family=_MONO_STACK,
        radius_px=10,
    ),
    # --- Held-out test themes (strictly disjoint CSS theme + layout) ---
    "midnight_console": UITheme(
        theme_id="midnight_console",
        layout="sidebar_right",
        page_bg="#0b1120",
        surface_bg="#162033",
        sidebar_bg="#020617",
        sidebar_text="#cbd5e1",
        text="#f8fafc",
        muted="#94a3b8",
        border="#334155",
        accent="#0ea5e9",
        accent_text="#082f49",
        secondary_bg="#1e293b",
        secondary_text="#e2e8f0",
        danger_bg="#450a0a",
        danger_text="#fecaca",
        badge_bg="#082f49",
        badge_text="#7dd3fc",
        font_family=_MONO_STACK,
        mono_font_family=_MONO_STACK,
        radius_px=4,
    ),
    "editorial_split": UITheme(
        theme_id="editorial_split",
        layout="editorial_two_col",
        page_bg="#f6f1e9",
        surface_bg="#ffffff",
        sidebar_bg="#1c1917",
        sidebar_text="#fafaf9",
        text="#1c1917",
        muted="#57534e",
        border="#a8a29e",
        accent="#1e3a5f",
        accent_text="#ffffff",
        secondary_bg="#e7e5e4",
        secondary_text="#1c1917",
        danger_bg="#fef2f2",
        danger_text="#991b1b",
        badge_bg="#e0e7ff",
        badge_text="#1e3a8a",
        font_family=_SERIF_STACK,
        mono_font_family=_MONO_STACK,
        radius_px=2,
    ),
}


@dataclass(frozen=True)
class UIActionSpec:
    """One interactive action button rendered on a synthetic UI screen."""

    key: str
    label: str
    intent: str
    style: Literal["primary", "secondary", "danger"] = "secondary"
    disabled: bool = False
    aria_disabled: bool = False


@dataclass(frozen=True)
class UIScreenSpec:
    """Complete deterministic specification for one synthetic web UI screen."""

    screen_type: ScreenType
    theme_id: str
    title: str
    subtitle: str
    brand: str
    fields: dict[str, Any]
    field_types: dict[str, str]
    actions: tuple[UIActionSpec, ...]
    html: str
    split: str = "train"
    skin: SaasSkin | None = None
    viewport_preset: UIViewportPreset = "default"
    overlays: tuple[str, ...] = ()
    table_cells: tuple[dict[str, Any], ...] = ()
    target_label: str | None = None
    target_controls: tuple[dict[str, Any], ...] = ()
    disabled_lookalike: bool = False


@dataclass(frozen=True)
class UITask:
    """One ground-truth task derived from a verified rendered UI screen."""

    task_kind: UITaskKind
    family: str
    prompt: str
    reference: Any
    kind: Literal["fields", "boxes", "choice", "bbox", "table"]
    verifier_id: Literal[
        "document_fields.v1",
        "layout_detection.v1",
        "mcq_vqa.v1",
        "bbox_grounding.v1",
        "table_qa.v1",
    ]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RenderedUIScreen:
    """Verified PNG + DOM readback + derived tasks for one synthetic UI screen."""

    screen: UIScreenSpec
    png: bytes
    image_width: int
    image_height: int
    readback: dict[str, Any]
    layout_regions: list[dict[str, Any]]
    tasks: tuple[UITask, ...]
    grounding: dict[str, Any] = field(default_factory=dict)


_BRANDS = ("Northstar Ops", "Meridian Cloud", "Vantage Ledger", "Helios Commerce", "Cinder Pay")
_CUSTOMERS = ("Avery Chen", "Jordan Patel", "Morgan Rivera", "Casey Brooks", "Taylor Kim")
_CITIES = ("Austin, TX", "Seattle, WA", "Boston, MA", "Denver, CO", "Chicago, IL")
_PLANS = ("Enterprise Annual", "Scale Monthly", "Growth Pro", "Team Standard")
_REGIONS = ("us-east-1", "eu-west-1", "ap-south-1", "us-west-2")
_TIMEZONES = ("UTC", "America/New_York", "Europe/London", "Asia/Tokyo")
_STATUSES = ("Active", "Pending Review", "Verified", "Processing")


def select_ui_theme_for_split(split: str, rng: random.Random) -> UITheme:
    """Select a deterministic UI CSS theme strictly disjoint between train/val and test."""
    norm = split.strip().lower()
    pool = TEST_UI_THEMES if norm == "test" else TRAIN_UI_THEMES
    return UI_THEMES[rng.choice(pool)]


def _esc(val: Any) -> str:
    return html_lib.escape(str(val), quote=True)


def _base_css(theme: UITheme) -> str:
    r = theme.radius_px
    is_right = theme.layout == "sidebar_right"
    is_top = theme.layout == "topbar"
    is_editorial = theme.layout == "editorial_two_col"
    flex_dir = "column" if is_top else ("row-reverse" if is_right else "row")
    sidebar_rule = (
        f"width: 100%; height: 48px; display: flex; align-items: center; justify-content: space-between; "
        f"padding: 0 22px; background: {theme.sidebar_bg}; color: {theme.sidebar_text}; box-sizing: border-box;"
        if is_top
        else (
            f"width: 196px; flex-shrink: 0; padding: 18px 16px; background: {theme.sidebar_bg}; "
            f"color: {theme.sidebar_text}; box-sizing: border-box; display: flex; flex-direction: column; gap: 10px;"
        )
    )
    grid_cols = "1fr 1fr" if is_editorial else "repeat(4, 1fr)"
    return f"""
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0; width: 100%; height: 100%;
      background: {theme.page_bg}; color: {theme.text};
      font-family: {theme.font_family}; font-size: 13px; line-height: 1.35;
      overflow: hidden;
    }}
    .shell {{
      display: flex; flex-direction: {flex_dir};
      width: 100%; height: 100%; max-height: 700px; overflow: hidden;
    }}
    .nav {{ {sidebar_rule} }}
    .nav-brand {{ font-weight: 700; font-size: 15px; display: flex; align-items: center; gap: 8px; }}
    .nav-items {{ display: flex; flex-direction: {"row" if is_top else "column"}; gap: {"16px" if is_top else "6px"}; font-size: 12px; opacity: 0.9; }}
    .nav-item {{ padding: 4px 8px; border-radius: {r}px; }}
    .nav-item.active {{ background: rgba(255,255,255,0.14); font-weight: 600; }}
    .main {{
      flex: 1; padding: 18px 24px; display: flex; flex-direction: column; gap: 14px;
      overflow: hidden;
    }}
    .header-row {{
      display: flex; justify-content: space-between; align-items: center; gap: 12px;
      border-bottom: 1px solid {theme.border}; padding-bottom: 10px;
    }}
    .title-block h1 {{ margin: 0; font-size: 20px; font-weight: 700; color: {theme.text}; }}
    .subtitle {{ margin-top: 2px; font-size: 12px; color: {theme.muted}; }}
    .badge {{
      display: inline-block; padding: 4px 10px; border-radius: {r}px;
      background: {theme.badge_bg}; color: {theme.badge_text};
      font-weight: 600; font-size: 12px;
    }}
    .kpi-grid {{ display: grid; grid-template-columns: {grid_cols}; gap: 12px; }}
    .card {{
      background: {theme.surface_bg}; border: 1px solid {theme.border};
      border-radius: {r}px; padding: 12px 14px;
    }}
    .card-label {{ font-size: 11px; color: {theme.muted}; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 4px; }}
    .card-value {{ font-size: 18px; font-weight: 700; font-family: {theme.mono_font_family}; color: {theme.text}; }}
    .two-col {{ display: grid; grid-template-columns: 1.35fr 1fr; gap: 14px; }}
    .form-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px 16px; }}
    .field-group {{ display: flex; flex-direction: column; gap: 4px; }}
    .field-label {{ font-size: 12px; font-weight: 600; color: {theme.muted}; }}
    .input-box {{
      padding: 7px 10px; border: 1px solid {theme.border}; border-radius: {r}px;
      background: {theme.page_bg}; color: {theme.text}; font-size: 13px;
      font-family: {theme.mono_font_family};
    }}
    table {{ width: 100%; border-collapse: collapse; background: {theme.surface_bg}; }}
    th, td {{
      text-align: left; padding: 7px 10px; border-bottom: 1px solid {theme.border};
      font-size: 12px;
    }}
    th {{ color: {theme.muted}; font-weight: 700; background: {theme.page_bg}; }}
    td.num {{ font-family: {theme.mono_font_family}; text-align: right; }}
    th.num {{ text-align: right; }}
    .actions-bar {{
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding-top: 4px;
    }}
    .btn {{
      display: inline-block; padding: 8px 14px; border-radius: {r}px;
      font-size: 12px; font-weight: 600; border: 1px solid {theme.border};
      cursor: pointer; line-height: 1.2;
    }}
    .btn-primary {{ background: {theme.accent}; color: {theme.accent_text}; border-color: {theme.accent}; }}
    .btn-secondary {{ background: {theme.secondary_bg}; color: {theme.secondary_text}; }}
    .btn-danger {{ background: {theme.danger_bg}; color: {theme.danger_text}; border-color: {theme.danger_text}; }}
    .avatar {{
      width: 34px; height: 34px; border-radius: 50%; display: inline-flex;
      align-items: center; justify-content: center; font-weight: 700; font-size: 12px;
      background: {theme.accent}; color: {theme.accent_text};
    }}
    """


def _render_nav(theme: UITheme, brand: str, active_tab: str) -> str:
    tabs = ("Dashboard", "Orders", "Checkout", "Settings")
    items = "".join(
        f'<div class="nav-item{" active" if t.lower() == active_tab else ""}" '
        f'data-gt="nav_tab_{idx}" data-gt-id="nav_tab_{idx}" data-gt-role="nav_item" '
        f'data-gt-type="{"nav_active" if t.lower() == active_tab else "nav_inactive"}">'
        f"{_esc(t)}</div>"
        for idx, t in enumerate(tabs)
    )
    initials = "".join(part[0] for part in brand.split()[:2]).upper()
    return (
        '<aside class="nav">'
        f'<div class="nav-brand">'
        f'<div class="avatar" data-gt="brand_logo" data-gt-id="brand_logo" data-gt-role="image" data-gt-type="image">{_esc(initials)}</div>'
        f'<span>{_esc(brand)}</span>'
        "</div>"
        f'<div class="nav-items">{items}</div>'
        "</aside>"
    )


def _randomize_actions(
    base_actions: Sequence[UIActionSpec],
    rng: random.Random,
) -> tuple[UIActionSpec, ...]:
    """Deterministically vary button display order and which non-danger button is primary."""
    items = list(base_actions)
    non_danger = [i for i, a in enumerate(items) if a.style != "danger"]
    if non_danger:
        primary_idx = rng.choice(non_danger)
        for i in non_danger:
            items[i] = replace(items[i], style="primary" if i == primary_idx else "secondary")
    rng.shuffle(items)
    return tuple(items)


def _render_actions_bar(actions: Sequence[UIActionSpec]) -> str:
    btns: list[str] = []
    for act in actions:
        cls = f"btn btn-{act.style}"
        if act.disabled or act.aria_disabled:
            cls += " btn-disabled-lookalike"
        if act.disabled:
            btns.append(
                f'<button type="button" class="{cls}" disabled '
                f'data-gt="{_esc(act.key)}" data-gt-id="{_esc(act.key)}" '
                f'data-gt-role="button" data-gt-type="text">{_esc(act.label)}</button>'
            )
        elif act.aria_disabled:
            btns.append(
                f'<button type="button" class="{cls}" aria-disabled="true" '
                f'data-gt="{_esc(act.key)}" data-gt-id="{_esc(act.key)}" '
                f'data-gt-role="button" data-gt-type="text">{_esc(act.label)}</button>'
            )
        else:
            btns.append(
                f'<div class="{cls}" role="button" data-gt="{_esc(act.key)}" '
                f'data-gt-id="{_esc(act.key)}" data-gt-role="button" data-gt-type="text">'
                f"{_esc(act.label)}</div>"
            )
    return f'<div class="actions-bar">{"".join(btns)}</div>'


def _build_dashboard(theme: UITheme, brand: str, rng: random.Random, *, split: str) -> UIScreenSpec:
    mrr = round(rng.uniform(42_000.0, 285_000.0), 2)
    active_users = rng.randint(1240, 18900)
    uptime = round(rng.uniform(99.12, 99.98), 2)
    open_tickets = rng.randint(4, 48)
    report_date = f"2026-{rng.randint(1, 12):02d}-{rng.randint(10, 28):02d}"
    env_region = rng.choice(_REGIONS)

    fields = {
        "monthly_revenue": f"${mrr:,.2f}",
        "active_users": active_users,
        "uptime_pct": uptime,
        "open_tickets": open_tickets,
        "report_date": report_date,
        "primary_region": env_region,
    }
    field_types = {
        "monthly_revenue": "currency",
        "active_users": "int",
        "uptime_pct": "decimal",
        "open_tickets": "int",
        "report_date": "date",
        "primary_region": "string",
    }
    actions = _randomize_actions(
        (
            UIActionSpec("btn_export_csv", "Export CSV", "download the metrics table as a CSV spreadsheet", "primary"),
            UIActionSpec("btn_create_report", "Create Report", "generate a new scheduled executive summary report", "secondary"),
            UIActionSpec("btn_refresh_data", "Refresh Data", "reload live telemetry counters from the cluster", "secondary"),
            UIActionSpec("btn_manage_alerts", "Manage Alerts", "configure incident alert thresholds and routing", "danger"),
        ),
        rng,
    )
    kpi_cards = [
        ("Monthly Revenue", "monthly_revenue", "currency", f"${mrr:,.2f}"),
        ("Active Users", "active_users", "int", str(active_users)),
        ("Service Uptime (%)", "uptime_pct", "decimal", f"{uptime:.2f}"),
        ("Open Tickets", "open_tickets", "int", str(open_tickets)),
    ]
    rng.shuffle(kpi_cards)
    kpi_html = "\n          ".join(
        f'<div class="card"><div class="card-label" data-gt="kpi_label_{idx}" '
        f'data-gt-role="kpi_label" data-gt-type="kpi_label">{_esc(lbl)}</div>'
        f'<div class="card-value" data-gt="{_esc(key)}" data-gt-role="field" '
        f'data-gt-type="{_esc(ftype)}">{_esc(val_str)}</div></div>'
        for idx, (lbl, key, ftype, val_str) in enumerate(kpi_cards)
    )
    rows_html = "".join(
        f"<tr><td>{_esc(svc)}</td><td>{_esc(reg)}</td>"
        f'<td class="num">{rng.randint(18, 95)} ms</td>'
        f'<td class="num">{rng.randint(420, 4800)}</td></tr>'
        for svc, reg in (
            ("API Gateway", env_region),
            ("Inference Router", "us-west-2"),
            ("Billing Worker", "eu-west-1"),
        )
    )
    body = f"""
    <div class="shell">
      {_render_nav(theme, brand, "dashboard")}
      <main class="main">
        <div class="header-row">
          <div class="title-block">
            <h1 data-gt="page_title" data-gt-role="title" data-gt-type="title">Operations Overview</h1>
            <div class="subtitle" data-gt="page_subtitle" data-gt-role="caption" data-gt-type="caption">Snapshot date: <span data-gt="report_date" data-gt-role="field" data-gt-type="date">{_esc(report_date)}</span> | Region: <span data-gt="primary_region" data-gt-role="field" data-gt-type="string">{_esc(env_region)}</span></div>
          </div>
          <span class="badge" data-gt="env_badge" data-gt-role="caption" data-gt-type="caption">Production Live</span>
        </div>
        <div class="kpi-grid">
          {kpi_html}
        </div>
        <div class="card">
          <table data-gt="service_health_table" data-gt-role="table" data-gt-type="table">
            <thead><tr><th>Service</th><th>Cluster</th><th class="num">P95 Latency</th><th class="num">Requests/min</th></tr></thead>
            <tbody>{rows_html}</tbody>
          </table>
        </div>
        {_render_actions_bar(actions)}
      </main>
    </div>
    """
    return UIScreenSpec(
        screen_type="dashboard",
        theme_id=theme.theme_id,
        title="Operations Overview",
        subtitle=f"Snapshot {report_date}",
        brand=brand,
        fields=fields,
        field_types=field_types,
        actions=actions,
        html=_wrap_html(theme, "Operations Overview", body),
        split=split,
    )


def _build_settings(theme: UITheme, brand: str, rng: random.Random, *, split: str) -> UIScreenSpec:
    org_name = brand
    admin_email = f"ops-{rng.randint(10, 99)}@{brand.lower().replace(' ', '')}.io"
    tz = rng.choice(_TIMEZONES)
    rate_limit = rng.choice((120, 250, 500, 1000, 2500))
    mfa_enforced = rng.choice((True, False))
    retention_days = rng.choice((30, 60, 90, 180, 365))

    fields = {
        "organization_name": org_name,
        "admin_email": admin_email,
        "timezone": tz,
        "rate_limit_rpm": rate_limit,
        "mfa_required": mfa_enforced,
        "retention_days": retention_days,
    }
    field_types = {
        "organization_name": "string",
        "admin_email": "string",
        "timezone": "string",
        "rate_limit_rpm": "int",
        "mfa_required": "bool",
        "retention_days": "int",
    }
    actions = _randomize_actions(
        (
            UIActionSpec("btn_save_changes", "Save Changes", "persist the updated workspace configuration", "primary"),
            UIActionSpec("btn_reset_defaults", "Reset Defaults", "restore factory default workspace parameters", "secondary"),
            UIActionSpec("btn_download_audit", "Download Audit Log", "export the security audit trail for compliance review", "secondary"),
            UIActionSpec("btn_revoke_tokens", "Revoke API Tokens", "immediately invalidate all active API access keys", "danger"),
        ),
        rng,
    )
    mfa_text = "true" if mfa_enforced else "false"
    form_fields = [
        ("Organization Name", "organization_name", "string", org_name),
        ("Security Contact Email", "admin_email", "string", admin_email),
        ("Default Timezone", "timezone", "string", tz),
        ("API Rate Limit (req/min)", "rate_limit_rpm", "int", str(rate_limit)),
        ("Enforce Hardware MFA", "mfa_required", "bool", mfa_text),
        ("Log Retention (Days)", "retention_days", "int", str(retention_days)),
    ]
    rng.shuffle(form_fields)
    form_html = "\n            ".join(
        f'<div class="field-group"><span class="field-label" data-gt="field_label_{idx}" '
        f'data-gt-role="field_label" data-gt-type="field_label">{_esc(lbl)}</span>'
        f'<div class="input-box" data-gt="{_esc(key)}" data-gt-role="field" '
        f'data-gt-type="{_esc(ftype)}">{_esc(val_str)}</div></div>'
        for idx, (lbl, key, ftype, val_str) in enumerate(form_fields)
    )
    body = f"""
    <div class="shell">
      {_render_nav(theme, brand, "settings")}
      <main class="main">
        <div class="header-row">
          <div class="title-block">
            <h1 data-gt="page_title" data-gt-role="title" data-gt-type="title">Workspace Security Settings</h1>
            <div class="subtitle" data-gt="page_subtitle" data-gt-role="caption" data-gt-type="caption">Manage authentication, API quotas, and audit retention</div>
          </div>
          <span class="badge" data-gt="plan_badge" data-gt-role="caption" data-gt-type="caption">{_esc(rng.choice(_PLANS))}</span>
        </div>
        <div class="card">
          <div class="form-grid">
            {form_html}
          </div>
        </div>
        <div class="card">
          <table data-gt="api_keys_table" data-gt-role="table" data-gt-type="table">
            <thead><tr><th>Key Prefix</th><th>Scope</th><th>Status</th></tr></thead>
            <tbody>
              <tr><td>sk_live_84a1</td><td>read:metrics</td><td>Active</td></tr>
              <tr><td>sk_live_29c4</td><td>write:evals</td><td>Active</td></tr>
            </tbody>
          </table>
        </div>
        {_render_actions_bar(actions)}
      </main>
    </div>
    """
    return UIScreenSpec(
        screen_type="settings",
        theme_id=theme.theme_id,
        title="Workspace Security Settings",
        subtitle="Workspace config",
        brand=brand,
        fields=fields,
        field_types=field_types,
        actions=actions,
        html=_wrap_html(theme, "Workspace Security Settings", body),
        split=split,
    )


def _build_checkout(theme: UITheme, brand: str, rng: random.Random, *, split: str) -> UIScreenSpec:
    customer = rng.choice(_CUSTOMERS)
    city = rng.choice(_CITIES)
    qty_a = rng.randint(1, 5)
    price_a = round(rng.uniform(45.0, 195.0), 2)
    qty_b = rng.randint(1, 4)
    price_b = round(rng.uniform(25.0, 120.0), 2)
    subtotal = round(qty_a * price_a + qty_b * price_b, 2)
    tax = round(subtotal * 0.08, 2)
    grand_total = round(subtotal + tax, 2)
    promo_code = f"SAVE{rng.choice((10, 15, 20, 25))}"
    delivery_date = f"2026-{rng.randint(1, 12):02d}-{rng.randint(10, 28):02d}"

    fields = {
        "customer_name": customer,
        "shipping_city": city,
        "promo_code": promo_code,
        "subtotal": f"${subtotal:,.2f}",
        "tax_amount": f"${tax:,.2f}",
        "grand_total": f"${grand_total:,.2f}",
        "delivery_date": delivery_date,
    }
    field_types = {
        "customer_name": "string",
        "shipping_city": "string",
        "promo_code": "string",
        "subtotal": "currency",
        "tax_amount": "currency",
        "grand_total": "currency",
        "delivery_date": "date",
    }
    actions = _randomize_actions(
        (
            UIActionSpec("btn_place_order", "Place Order", "submit payment and finalize the purchase", "primary"),
            UIActionSpec("btn_apply_coupon", "Apply Coupon", "recalculate the cart using the entered discount code", "secondary"),
            UIActionSpec("btn_save_cart", "Save Cart", "bookmark the current items to complete checkout later", "secondary"),
            UIActionSpec("btn_cancel_checkout", "Cancel Checkout", "discard this checkout session and return to catalog", "danger"),
        ),
        rng,
    )
    checkout_fields = [
        ("Recipient Name", "customer_name", "string", customer, True),
        ("Destination City", "shipping_city", "string", city, True),
        ("Promo Code", "promo_code", "string", promo_code, True),
        ("Payment Method", "payment_method", "string", "Visa ending 4242", False),
    ]
    rng.shuffle(checkout_fields)
    checkout_form_html = "\n              ".join(
        (
            f'<div class="field-group"><span class="field-label" data-gt="field_label_{idx}" '
            f'data-gt-role="field_label" data-gt-type="field_label">{_esc(lbl)}</span>'
            f'<div class="input-box" data-gt="{_esc(key)}" data-gt-role="field" '
            f'data-gt-type="{_esc(ftype)}">{_esc(val_str)}</div></div>'
            if is_gt
            else f'<div class="field-group"><span class="field-label" data-gt="field_label_{idx}" '
            f'data-gt-role="field_label" data-gt-type="field_label">{_esc(lbl)}</span>'
            f'<div class="input-box">{_esc(val_str)}</div></div>'
        )
        for idx, (lbl, key, ftype, val_str, is_gt) in enumerate(checkout_fields)
    )
    body = f"""
    <div class="shell">
      {_render_nav(theme, brand, "checkout")}
      <main class="main">
        <div class="header-row">
          <div class="title-block">
            <h1 data-gt="page_title" data-gt-role="title" data-gt-type="title">Order Checkout</h1>
            <div class="subtitle" data-gt="page_subtitle" data-gt-role="caption" data-gt-type="caption">Estimated Delivery: <span data-gt="delivery_date" data-gt-role="field" data-gt-type="date">{_esc(delivery_date)}</span></div>
          </div>
          <span class="badge" data-gt="checkout_badge" data-gt-role="caption" data-gt-type="caption">Encrypted TLS</span>
        </div>
        <div class="two-col">
          <div class="card">
            <div class="form-grid">
              {checkout_form_html}
            </div>
          </div>
          <div class="card">
            <table data-gt="order_summary_table" data-gt-role="table" data-gt-type="table">
              <thead><tr><th>Line Item</th><th class="num">Qty</th><th class="num">Amount</th></tr></thead>
              <tbody>
                <tr><td>Hardware Sensor Kit</td><td class="num">{qty_a}</td><td class="num">${qty_a * price_a:,.2f}</td></tr>
                <tr><td>Calibration Pack</td><td class="num">{qty_b}</td><td class="num">${qty_b * price_b:,.2f}</td></tr>
                <tr><td>Subtotal</td><td></td><td class="num" data-gt="subtotal" data-gt-role="field" data-gt-type="currency">${subtotal:,.2f}</td></tr>
                <tr><td>Estimated Tax</td><td></td><td class="num" data-gt="tax_amount" data-gt-role="field" data-gt-type="currency">${tax:,.2f}</td></tr>
                <tr><td><strong>Grand Total</strong></td><td></td><td class="num"><strong data-gt="grand_total" data-gt-role="field" data-gt-type="currency">${grand_total:,.2f}</strong></td></tr>
              </tbody>
            </table>
          </div>
        </div>
        {_render_actions_bar(actions)}
      </main>
    </div>
    """
    return UIScreenSpec(
        screen_type="checkout",
        theme_id=theme.theme_id,
        title="Order Checkout",
        subtitle=f"Delivery {delivery_date}",
        brand=brand,
        fields=fields,
        field_types=field_types,
        actions=actions,
        html=_wrap_html(theme, "Order Checkout", body),
        split=split,
    )


def _build_orders(theme: UITheme, brand: str, rng: random.Random, *, split: str) -> UIScreenSpec:
    order_id = f"ORD-{rng.randint(10000, 99999)}"
    customer = rng.choice(_CUSTOMERS)
    order_date = f"2026-{rng.randint(1, 12):02d}-{rng.randint(10, 28):02d}"
    item_count = rng.randint(2, 18)
    order_total = round(rng.uniform(180.0, 4800.0), 2)
    status = rng.choice(_STATUSES)

    fields = {
        "order_id": order_id,
        "customer_name": customer,
        "order_date": order_date,
        "item_count": item_count,
        "order_total": f"${order_total:,.2f}",
        "fulfillment_status": status,
    }
    field_types = {
        "order_id": "string",
        "customer_name": "string",
        "order_date": "date",
        "item_count": "int",
        "order_total": "currency",
        "fulfillment_status": "string",
    }
    actions = _randomize_actions(
        (
            UIActionSpec("btn_mark_shipped", "Mark Shipped", "record carrier handoff and notify the buyer of dispatch", "primary"),
            UIActionSpec("btn_print_invoice", "Print Invoice", "open a printable billing receipt for this order", "secondary"),
            UIActionSpec("btn_hold_shipment", "Hold Shipment", "pause fulfillment pending warehouse verification", "secondary"),
            UIActionSpec("btn_approve_refund", "Approve Refund", "issue a full refund back to the customer payment method", "danger"),
        ),
        rng,
    )
    order_kpis = [
        ("Customer", "customer_name", "string", customer),
        ("Order Date", "order_date", "date", order_date),
        ("Item Count", "item_count", "int", str(item_count)),
        ("Order Total", "order_total", "currency", f"${order_total:,.2f}"),
    ]
    rng.shuffle(order_kpis)
    order_kpi_html = "\n          ".join(
        f'<div class="card"><div class="card-label" data-gt="kpi_label_{idx}" '
        f'data-gt-role="kpi_label" data-gt-type="kpi_label">{_esc(lbl)}</div>'
        f'<div class="card-value" data-gt="{_esc(key)}" data-gt-role="field" '
        f'data-gt-type="{_esc(ftype)}">{_esc(val_str)}</div></div>'
        for idx, (lbl, key, ftype, val_str) in enumerate(order_kpis)
    )
    body = f"""
    <div class="shell">
      {_render_nav(theme, brand, "orders")}
      <main class="main">
        <div class="header-row">
          <div class="title-block">
            <h1 data-gt="page_title" data-gt-role="title" data-gt-type="title">Order Fulfillment Queue</h1>
            <div class="subtitle" data-gt="page_subtitle" data-gt-role="caption" data-gt-type="caption">Selected Order: <span data-gt="order_id" data-gt-role="field" data-gt-type="string">{_esc(order_id)}</span></div>
          </div>
          <span class="badge" data-gt="fulfillment_status" data-gt-role="field" data-gt-type="string">{_esc(status)}</span>
        </div>
        <div class="kpi-grid">
          {order_kpi_html}
        </div>
        <div class="card">
          <table data-gt="orders_table" data-gt-role="table" data-gt-type="table">
            <thead><tr><th>Order ID</th><th>Buyer</th><th>Date</th><th class="num">Units</th><th class="num">Total</th></tr></thead>
            <tbody>
              <tr><td>{_esc(order_id)}</td><td>{_esc(customer)}</td><td>{_esc(order_date)}</td><td class="num">{item_count}</td><td class="num">${order_total:,.2f}</td></tr>
              <tr><td>ORD-{rng.randint(10000, 99999)}</td><td>Samira Nair</td><td>2026-04-11</td><td class="num">4</td><td class="num">$640.00</td></tr>
              <tr><td>ORD-{rng.randint(10000, 99999)}</td><td>Devon Ortiz</td><td>2026-04-12</td><td class="num">7</td><td class="num">$1,120.50</td></tr>
            </tbody>
          </table>
        </div>
        {_render_actions_bar(actions)}
      </main>
    </div>
    """
    return UIScreenSpec(
        screen_type="orders",
        theme_id=theme.theme_id,
        title="Order Fulfillment Queue",
        subtitle=f"Order {order_id}",
        brand=brand,
        fields=fields,
        field_types=field_types,
        actions=actions,
        html=_wrap_html(theme, "Order Fulfillment Queue", body),
        split=split,
    )


@dataclass(frozen=True)
class _SaasSkinProfile:
    skin: SaasSkin
    product_name: str
    page_title: str
    subtitle: str
    nav_items: tuple[str, ...]
    active_nav: str
    filter_chips: tuple[str, ...]
    table_columns: tuple[str, ...]
    row_names: tuple[str, ...]
    actions: tuple[UIActionSpec, ...]
    tooltip_text: str
    modal_title: str
    modal_body: str
    toast_text: str
    accent_override: str


_SAAS_SKIN_PROFILES: dict[SaasSkin, _SaasSkinProfile] = {
    "cloud_console": _SaasSkinProfile(
        skin="cloud_console",
        product_name="Stratus Cloud Console",
        page_title="Compute Instances & Clusters",
        subtitle="Region us-east-1 • IAM Role: sre-admin",
        nav_items=("Compute", "Kubernetes", "Storage", "IAM", "VPC"),
        active_nav="Compute",
        filter_chips=("All Regions", "Running", "GPU Nodes", "Autoscaled"),
        table_columns=("Instance", "Zone", "vCPU", "Cost/hr ($)", "State"),
        row_names=("prod-api-01", "gpu-train-04", "edge-proxy-09", "worker-batch-12"),
        actions=(
            UIActionSpec("btn_launch_instance", "Launch Instance", "provision a new VM", "primary"),
            UIActionSpec("btn_scale_group", "Scale Group", "adjust cluster replicas", "secondary"),
            UIActionSpec("btn_drain_node", "Drain Node", "cordon node", "secondary", disabled=True),
            UIActionSpec("btn_terminate", "Terminate", "delete instance", "danger", aria_disabled=True),
            UIActionSpec("btn_export_inventory", "Export Inventory", "download node list", "secondary"),
        ),
        tooltip_text="Autoscaler targets 68% CPU across active availability zones",
        modal_title="Confirm Cluster Rollout",
        modal_body="Rolling restart will drain 2 worker nodes sequentially.",
        toast_text="Cluster snapshot snap-904a completed in us-east-1.",
        accent_override="#0284c7",
    ),
    "payments_dashboard": _SaasSkinProfile(
        skin="payments_dashboard",
        product_name="Meridian Pay",
        page_title="Payments & Payout Settlements",
        subtitle="Live Mode • Merchant Acct acct_1N84K9",
        nav_items=("Payments", "Balances", "Customers", "Disputes", "Webhooks"),
        active_nav="Payments",
        filter_chips=("Succeeded", "Uncaptured", "Refunded", "High Risk"),
        table_columns=("Charge ID", "Customer", "Amount ($)", "Fee ($)", "Status"),
        row_names=("ch_9182a", "ch_9183b", "ch_9184c", "ch_9185d"),
        actions=(
            UIActionSpec("btn_create_payout", "Create Payout", "initiate bank transfer", "primary"),
            UIActionSpec("btn_capture_funds", "Capture Funds", "settle authorized payment", "secondary"),
            UIActionSpec("btn_void_auth", "Void Auth", "release hold", "secondary", disabled=True),
            UIActionSpec("btn_issue_refund", "Issue Refund", "refund charge", "danger", aria_disabled=True),
            UIActionSpec("btn_download_ledger", "Download Ledger", "export settlement CSV", "secondary"),
        ),
        tooltip_text="Instant payouts settle within 30 minutes to verified debit rails",
        modal_title="Approve Wire Settlement",
        modal_body="Transfer $48,920.00 to Silicon Commercial Bank ****4412.",
        toast_text="Webhook endpoint /v1/stripe-hooks returned 200 OK.",
        accent_override="#635bff",
    ),
    "issue_tracker": _SaasSkinProfile(
        skin="issue_tracker",
        product_name="Linearity Issues",
        page_title="Sprint 24 — Core Runtime Triage",
        subtitle="Cycle ends Fri • 18 open issues",
        nav_items=("Active Cycle", "Backlog", "Roadmap", "Triage", "Views"),
        active_nav="Active Cycle",
        filter_chips=("Priority: Urgent", "Unassigned", "In Review", "Regression"),
        table_columns=("Issue", "Owner", "Points", "Age (d)", "Stage"),
        row_names=("ENG-4102", "ENG-4119", "ENG-4127", "ENG-4135"),
        actions=(
            UIActionSpec("btn_new_issue", "New Issue", "create sprint ticket", "primary"),
            UIActionSpec("btn_assign_me", "Assign to Me", "claim selected ticket", "secondary"),
            UIActionSpec("btn_merge_dup", "Merge Duplicate", "close duplicate", "secondary", disabled=True),
            UIActionSpec("btn_archive_cycle", "Archive Cycle", "lock sprint", "danger", aria_disabled=True),
            UIActionSpec("btn_bulk_label", "Bulk Label", "tag selected issues", "secondary"),
        ),
        tooltip_text="SLA breach warning triggers after 48h without triage owner",
        modal_title="Move Unfinished Issues",
        modal_body="Carry 4 in-progress issues forward into Sprint 25.",
        toast_text="ENG-4102 transitioned to In Review by Avery Chen.",
        accent_override="#4f46e5",
    ),
    "crm": _SaasSkinProfile(
        skin="crm",
        product_name="Apex Revenue CRM",
        page_title="Enterprise Pipeline & Accounts",
        subtitle="Q3 Forecast • EMEA & Americas",
        nav_items=("Pipeline", "Accounts", "Contacts", "Sequences", "Forecast"),
        active_nav="Pipeline",
        filter_chips=("Commit", "Closing <30d", "Enterprise", "Expansion"),
        table_columns=("Account", "Stage", "ACV ($K)", "Prob (%)", "Owner"),
        row_names=("Helios Bio", "Vantage Rail", "Northwind Fin", "Kestrel AI"),
        actions=(
            UIActionSpec("btn_new_deal", "New Deal", "add opportunity", "primary"),
            UIActionSpec("btn_log_call", "Log Call", "record customer touch", "secondary"),
            UIActionSpec("btn_send_quote", "Send Quote", "emit order form", "secondary", disabled=True),
            UIActionSpec("btn_mark_lost", "Mark Lost", "close opportunity", "danger", aria_disabled=True),
            UIActionSpec("btn_sync_erp", "Sync ERP", "push won deals", "secondary"),
        ),
        tooltip_text="Weighted pipeline multiplies ACV by stage probability",
        modal_title="Submit Q3 Forecast Commit",
        modal_body="Lock $1.42M commit forecast for executive review.",
        toast_text="Helios Bio signed mutual NDA and moved to Legal Review.",
        accent_override="#0f766e",
    ),
    "metrics": _SaasSkinProfile(
        skin="metrics",
        product_name="Pulse Telemetry",
        page_title="Service Monitors & SLO Burn",
        subtitle="Window: Last 24h • 99.95% Target",
        nav_items=("Monitors", "Dashboards", "Traces", "Logs", "SLOs"),
        active_nav="Monitors",
        filter_chips=("Alerting", "P99 > 200ms", "Canary", "Prod-US"),
        table_columns=("Monitor", "Cluster", "P99 (ms)", "Err (%)", "State"),
        row_names=("auth-token-verify", "checkout-commit", "search-ranker", "ingest-stream"),
        actions=(
            UIActionSpec("btn_create_monitor", "Create Monitor", "define threshold alert", "primary"),
            UIActionSpec("btn_mute_alert", "Mute Alert", "silence paging window", "secondary"),
            UIActionSpec("btn_rollback_canary", "Rollback Canary", "revert deploy", "secondary", disabled=True),
            UIActionSpec("btn_delete_monitor", "Delete Monitor", "remove check", "danger", aria_disabled=True),
            UIActionSpec("btn_share_snapshot", "Share Snapshot", "copy permalink", "secondary"),
        ),
        tooltip_text="Error budget burn rate > 2.0x triggers PagerDuty escalation",
        modal_title="Acknowledge Incident #882",
        modal_body="Silence page for 30 minutes while canary drains traffic.",
        toast_text="Canary latency returned below 85ms p99 threshold.",
        accent_override="#c2410c",
    ),
    "admin_console": _SaasSkinProfile(
        skin="admin_console",
        product_name="Aegis Admin Console",
        page_title="Audit Logs & Access Governance",
        subtitle="Org: acme-enterprise • RBAC Strict Mode",
        nav_items=("Audit Logs", "Users & Roles", "API Keys", "Security", "SSO"),
        active_nav="Audit Logs",
        filter_chips=("All Events", "Export Jobs", "Key Rotations", "Role Changes"),
        table_columns=("Event ID", "Actor", "Items", "Age (m)", "Status"),
        row_names=("evt_9041", "evt_9042", "evt_9043", "evt_9044"),
        actions=(
            UIActionSpec("btn_export_logs", "Export Audit Log", "export signed audit archive", "primary"),
            UIActionSpec("btn_rotate_keys", "Rotate API Keys", "cycle workspace signing keys", "secondary"),
            UIActionSpec("btn_revoke_sessions", "Revoke Sessions", "invalidate active sessions", "secondary", disabled=True),
            UIActionSpec("btn_delete_org", "Delete Workspace", "permanently remove tenant", "danger", aria_disabled=True),
            UIActionSpec("btn_manage_roles", "Manage Roles", "configure RBAC permission matrix", "secondary"),
        ),
        tooltip_text="Signed audit exports require step-up authorization before download",
        modal_title="Export Audit Logs",
        modal_body="Confirm generation of a SHA-256 signed CSV audit bundle for the last 90 days.",
        toast_text="API key sk_live_84a1 revoked across all production clusters.",
        accent_override="#1d4ed8",
    ),
    "billing": _SaasSkinProfile(
        skin="billing",
        product_name="Ledger Billing Center",
        page_title="Billing & Subscription Settings",
        subtitle="Plan: Enterprise Annual • Auto-pay Enabled",
        nav_items=("Overview", "Invoices", "Payment Methods", "Tax IDs", "Limits"),
        active_nav="Overview",
        filter_chips=("Current Cycle", "Paid", "Pending", "Credits"),
        table_columns=("Invoice", "Cycle", "Seats", "Amount ($)", "Status"),
        row_names=("INV-2026-081", "INV-2026-082", "INV-2026-083", "INV-2026-084"),
        actions=(
            UIActionSpec("btn_save_billing", "Save Billing Settings", "persist updated billing profile", "primary"),
            UIActionSpec("btn_update_card", "Update Card", "edit default payment instrument", "secondary"),
            UIActionSpec("btn_downgrade_plan", "Downgrade Plan", "switch to lower tier", "secondary", disabled=True),
            UIActionSpec("btn_cancel_sub", "Cancel Subscription", "terminate recurring billing", "danger", aria_disabled=True),
            UIActionSpec("btn_download_pdf", "Download Invoice", "export latest VAT invoice PDF", "secondary"),
        ),
        tooltip_text="Billing contact changes propagate to upcoming renewal statements immediately",
        modal_title="Confirm Plan Adjustment",
        modal_body="Apply updated seat quota and prorated enterprise invoice terms.",
        toast_text="Invoice INV-2026-084 settled via corporate ACH.",
        accent_override="#047857",
    ),
    "settings": _SaasSkinProfile(
        skin="settings",
        product_name="Vantage Workspace",
        page_title="Organization Security Settings",
        subtitle="Policy: SOC2 Type II • Hardware MFA Enforced",
        nav_items=("General", "Security", "Team Roles", "Webhooks", "Audit Trail"),
        active_nav="Security",
        filter_chips=("MFA Required", "SSO Active", "IP Allowlist", "Webhooks"),
        table_columns=("Policy Key", "Scope", "TTL (d)", "Quorum", "State"),
        row_names=("mfa_hardware_only", "session_idle_cap", "api_key_rotation", "webhook_signing"),
        actions=(
            UIActionSpec("btn_save_settings", "Save Changes", "commit organization policy updates", "primary"),
            UIActionSpec("btn_invite_member", "Invite Member", "send workspace onboarding invite", "secondary"),
            UIActionSpec("btn_reset_policy", "Reset Defaults", "revert organization policy defaults", "secondary", disabled=True),
            UIActionSpec("btn_purge_audit", "Purge Audit Trail", "clear historical security logs", "danger", aria_disabled=True),
            UIActionSpec("btn_test_webhook", "Test Webhook", "deliver signed verification ping", "secondary"),
        ),
        tooltip_text="Hardware security key enforcement applies to all workspace administrators",
        modal_title="Confirm Security Policy Update",
        modal_body="Enforcing strict MFA will require re-authentication on next session.",
        toast_text="Workspace security policy saved successfully.",
        accent_override="#2563eb",
    ),
    "checkout": _SaasSkinProfile(
        skin="checkout",
        product_name="Helios Enterprise Store",
        page_title="Order Checkout & Authorization",
        subtitle="Encrypted TLS 1.3 • PO #PO-2026-441",
        nav_items=("Cart", "Billing", "Shipping", "Review", "Receipt"),
        active_nav="Review",
        filter_chips=("Annual Billing", "Tax Exempt", "Priority SLA", "PO Invoice"),
        table_columns=("Line Item", "Tier", "Qty", "Subtotal ($)", "Status"),
        row_names=("Enterprise Core", "Dedicated VPC", "Audit Retention", "24x7 Support"),
        actions=(
            UIActionSpec("btn_complete_order", "Complete Purchase", "authorize payment and issue license", "primary"),
            UIActionSpec("btn_apply_promo", "Apply Promo", "validate enterprise discount code", "secondary"),
            UIActionSpec("btn_switch_currency", "Switch Currency", "change settlement currency", "secondary", disabled=True),
            UIActionSpec("btn_void_order", "Void Order", "discard pending checkout cart", "danger", aria_disabled=True),
            UIActionSpec("btn_save_quote", "Save Quote", "download formal PDF order quote", "secondary"),
        ),
        tooltip_text="Annual commitments lock per-seat pricing for 12 billing cycles",
        modal_title="Confirm Payment Authorization",
        modal_body="Authorize corporate card ending in 4242 for immediate provisioning.",
        toast_text="Enterprise promo code APPLIED — 15% annual discount active.",
        accent_override="#7c3aed",
    ),
    "analytics": _SaasSkinProfile(
        skin="analytics",
        product_name="Sightline Analytics",
        page_title="SLA Uptime & Funnel Analytics",
        subtitle="Window: Last 30d • 99.96% Availability",
        nav_items=("Overview", "Funnels", "Retention", "SLA Uptime", "Reports"),
        active_nav="SLA Uptime",
        filter_chips=("Prod-Global", "P95 < 120ms", "Enterprise Tier", "Live"),
        table_columns=("Service", "Region", "Uptime (%)", "P95 (ms)", "State"),
        row_names=("gateway-edge", "eval-runner", "ingest-api", "query-engine"),
        actions=(
            UIActionSpec("btn_export_report", "Export Report", "download analytics CSV report", "primary"),
            UIActionSpec("btn_create_funnel", "Create Funnel", "define new conversion funnel", "secondary"),
            UIActionSpec("btn_reset_baseline", "Reset Baseline", "clear historical SLA baseline", "secondary", disabled=True),
            UIActionSpec("btn_delete_cohort", "Delete Cohort", "remove saved segment", "danger", aria_disabled=True),
            UIActionSpec("btn_schedule_digest", "Schedule Digest", "configure weekly SLA summary", "secondary"),
        ),
        tooltip_text="SLA uptime aggregates synthetic health probes across 12 edge PoPs",
        modal_title="Export Analytics Snapshot",
        modal_body="Package current 30-day SLA and funnel metrics for executive review.",
        toast_text="Warning: eu-west-1 latency spiked 18ms above rolling baseline.",
        accent_override="#0891b2",
    ),
}

_SAAS_SKIN_ALIASES: dict[str, SaasSkin] = {
    "admin": "admin_console",
    "audit_log": "admin_console",
    "audit_logs": "admin_console",
    "user_management": "admin_console",
    "api_keys": "admin_console",
    "rbac": "admin_console",
    "billing_settings": "billing",
    "org_settings": "settings",
    "security_settings": "settings",
    "sla_dashboard": "analytics",
    "dashboard": "analytics",
    "orders": "payments_dashboard",
    "incident_triage": "issue_tracker",
}


def resolve_saas_skin(raw: str | None) -> SaasSkin | None:
    """Resolve a canonical SaaS skin name or alias, returning None when unrecognized."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    norm = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if norm in _SAAS_SKIN_PROFILES:
        return norm  # type: ignore[return-value]
    return _SAAS_SKIN_ALIASES.get(norm)


def _saas_kit_css(
    theme: UITheme,
    *,
    accent: str,
    is_mobile: bool,
    vp_w: int,
    vp_h: int,
) -> str:
    r = theme.radius_px
    sidebar_css = (
        "display: none;"
        if is_mobile
        else (
            f"width: 210px; flex-shrink: 0; background: {theme.sidebar_bg}; "
            f"color: {theme.sidebar_text}; padding: 14px 12px; display: flex; "
            "flex-direction: column; gap: 6px; border-right: 1px solid rgba(255,255,255,0.08);"
        )
    )
    kpi_cols = "1fr 1fr" if is_mobile else "repeat(4, 1fr)"
    pad = "12px 12px" if is_mobile else "16px 22px"
    topnav_css = (
        f"min-height: 52px; flex-shrink: 0; background: {theme.surface_bg}; "
        f"border-bottom: 1px solid {theme.border}; padding: 8px 12px; "
        "display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;"
        if is_mobile
        else (
            f"height: 50px; flex-shrink: 0; background: {theme.surface_bg}; "
            f"border-bottom: 1px solid {theme.border}; padding: 0 14px; "
            "display: flex; align-items: center; justify-content: space-between; gap: 10px;"
        )
    )
    return f"""
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0;
      width: 100%; height: 100%;
      background: {theme.page_bg}; color: {theme.text};
      font-family: {theme.font_family}; font-size: 13px; line-height: 1.35;
      overflow: hidden;
    }}
    .app-frame {{
      width: 100%; height: 100%;
      display: flex; flex-direction: column; overflow: hidden; position: relative;
    }}
    .topnav {{
      {topnav_css}
    }}
    .topnav-left {{ display: flex; align-items: center; gap: {"8px" if is_mobile else "10px"}; min-width: 0; }}
    .topnav-right {{
      display: flex; align-items: center; gap: 8px;
      {"width: 100%; justify-content: space-between;" if is_mobile else ""}
    }}
    .icon-btn {{
      padding: {"7px 10px" if is_mobile else "6px 10px"}; border: 1px solid {theme.border}; border-radius: {r}px;
      background: {theme.page_bg}; color: {theme.text}; font-size: 12px; font-weight: 600; cursor: pointer;
      white-space: nowrap;
    }}
    .search-input {{
      {"flex: 1; min-width: 0; padding: 7px 10px;" if is_mobile else "width: 260px; padding: 6px 10px;"}
      border: 1px solid {theme.border}; border-radius: {r}px;
      background: {theme.page_bg}; color: {theme.text}; font-size: 12px;
    }}
    .workspace {{ flex: 1; min-height: 0; display: flex; overflow: hidden; position: relative; }}
    .sidebar {{ {sidebar_css} }}
    .nav-brand {{ font-weight: 700; font-size: 14px; display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }}
    .nav-item {{ padding: 7px 10px; border-radius: {r}px; font-size: 12px; cursor: pointer; }}
    .nav-item.active {{ background: rgba(255,255,255,0.16); font-weight: 700; }}
    .main {{
      flex: 1; min-width: 0; padding: {pad};
      display: flex; flex-direction: column; gap: 12px; overflow: hidden; position: relative;
    }}
    .header-row {{
      display: flex; justify-content: space-between; align-items: {"flex-start" if is_mobile else "center"}; gap: 8px;
      border-bottom: 1px solid {theme.border}; padding-bottom: 8px; flex-wrap: wrap;
    }}
    .title-block h1 {{ margin: 0; font-size: {"17px" if is_mobile else "20px"}; font-weight: 700; }}
    .subtitle {{ font-size: {"12px" if is_mobile else "11px"}; color: {theme.muted}; margin-top: 2px; }}
    .badge {{
      display: inline-block; padding: 4px 10px; border-radius: {r}px;
      background: {theme.badge_bg}; color: {theme.badge_text}; font-size: 11px; font-weight: 600;
    }}
    .kpi-grid {{ display: grid; grid-template-columns: {kpi_cols}; gap: {"8px" if is_mobile else "10px"}; }}
    .card {{
      background: {theme.surface_bg}; border: 1px solid {theme.border};
      border-radius: {r}px; padding: {"10px 10px" if is_mobile else "12px 14px"};
    }}
    .card-label {{ font-size: 11px; color: {theme.muted}; text-transform: uppercase; margin-bottom: 4px; }}
    .card-value {{ font-size: {"17px" if is_mobile else "19px"}; font-weight: 700; font-family: {theme.mono_font_family}; }}
    .toolbar-row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; position: relative; }}
    .chip-bar {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .filter-chip {{
      padding: {"6px 10px" if is_mobile else "4px 10px"}; border-radius: 999px; border: 1px solid {theme.border};
      background: {theme.surface_bg}; color: {theme.text}; font-size: {"12px" if is_mobile else "11px"}; font-weight: 600; cursor: pointer;
    }}
    .filter-chip.active {{ background: {accent}; color: #ffffff; border-color: {accent}; }}
    .tooltip-pill {{
      display: inline-block; padding: 5px 10px; border-radius: 6px;
      background: #0f172a; color: #f8fafc; font-size: 11px; font-weight: 500;
    }}
    table {{ width: 100%; border-collapse: collapse; background: {theme.surface_bg}; }}
    th, td {{ text-align: left; padding: {"7px 6px" if is_mobile else "8px 10px"}; border-bottom: 1px solid {theme.border}; font-size: {"11px" if is_mobile else "12px"}; }}
    th {{ background: {theme.page_bg}; color: {theme.muted}; font-weight: 700; }}
    th button.sort-btn {{
      background: none; border: none; padding: 0; color: inherit; font: inherit; font-weight: 700; cursor: pointer;
    }}
    td.num, th.num {{ text-align: right; font-family: {theme.mono_font_family}; }}
    .actions-bar {{
      display: flex; flex-wrap: wrap; gap: {"8px" if is_mobile else "10px"}; align-items: center; padding-top: 6px;
      position: relative;
    }}
    .btn {{
      display: inline-flex; align-items: center; justify-content: center;
      padding: {"10px 12px" if is_mobile else "8px 14px"};
      {"min-height: 40px;" if is_mobile else ""}
      border-radius: {r}px;
      font-size: {"13px" if is_mobile else "12px"}; font-weight: 600; border: 1px solid {theme.border};
      cursor: pointer; line-height: 1.2; font-family: inherit;
    }}
    .btn-primary {{ background: {accent}; color: #ffffff; border-color: {accent}; }}
    .btn-secondary {{ background: {theme.secondary_bg}; color: {theme.secondary_text}; }}
    .btn-danger {{ background: {theme.danger_bg}; color: {theme.danger_text}; border-color: {theme.danger_text}; }}
    .btn-disabled-lookalike {{ opacity: 0.58; cursor: not-allowed; }}
    .avatar {{
      width: 30px; height: 30px; border-radius: 50%; display: inline-flex;
      align-items: center; justify-content: center; font-weight: 700; font-size: 11px;
      background: {accent}; color: #ffffff; flex-shrink: 0;
    }}
    /* Real stacking overlays so document.elementFromPoint detects genuine occlusion! */
    dialog.ui-modal {{
      position: fixed;
      left: {"16px" if is_mobile else "480px"};
      top: {"220px" if is_mobile else "210px"};
      width: {"343px" if is_mobile else "460px"};
      margin: 0; padding: 18px 20px;
      border: 1px solid {theme.border}; border-radius: 10px;
      background: {theme.surface_bg}; color: {theme.text};
      box-shadow: 0 20px 48px rgba(0,0,0,0.45);
      z-index: 900;
    }}
    .dropdown-menu {{
      position: absolute;
      left: 0px;
      top: {"-4px" if is_mobile else "-6px"};
      width: {"230px" if is_mobile else "220px"};
      background: {theme.surface_bg}; color: {theme.text};
      border: 1px solid {theme.border}; border-radius: 8px;
      box-shadow: 0 12px 28px rgba(0,0,0,0.28);
      padding: 6px; z-index: 700;
      display: flex; flex-direction: column; gap: 4px;
    }}
    .dropdown-item {{
      padding: {"10px 12px" if is_mobile else "7px 10px"}; border-radius: 6px;
      font-size: {"13px" if is_mobile else "12px"}; cursor: pointer;
      background: {theme.page_bg}; color: {theme.text}; border: none; text-align: left;
    }}
    .toast-banner {{
      position: absolute;
      {"left: 12px; right: 12px; bottom: 12px; width: auto;" if is_mobile else "right: 12px; bottom: 8px; width: 340px;"}
      background: #0f172a; color: #f8fafc;
      border: 1px solid #334155; border-radius: 8px;
      padding: 10px 14px;
      box-shadow: 0 10px 26px rgba(0,0,0,0.35);
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      z-index: 800; font-size: 12px;
    }}
    .toast-dismiss {{
      padding: {"6px 10px" if is_mobile else "4px 8px"}; border-radius: 4px; border: 1px solid #475569;
      background: #1e293b; color: #f8fafc; font-size: 11px; cursor: pointer; flex-shrink: 0;
    }}
    """


def _normalize_overlays(overlays: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in overlays:
        val = str(raw or "").strip().lower()
        if not val:
            continue
        if val in ("dialog", "modal_dialog", "auth_modal", "confirm_modal"):
            val = "modal"
        elif val in ("toast_banner", "notification", "snackbar"):
            val = "toast"
        elif val in ("menu", "dropdown_menu", "nav_dropdown"):
            val = "dropdown"
        if val not in out:
            out.append(val)
    return tuple(out)


def _normalize_target_controls(
    raw_controls: Sequence[str | Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], ...]:
    if not raw_controls or isinstance(raw_controls, (str, bytes)):
        return ()
    out: list[dict[str, Any]] = []
    for item in raw_controls:
        if isinstance(item, str):
            lbl = item.strip()
            if lbl:
                out.append({"label": lbl, "disabled": False, "aria_disabled": False})
        elif isinstance(item, Mapping):
            lbl = str(item.get("label") or item.get("text") or item.get("name") or "").strip()
            if lbl:
                out.append(
                    {
                        "label": lbl,
                        "role": str(item.get("role") or "").strip().lower() or None,
                        "disabled": bool(item.get("disabled", False)),
                        "aria_disabled": bool(item.get("aria_disabled", False)),
                        "style": str(item.get("style") or "primary").strip().lower(),
                    }
                )
    return tuple(out)


def build_saas_screen_spec(
    *,
    skin: SaasSkin,
    seed: int,
    split: str = "train",
    viewport_preset: UIViewportPreset = "desktop_1440",
    overlays: Sequence[str] = (),
    disabled_lookalike: bool = False,
    target_label: str | None = None,
    target_controls: Sequence[str | Mapping[str, Any]] = (),
    modal_title: str | None = None,
    modal_body: str | None = None,
    toast_text: str | None = None,
    dropdown_options: Sequence[str] | None = None,
) -> UIScreenSpec:
    """Build a realistic 1440x900 desktop or 375x812 mobile SaaS UI screen with real overlays.

    Supports custom ``target_label`` / ``target_controls``, ``overlays`` (``modal``/``dialog``,
    ``toast``, ``dropdown``), and ``disabled_lookalike=True`` so named interactive targets render
    in the real DOM with unique ``data-gt-id`` and verified ``elementFromPoint`` clickability.
    """
    resolved_skin = resolve_saas_skin(skin)
    if resolved_skin is None or resolved_skin not in _SAAS_SKIN_PROFILES:
        raise ValueError(f"Unknown SaaS skin: {skin!r}; supported: {SAAS_SKINS}")
    skin = resolved_skin
    rng = random.Random(int(seed))
    norm_split = str(split or "train").strip().lower() or "train"
    theme = select_ui_theme_for_split(norm_split, rng)
    profile = _SAAS_SKIN_PROFILES[skin]
    norm_vp = normalize_viewport_preset(viewport_preset, default="desktop_1440")
    vp_w, vp_h = UI_VIEWPORT_PRESETS.get(norm_vp, (1440, 900))
    is_mobile = norm_vp == "mobile_375" or vp_w <= 520
    norm_overlays = _normalize_overlays(overlays)
    norm_controls = _normalize_target_controls(target_controls)

    eff_target_label = str(target_label or "").strip() or None
    if eff_target_label is None:
        for ctrl in norm_controls:
            if not ctrl["disabled"] and not ctrl["aria_disabled"]:
                eff_target_label = str(ctrl["label"])
                break

    m1 = round(rng.uniform(14_200.0, 198_400.0), 2)
    m2 = rng.randint(140, 4800)
    m3 = round(rng.uniform(97.5, 99.98), 2)
    m4 = rng.randint(2, 36)
    fields = {
        "primary_metric": f"${m1:,.2f}",
        "active_count": m2,
        "health_pct": m3,
        "open_items": m4,
    }
    field_types = {
        "primary_metric": "currency",
        "active_count": "int",
        "health_pct": "decimal",
        "open_items": "int",
    }

    kpi_defs = (
        ("Primary Metric", "primary_metric", "currency", f"${m1:,.2f}"),
        ("Active Count", "active_count", "int", str(m2)),
        ("Health (%)", "health_pct", "decimal", f"{m3:.2f}"),
        ("Open Items", "open_items", "int", str(m4)),
    )
    kpi_html = "".join(
        f'<div class="card"><div class="card-label" data-gt="kpi_label_{idx}" '
        f'data-gt-id="kpi_label_{idx}" data-gt-role="kpi_label" data-gt-type="kpi_label">{_esc(lbl)}</div>'
        f'<div class="card-value" data-gt="{_esc(k)}" data-gt-id="{_esc(k)}" '
        f'data-gt-role="field" data-gt-type="{_esc(ft)}">{_esc(val_s)}</div></div>'
        for idx, (lbl, k, ft, val_s) in enumerate(kpi_defs)
    )

    # Sortable / filterable table with exact table_cells GT
    cols = profile.table_columns[:3] if is_mobile else profile.table_columns
    th_parts = []
    for c_idx, col_name in enumerate(cols):
        num_cls = "num" if c_idx in (2, 3) else ""
        th_parts.append(
            f'<th class="{num_cls}"><button type="button" class="sort-btn" '
            f'data-gt="sort_col_{c_idx}" data-gt-id="sort_col_{c_idx}" '
            f'data-gt-role="sort_header">{_esc(col_name)} ↕</button></th>'
        )
    table_cells_list: list[dict[str, Any]] = []
    tr_parts = []
    for r_idx, r_name in enumerate(profile.row_names):
        col1_val = rng.choice(("us-east-1a", "eu-west-1b", "ap-south-1c", "us-west-2a"))
        col2_val = rng.randint(4, 64)
        col3_val = round(rng.uniform(1.2, 88.5), 2)
        col4_val = rng.choice(("Healthy", "Active", "In Review", "Verified"))
        full_vals = [r_name, col1_val, col2_val, col3_val, col4_val]
        row_vals = full_vals[: len(cols)]
        tds = []
        for c_idx, (c_name, cell_v) in enumerate(zip(cols, row_vals)):
            num_cls = "num" if c_idx in (2, 3) else ""
            cid = f"cell_r{r_idx}_c{c_idx}"
            tds.append(f'<td class="{num_cls}" data-gt="{cid}" data-gt-id="{cid}">{_esc(cell_v)}</td>')
            if c_idx > 0:
                ctype = "int" if isinstance(cell_v, int) else ("decimal" if isinstance(cell_v, float) else "string")
                table_cells_list.append({"row": r_name, "col": c_name, "value": cell_v, "type": ctype})
        tr_parts.append(f"<tr>{''.join(tds)}</tr>")

    eff_target_low = (eff_target_label or "").casefold()

    # Deduplicate clickable filter_chips and nav_items against eff_target_label so strictly
    # ONE enabled unoccluded clickable element has label == eff_target_label (R2-P1-2).
    raw_chips = list(profile.filter_chips[: (2 if is_mobile else 4)])
    if eff_target_label:
        used_chip_low = {c.casefold() for c in raw_chips} | {eff_target_low}
        chip_fallbacks = ("Scope: Default", "Window: 14d", "Tier: Standard", "Status: Open")
        dedup_chips: list[str] = []
        for ch in raw_chips:
            if ch.casefold() == eff_target_low:
                repl = next((c for c in chip_fallbacks if c.casefold() not in used_chip_low), f"{ch} Filter")
                used_chip_low.add(repl.casefold())
                dedup_chips.append(repl)
            else:
                dedup_chips.append(ch)
        raw_chips = dedup_chips

    chips_html = "".join(
        f'<button type="button" class="filter-chip{" active" if idx == 0 else ""}" '
        f'data-gt="filter_chip_{idx}" data-gt-id="filter_chip_{idx}" data-gt-role="filter_chip">'
        f"{_esc(ch)}</button>"
        for idx, ch in enumerate(raw_chips)
    )

    raw_nav_items = list(profile.nav_items)
    nav_render_pairs: list[tuple[str, bool]] = []
    used_nav_low = {item.casefold() for item in raw_nav_items} | ({eff_target_low} if eff_target_label else set())
    nav_fallbacks = ("Workspace", "Directory", "System", "Reports", "History", "Operations")
    for item in raw_nav_items:
        is_active_nav = item == profile.active_nav
        display_item = item
        if eff_target_label and item.casefold() == eff_target_low:
            display_item = next(
                (cand for cand in nav_fallbacks if cand.casefold() not in used_nav_low),
                f"{item} Section",
            )
            used_nav_low.add(display_item.casefold())
        nav_render_pairs.append((display_item, is_active_nav))

    nav_html = "".join(
        f'<div class="nav-item{" active" if is_active else ""}" '
        f'data-gt="nav_tab_{idx}" data-gt-id="nav_tab_{idx}" data-gt-role="nav_item" '
        f'data-gt-type="{"nav_active" if is_active else "nav_inactive"}">'
        f"{_esc(display_item)}</div>"
        for idx, (display_item, is_active) in enumerate(nav_render_pairs)
    )

    # Decide where eff_target_label renders so it is guaranteed enabled & unoccluded!
    target_in_modal = False
    target_in_dropdown = False
    target_in_toast = False
    explicit_target_role: str | None = None
    for ctrl in norm_controls:
        if eff_target_label and ctrl["label"].casefold() == eff_target_low and ctrl.get("role"):
            explicit_target_role = str(ctrl["role"])
            break

    if eff_target_label:
        if "modal" in norm_overlays and explicit_target_role in (None, "dialog_button", "modal_button", "button"):
            target_in_modal = True
        elif "dropdown" in norm_overlays and explicit_target_role in (None, "menu_item", "dropdown_item"):
            target_in_dropdown = True
        elif "toast" in norm_overlays and (
            explicit_target_role == "toast_button"
            or any(tok in eff_target_low for tok in ("dismiss", "undo", "toast"))
        ):
            target_in_toast = True

    # Place actions bar (with enabled, disabled, and aria-disabled controls)
    actions_list = list(profile.actions)
    if eff_target_label and not (target_in_modal or target_in_dropdown or target_in_toast):
        # Place custom target button in an unoccluded slot (last slot if dropdown covers left edge).
        target_action = UIActionSpec(
            "btn_custom_target",
            eff_target_label,
            f"trigger {eff_target_label}",
            "primary",
            disabled=False,
            aria_disabled=False,
        )
        if "dropdown" in norm_overlays:
            actions_list[-1] = target_action
        else:
            actions_list[0] = target_action

    # Deduplicate any OTHER enabled toolbar action sharing eff_target_label (case-insensitively)
    # so eff_target_label renders on ONLY ONE enabled unoccluded control across toolbar + overlays.
    if eff_target_label:
        used_toolbar_low = {a.label.casefold() for a in actions_list} | {eff_target_low}
        fallback_labels = (
            "Manage Views",
            "Audit Log",
            "Share Snapshot",
            "Archive Item",
            "Bulk Update",
            "Configure Alerts",
        )
        for idx, act in enumerate(actions_list):
            if (
                not act.disabled
                and not act.aria_disabled
                and act.key != "btn_custom_target"
                and act.label.casefold() == eff_target_low
            ):
                replacement_lbl = next(
                    (cand for cand in fallback_labels if cand.casefold() not in used_toolbar_low),
                    f"{act.label} Settings",
                )
                used_toolbar_low.add(replacement_lbl.casefold())
                actions_list[idx] = UIActionSpec(
                    act.key,
                    replacement_lbl,
                    f"trigger {replacement_lbl}",
                    act.style,
                    disabled=False,
                    aria_disabled=False,
                )

    # Render any additional custom target_controls not yet placed
    placed_labels = {a.label.casefold() for a in actions_list}
    if eff_target_label:
        placed_labels.add(eff_target_low)
    extra_enabled_slots = [
        i
        for i, a in enumerate(actions_list)
        if not a.disabled and not a.aria_disabled and a.key != "btn_custom_target"
    ]
    extra_disabled_slots = [i for i, a in enumerate(actions_list) if a.disabled or a.aria_disabled]
    for c_idx, ctrl in enumerate(norm_controls):
        lbl = str(ctrl["label"])
        if lbl.casefold() in placed_labels:
            continue
        style_val = ctrl.get("style") if ctrl.get("style") in ("primary", "secondary", "danger") else "secondary"
        if (ctrl["disabled"] or ctrl["aria_disabled"]) and extra_disabled_slots:
            slot = extra_disabled_slots.pop(0)
            actions_list[slot] = UIActionSpec(
                f"btn_ctrl_disabled_{c_idx}",
                lbl,
                f"disabled control {lbl}",
                style_val,  # type: ignore[arg-type]
                disabled=bool(ctrl["disabled"]),
                aria_disabled=bool(ctrl["aria_disabled"]),
            )
            placed_labels.add(lbl.casefold())
        elif not ctrl["disabled"] and not ctrl["aria_disabled"] and extra_enabled_slots:
            slot = extra_enabled_slots.pop(0)
            actions_list[slot] = UIActionSpec(
                f"btn_ctrl_enabled_{c_idx}",
                lbl,
                f"control {lbl}",
                style_val,  # type: ignore[arg-type]
                disabled=False,
                aria_disabled=False,
            )
            placed_labels.add(lbl.casefold())

    if disabled_lookalike:
        # Ensure a visually identical primary-styled disabled look-alike button exists on the toolbar,
        # without clobbering a custom disabled control supplied via target_controls.
        lookalike_lbl = eff_target_label or actions_list[0].label
        lookalike_spec = UIActionSpec(
            "btn_disabled_lookalike",
            lookalike_lbl,
            f"disabled look-alike of {lookalike_lbl}",
            "primary",
            disabled=True,
            aria_disabled=False,
        )
        placed_lookalike = False
        for idx, act in enumerate(actions_list):
            if act.disabled and not act.aria_disabled and not act.key.startswith("btn_ctrl_disabled_"):
                actions_list[idx] = lookalike_spec
                placed_lookalike = True
                break
        if not placed_lookalike:
            actions_list.append(lookalike_spec)

    actions = tuple(actions_list)
    actions_bar_html = _render_actions_bar(actions)

    # Real stacking overlays (modal, dropdown, toast) positioned over controls!
    dropdown_html = ""
    if "dropdown" in norm_overlays:
        dd_opts = (
            [str(o).strip() for o in dropdown_options if str(o).strip()]
            if dropdown_options
            else ["Export as JSON", "Schedule Weekly Digest", "Copy Filter Query"]
        )
        if target_in_dropdown and eff_target_label:
            dd_opts = [eff_target_label, *[o for o in dd_opts if o.casefold() != eff_target_low]][:4]
        elif eff_target_label:
            dd_opts = [o for o in dd_opts if o.casefold() != eff_target_low]
            if not dd_opts:
                dd_opts = ["Export as JSON", "Schedule Weekly Digest"]
                dd_opts = [o for o in dd_opts if o.casefold() != eff_target_low] or ["Inspect Options"]
        dd_items_html = "".join(
            f'<button type="button" class="dropdown-item" role="menuitem" '
            f'data-gt="dropdown_opt_{idx}" data-gt-id="dropdown_opt_{idx}" '
            f'data-gt-role="menu_item">{_esc(opt)}</button>'
            for idx, opt in enumerate(dd_opts)
        )
        dropdown_html = (
            '<div class="dropdown-menu" role="menu" data-gt="dropdown_menu" '
            f'data-gt-id="dropdown_menu" data-gt-role="menu">{dd_items_html}</div>'
        )

    toast_html = ""
    if "toast" in norm_overlays:
        eff_toast_text = str(toast_text or profile.toast_text)
        eff_toast_btn = eff_target_label if (target_in_toast and eff_target_label) else "Dismiss"
        if not target_in_toast and eff_target_label and eff_toast_btn.casefold() == eff_target_low:
            eff_toast_btn = "Close Notice" if eff_target_low != "close notice" else "Hide Alert"
        toast_html = (
            '<div class="toast-banner" role="status" data-gt="toast_banner" '
            'data-gt-id="toast_banner" data-gt-role="toast">'
            f'<span>{_esc(eff_toast_text)}</span>'
            '<button type="button" class="toast-dismiss" data-gt="toast_dismiss" '
            f'data-gt-id="toast_dismiss" data-gt-role="toast_button">{_esc(eff_toast_btn)}</button>'
            "</div>"
        )

    modal_html = ""
    if "modal" in norm_overlays:
        eff_modal_title = str(modal_title or profile.modal_title)
        eff_modal_body = str(modal_body or profile.modal_body)
        cancel_lbl = "Cancel"
        confirm_lbl = "Confirm Action"
        if target_in_modal and eff_target_label:
            if any(tok in eff_target_low for tok in ("cancel", "dismiss", "close")):
                cancel_lbl = eff_target_label
                if confirm_lbl.casefold() == eff_target_low:
                    confirm_lbl = "Apply Changes"
            else:
                confirm_lbl = eff_target_label
                if cancel_lbl.casefold() == eff_target_low:
                    cancel_lbl = "Go Back"
        elif eff_target_label:
            if cancel_lbl.casefold() == eff_target_low:
                cancel_lbl = "Close Dialog"
            if confirm_lbl.casefold() == eff_target_low:
                confirm_lbl = "Apply Changes"
        modal_html = (
            '<dialog open class="ui-modal" data-gt="modal_dialog" '
            'data-gt-id="modal_dialog" data-gt-role="dialog">'
            f'<h2 style="margin:0 0 8px 0;font-size:16px;">{_esc(eff_modal_title)}</h2>'
            f'<p style="margin:0 0 14px 0;font-size:12px;color:{theme.muted};">{_esc(eff_modal_body)}</p>'
            '<div style="display:flex;gap:8px;justify-content:flex-end;">'
            '<button type="button" class="btn btn-secondary" data-gt="modal_cancel" '
            f'data-gt-id="modal_cancel" data-gt-role="dialog_button">{_esc(cancel_lbl)}</button>'
            '<button type="button" class="btn btn-primary" data-gt="modal_confirm" '
            f'data-gt-id="modal_confirm" data-gt-role="dialog_button">{_esc(confirm_lbl)}</button>'
            "</div>"
            "</dialog>"
        )

    initials = "".join(p[0] for p in profile.product_name.split()[:2]).upper()
    tooltip_html = (
        ""
        if is_mobile
        else (
            f'<div class="tooltip-pill" role="tooltip" data-gt="tooltip_info" '
            f'data-gt-id="tooltip_info" data-gt-role="tooltip">{_esc(profile.tooltip_text)}</div>'
        )
    )

    alerts_btn_label = "Notifications" if eff_target_low == "alerts (2)" else "Alerts (2)"
    body = f"""
    <div class="app-frame">
      <header class="topnav">
        <div class="topnav-left">
          <button type="button" class="icon-btn" data-gt="btn_sidebar_toggle" data-gt-id="btn_sidebar_toggle" data-gt-role="button">☰</button>
          <div class="avatar" data-gt="brand_logo" data-gt-id="brand_logo" data-gt-role="image" data-gt-type="image">{_esc(initials)}</div>
          <strong style="font-size:14px;">{_esc(profile.product_name)}</strong>
        </div>
        <div class="topnav-right">
          <input class="search-input" type="text" value="status:active" readonly data-gt="global_search" data-gt-id="global_search" data-gt-role="input" />
          <button type="button" class="icon-btn" data-gt="btn_notifications" data-gt-id="btn_notifications" data-gt-role="button">{_esc(alerts_btn_label)}</button>
        </div>
      </header>
      <div class="workspace">
        <aside class="sidebar" data-gt="sidebar_nav" data-gt-id="sidebar_nav" data-gt-role="navigation">
          <div class="nav-brand">{_esc(profile.product_name)}</div>
          {nav_html}
        </aside>
        <main class="main">
          <div class="header-row">
            <div class="title-block">
              <h1 data-gt="page_title" data-gt-id="page_title" data-gt-role="title" data-gt-type="title">{_esc(profile.page_title)}</h1>
              <div class="subtitle" data-gt="page_subtitle" data-gt-id="page_subtitle" data-gt-role="caption" data-gt-type="caption">{_esc(profile.subtitle)}</div>
            </div>
            <span class="badge" data-gt="skin_badge" data-gt-id="skin_badge" data-gt-role="caption" data-gt-type="caption">{_esc(skin.replace("_", " ").title())}</span>
          </div>
          <div class="kpi-grid">{kpi_html}</div>
          <div class="toolbar-row">
            <div class="chip-bar">{chips_html}</div>
            {tooltip_html}
          </div>
          <div class="card">
            <table data-gt="saas_data_table" data-gt-id="saas_data_table" data-gt-role="table" data-gt-type="table">
              <thead><tr>{"".join(th_parts)}</tr></thead>
              <tbody>{"".join(tr_parts)}</tbody>
            </table>
          </div>
          <div style="position:relative;">
            {actions_bar_html}
            {dropdown_html}
          </div>
          {toast_html}
        </main>
      </div>
      {modal_html}
    </div>
    """

    full_html = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"<title>{_esc(profile.page_title)}</title>\n"
        f"<style>{_saas_kit_css(theme, accent=profile.accent_override, is_mobile=is_mobile, vp_w=vp_w, vp_h=vp_h)}</style>\n"
        "</head>\n"
        f"<body>\n{body}\n</body>\n"
        "</html>\n"
    )
    return UIScreenSpec(
        screen_type="dashboard",
        theme_id=theme.theme_id,
        title=profile.page_title,
        subtitle=profile.subtitle,
        brand=profile.product_name,
        fields=fields,
        field_types=field_types,
        actions=actions,
        html=full_html,
        split=norm_split,
        skin=skin,
        viewport_preset=norm_vp,
        overlays=norm_overlays,
        table_cells=tuple(table_cells_list),
        target_label=eff_target_label,
        target_controls=norm_controls,
        disabled_lookalike=bool(disabled_lookalike),
    )


def _wrap_html(theme: UITheme, title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"<title>{_esc(title)}</title>\n"
        f"<style>{_base_css(theme)}</style>\n"
        "</head>\n"
        f"<body>\n{body}\n</body>\n"
        "</html>\n"
    )


def generate_ui_screen_spec(
    spec: SynthSpec,
    *,
    seed: int,
    split: str,
    screen_type: ScreenType | None = None,
    skin: SaasSkin | None = None,
    viewport_preset: UIViewportPreset | None = None,
    overlays: Sequence[str] | None = None,
) -> UIScreenSpec:
    """Deterministically generate one :class:`UIScreenSpec` with split-disjoint CSS theme."""
    rng = random.Random(int(seed))
    extra = spec.extra or {}

    eff_skin = skin or extra.get("skin") or extra.get("saas_skin")
    if isinstance(eff_skin, str) and eff_skin.strip():
        resolved = resolve_saas_skin(eff_skin)
        if resolved is None:
            raise ValueError(f"Unknown SaaS skin: {eff_skin!r}; supported: {SAAS_SKINS}")
        raw_vp = viewport_preset or extra.get("viewport_preset") or extra.get("viewport")
        eff_vp = normalize_viewport_preset(str(raw_vp) if raw_vp else None, default="desktop_1440")
        eff_overlays = overlays if overlays is not None else (extra.get("overlays") or ())
        if isinstance(eff_overlays, str):
            eff_overlays = (eff_overlays,)
        return build_saas_screen_spec(
            skin=resolved,
            seed=int(seed),
            split=split,
            viewport_preset=eff_vp,
            overlays=eff_overlays,
            disabled_lookalike=bool(
                extra.get("disabled_lookalike") or extra.get("disabled_lookalikes")
            ),
            target_label=(
                str(extra["target_label"]).strip()
                if extra.get("target_label") is not None
                else None
            ),
            target_controls=extra.get("target_controls") or (),
            modal_title=extra.get("modal_title"),
            modal_body=extra.get("modal_body"),
            toast_text=extra.get("toast_text"),
            dropdown_options=extra.get("dropdown_options"),
        )

    if screen_type is not None:
        chosen_screen: ScreenType = screen_type
    else:
        raw_screens = extra.get("screen_types")
        if isinstance(raw_screens, Sequence) and not isinstance(raw_screens, str):
            valid = [s for s in raw_screens if s in SCREEN_TYPES]
            chosen_screen = rng.choice(valid) if valid else rng.choice(SCREEN_TYPES)
        else:
            chosen_screen = rng.choice(SCREEN_TYPES)

    theme = select_ui_theme_for_split(split, rng)
    brand = str((spec.field_schema or {}).get("brand") or rng.choice(_BRANDS))

    norm_split = split.strip().lower() or "train"
    if chosen_screen == "dashboard":
        return _build_dashboard(theme, brand, rng, split=norm_split)
    if chosen_screen == "settings":
        return _build_settings(theme, brand, rng, split=norm_split)
    if chosen_screen == "checkout":
        return _build_checkout(theme, brand, rng, split=norm_split)
    return _build_orders(theme, brand, rng, split=norm_split)


def _role_to_layout_label(role: str, field_type: str) -> str | None:
    """Map DOM ``data-gt-role`` / ``data-gt-type`` to canonical ``LAYOUT_LABELS``."""
    ft = field_type.strip().lower()
    if ft in LAYOUT_LABELS:
        return ft
    r = role.strip().lower()
    if r == "title":
        return "title"
    if r == "table":
        return "table"
    if r == "caption":
        return "caption"
    if r == "image":
        return "image"
    if r == "button":
        return "text"
    return None


def validate_ui_readback_and_extract_boxes(
    rendered: RenderedPage,
    screen: UIScreenSpec,
) -> tuple[bool, str | None, int, int, dict[str, Any], list[dict[str, Any]]]:
    """Validate render + DOM readback (rejecting any overflow/offscreen GT) and compute pixel boxes."""
    if rendered.unavailable:
        return False, "browser_unavailable", 0, 0, {}, []
    if not rendered.finished or rendered.errors or not rendered.png:
        return False, "render_failed", 0, 0, {}, []

    try:
        img = Image.open(io.BytesIO(rendered.png))
        png_w, png_h = img.size
        img.load()
    except Exception:
        return False, "invalid_png", 0, 0, {}, []

    if png_w < 200 or png_h < 200:
        return False, "png_too_small", png_w, png_h, {}, []

    try:
        readback = extract_dom_gt_readback(rendered)
    except PageRenderError:
        return False, "invalid_readback", png_w, png_h, {}, []

    vp = readback["viewport"]
    vp_w = float(vp["width"])
    vp_h = float(vp["height"])
    if vp_w <= 0 or vp_h <= 0:
        return False, "invalid_viewport", png_w, png_h, readback, []

    if float(vp["scrollWidth"]) > vp_w + 1.0 or float(vp["scrollHeight"]) > vp_h + 1.0:
        return False, "viewport_overflow", png_w, png_h, readback, []

    elements = readback["elements"]
    if not elements:
        return False, "missing_gt_elements", png_w, png_h, readback, []

    sx = png_w / vp_w
    sy = png_h / vp_h

    seen_field_keys: set[str] = set()
    layout_regions: list[dict[str, Any]] = []

    for el in elements:
        key = str(el.get("key") or "")
        role = str(el.get("role") or "field")
        ftype = str(el.get("field_type") or "string")
        rect = el["rect"]
        rx = float(rect["x"])
        ry = float(rect["y"])
        rw = float(rect["width"])
        rh = float(rect["height"])

        is_mobile_vp = screen.viewport_preset in ("mobile_375", "mobile") or vp_w <= 520
        if not el.get("visible", False):
            # Sidebar nav items are intentionally display:none on 375px mobile layouts.
            if is_mobile_vp and role in ("navigation", "nav_item"):
                continue
            return False, f"hidden_gt:{key}", png_w, png_h, readback, []
        if el.get("overflow", False):
            if not (is_mobile_vp and role in ("input", "table")):
                return False, f"element_overflow:{key}", png_w, png_h, readback, []
        if rw <= 0.0 or rh <= 0.0:
            return False, f"empty_rect:{key}", png_w, png_h, readback, []
        if rx < -0.5 or ry < -0.5 or (rx + rw) > vp_w + 0.5 or (ry + rh) > vp_h + 0.5:
            return False, f"offscreen_gt:{key}", png_w, png_h, readback, []

        if role == "field":
            if not str(el.get("innerText") or "").strip():
                return False, f"empty_field_text:{key}", png_w, png_h, readback, []
            seen_field_keys.add(key)

        layout_label = _role_to_layout_label(role, ftype)
        if layout_label is not None:
            x0 = max(0, min(png_w - 1, int(round(rx * sx))))
            y0 = max(0, min(png_h - 1, int(round(ry * sy))))
            x1 = max(x0 + 1, min(png_w, int(round((rx + rw) * sx))))
            y1 = max(y0 + 1, min(png_h, int(round((ry + rh) * sy))))
            layout_regions.append({"label": layout_label, "bbox": [x0, y0, x1, y1]})

    missing_fields = set(screen.fields.keys()) - seen_field_keys
    if missing_fields:
        return False, "missing_expected_fields", png_w, png_h, readback, []
    if not layout_regions:
        return False, "missing_layout_regions", png_w, png_h, readback, []

    return True, None, png_w, png_h, readback, layout_regions


def _question_leaks_answer(question: str, correct_text: str) -> bool:
    """Return True if ``question`` leaks ``correct_text`` or shares a non-stopword stem."""
    q_low = question.casefold()
    ans_low = correct_text.strip().casefold()
    if not ans_low:
        return True
    if ans_low in q_low:
        return True
    q_words = [w for w in _WORD_RE.findall(q_low) if len(w) >= 3 and w not in _STOPWORDS]
    a_words = [w for w in _WORD_RE.findall(ans_low) if len(w) >= 3 and w not in _STOPWORDS]
    q_stems = {w[:4] for w in q_words if len(w) >= 4}
    q_word_set = set(q_words)
    for aw in a_words:
        if aw in q_word_set:
            return True
        if len(aw) >= 4 and aw[:4] in q_stems:
            return True
    return False


def _pick_button_distractors(
    correct_label: str,
    screen_labels: Sequence[str],
    *,
    exclude: str | None = None,
    rng: random.Random,
) -> list[str]:
    banned = {correct_label.strip().casefold()}
    if exclude is not None:
        banned.add(exclude.strip().casefold())
    out: list[str] = []
    for lbl in screen_labels:
        key = lbl.strip().casefold()
        if lbl.strip() and key not in banned:
            banned.add(key)
            out.append(lbl.strip())
    extras = list(_EXTRA_BUTTON_DISTRACTORS)
    rng.shuffle(extras)
    for lbl in extras:
        if len(out) >= 3:
            break
        key = lbl.strip().casefold()
        if key not in banned:
            banned.add(key)
            out.append(lbl.strip())
    return out[:3]


def _strip_toast_button_suffix(banner_text: str, button_text: str) -> str:
    """Extract the clean notification message from a toast banner's ``innerText``."""
    raw = " ".join(str(banner_text or "").split()).strip()
    btn = " ".join(str(button_text or "").split()).strip()
    if raw and btn and raw.casefold().endswith(btn.casefold()):
        trimmed = raw[: len(raw) - len(btn)].strip()
        if trimmed:
            return trimmed
    return raw


def _build_overlay_ui_mcq_candidates(
    screen: UIScreenSpec,
    *,
    readback: dict[str, Any] | None,
    btn_labels: Sequence[str],
    is_test: bool,
    rng: random.Random,
) -> dict[str, list[tuple[str, str, str, list[str]]]]:
    """Build overlay-aware MCQ candidates for active modal/dropdown/toast/disabled_lookalike UIs."""
    by_template: dict[str, list[tuple[str, str, str, list[str]]]] = {}
    action_by_key = {a.key: a for a in screen.actions}

    modal_confirm_lbl = ""
    modal_cancel_lbl = ""
    dropdown_items: list[tuple[str, float]] = []
    toast_banner_raw = ""
    toast_btn_lbl = ""
    disabled_toolbar_labels: list[str] = []
    enabled_toolbar_labels: list[str] = []
    disabled_lookalike_lbl = ""

    if readback and isinstance(readback.get("elements"), list):
        for el in readback["elements"]:
            if not el.get("visible", True) or el.get("occluded", False):
                continue
            role = str(el.get("role") or "")
            key = str(el.get("key") or el.get("gt_id") or "")
            text = str(el.get("innerText") or el.get("textContent") or "").strip()
            rect = el.get("rect") or {}
            ry = float(rect.get("y", 0.0))
            if role == "dialog_button" and text:
                if key == "modal_confirm":
                    modal_confirm_lbl = text
                elif key == "modal_cancel":
                    modal_cancel_lbl = text
            elif role == "menu_item" and text:
                dropdown_items.append((text, ry))
            elif role == "toast" and text:
                toast_banner_raw = text
            elif role == "toast_button" and text:
                toast_btn_lbl = text
            elif role == "button" and key in action_by_key and text:
                act = action_by_key[key]
                is_dis = bool(
                    el.get("disabled", False)
                    or el.get("aria_disabled", False)
                    or act.disabled
                    or act.aria_disabled
                )
                if is_dis:
                    disabled_toolbar_labels.append(text)
                    if key == "btn_disabled_lookalike":
                        disabled_lookalike_lbl = text
                else:
                    enabled_toolbar_labels.append(text)
    else:
        for act in screen.actions:
            if act.disabled or act.aria_disabled:
                disabled_toolbar_labels.append(act.label)
                if act.key == "btn_disabled_lookalike":
                    disabled_lookalike_lbl = act.label
            else:
                enabled_toolbar_labels.append(act.label)

    # 1. Modal overlay: primary action button on bottom-right of foreground dialog
    if "modal" in screen.overlays and modal_confirm_lbl:
        modal_pool = [
            *([modal_cancel_lbl] if modal_cancel_lbl else []),
            *btn_labels,
        ]
        modal_dists = _pick_button_distractors(modal_confirm_lbl, modal_pool, rng=rng)
        modal_questions = (
            (
                "Inspect the foreground popup window in this screenshot. Which highlighted "
                "control sits at the bottom-right of its footer?",
                "Look at the centered modal overlay in this view. Which filled button is "
                "placed on the far right of its footer?",
            )
            if is_test
            else (
                "Inside the open modal overlay shown in this screenshot, which highlighted "
                "button is the primary choice on the bottom right?",
                "Look at the foreground popup window in this view. Which filled control sits "
                "at the bottom-right corner of its footer?",
            )
        )
        for q_modal in modal_questions:
            by_template.setdefault("modal_primary_action_mcq", []).append(
                ("modal_primary_action_mcq", q_modal, modal_confirm_lbl, modal_dists)
            )

    # 2. Dropdown overlay: topmost active option inside open dropdown menu
    if "dropdown" in screen.overlays and dropdown_items:
        dropdown_items.sort(key=lambda pair: pair[1])
        top_opt = dropdown_items[0][0]
        all_dd_low = {lbl.casefold() for lbl, _ in dropdown_items}
        non_dd_btns = [lbl for lbl in btn_labels if lbl.casefold() not in all_dd_low]
        other_opts = [lbl for lbl, _ in dropdown_items[1:] if lbl.casefold() != top_opt.casefold()]
        dd_dists = _pick_button_distractors(top_opt, [*non_dd_btns, *other_opts], rng=rng)
        dd_questions = (
            (
                "In the open dropdown menu shown in this screenshot, which entry appears "
                "first at the very top?",
                "Look at the expanded floating menu in this view. Which label occupies its "
                "topmost row?",
            )
            if is_test
            else (
                "Look at the floating menu currently expanded over the lower strip. Which "
                "entry sits at the very top?",
                "Inspect the open dropdown panel shown here. Which label appears on its "
                "first row?",
            )
        )
        for q_dd in dd_questions:
            by_template.setdefault("dropdown_active_option_mcq", []).append(
                ("dropdown_active_option_mcq", q_dd, top_opt, dd_dists)
            )

    # 3. Toast overlay: notification message OR custom toast action button
    if "toast" in screen.overlays and (toast_banner_raw or toast_btn_lbl):
        toast_msg = _strip_toast_button_suffix(toast_banner_raw, toast_btn_lbl)
        if toast_btn_lbl and toast_btn_lbl.casefold() != "dismiss":
            toast_btn_pool = ["Dismiss", "Undo", "Retry", "View Details", *btn_labels]
            toast_btn_dists = _pick_button_distractors(toast_btn_lbl, toast_btn_pool, rng=rng)
            q_toast_btn = (
                "Check the dark banner along the bottom of this screenshot. Which control "
                "label sits on its right side?"
                if is_test
                else "Inside the dark banner near the bottom edge, which button label "
                "appears on the right?"
            )
            by_template.setdefault("toast_message_action_mcq", []).append(
                ("toast_message_action_mcq", q_toast_btn, toast_btn_lbl, toast_btn_dists)
            )
        if toast_msg:
            other_toasts = [
                prof.toast_text
                for prof in _SAAS_SKIN_PROFILES.values()
                if prof.toast_text.strip().casefold() != toast_msg.casefold()
            ]
            rng.shuffle(other_toasts)
            toast_msg_dists = other_toasts[:3]
            toast_msg_questions = (
                (
                    "Look at the dark pop-up bar along the bottom of this view. Which "
                    "message appears inside it?",
                    "Inspect the dark bar near the bottom edge of this image. Which line "
                    "is shown inside it?",
                )
                if is_test
                else (
                    "Read the dark banner near the bottom edge of this image. Which line "
                    "does it show?",
                    "Check the dark notification bar at the bottom of this view. Which "
                    "statement is shown there?",
                )
            )
            for q_tm in toast_msg_questions:
                by_template.setdefault("toast_message_action_mcq", []).append(
                    ("toast_message_action_mcq", q_tm, toast_msg, toast_msg_dists)
                )
        if toast_btn_lbl and "toast_message_action_mcq" not in by_template:
            toast_btn_pool = ["Undo", "Retry", "View Details", "Snooze", *btn_labels]
            toast_btn_dists = _pick_button_distractors(toast_btn_lbl, toast_btn_pool, rng=rng)
            q_tb_fb = (
                "Inside the dark bar at the bottom of this view, which right-hand control "
                "is shown?"
            )
            by_template.setdefault("toast_message_action_mcq", []).append(
                ("toast_message_action_mcq", q_tb_fb, toast_btn_lbl, toast_btn_dists)
            )

    # 4. Disabled lookalike vs enabled toolbar controls
    if screen.disabled_lookalike and disabled_toolbar_labels:
        enabled_low = {lbl.casefold() for lbl in enabled_toolbar_labels}
        disabled_low = {lbl.casefold() for lbl in disabled_toolbar_labels}
        # Pick a toolbar button that is ONLY disabled on the toolbar (never duplicated as enabled on toolbar).
        disabled_only = [lbl for lbl in disabled_toolbar_labels if lbl.casefold() not in enabled_low]
        enabled_only = [lbl for lbl in enabled_toolbar_labels if lbl.casefold() not in disabled_low]
        if disabled_only:
            ans_dis = (
                disabled_lookalike_lbl
                if disabled_lookalike_lbl and disabled_lookalike_lbl in disabled_only
                else disabled_only[0]
            )
            # Distractors MUST be strictly enabled (never another disabled button).
            safe_pool = [lbl for lbl in enabled_only if lbl.casefold() != ans_dis.casefold()]
            extra_safe = [
                lbl
                for lbl in _EXTRA_BUTTON_DISTRACTORS
                if lbl.casefold() not in disabled_low and lbl.casefold() != ans_dis.casefold()
            ]
            rng.shuffle(extra_safe)
            dis_dists: list[str] = []
            seen_dis_d: set[str] = {ans_dis.casefold()} | disabled_low
            for cand_lbl in (*safe_pool, *extra_safe):
                if len(dis_dists) >= 3:
                    break
                k_low = cand_lbl.casefold()
                if k_low not in seen_dis_d:
                    seen_dis_d.add(k_low)
                    dis_dists.append(cand_lbl)
            dis_questions = (
                (
                    "Looking at the lower toolbar in this screenshot, which of the four "
                    "listed controls is dimmed and non-interactive?",
                    "Inspect the lower button strip here. Which listed label belongs to a "
                    "faded, locked control?",
                )
                if is_test
                else (
                    "Among the four toolbar buttons listed below, which control is rendered "
                    "in a dimmed, inactive state?",
                    "Look across the lower button strip in this view. Which listed control "
                    "appears faded and locked?",
                )
            )
            for q_dis in dis_questions:
                by_template.setdefault("disabled_vs_enabled_control_mcq", []).append(
                    ("disabled_vs_enabled_control_mcq", q_dis, ans_dis, dis_dists)
                )

    return by_template


def _build_grounded_ui_mcq(
    screen: UIScreenSpec,
    *,
    readback: dict[str, Any] | None,
    is_test: bool,
    rng: random.Random,
    base_meta: dict[str, Any],
    custom_prompt: str | None = None,
) -> UITask | None:
    """Build a visually & positionally grounded DOM-readback UI MCQ with split-disjoint templates."""
    action_by_key = {a.key: a for a in screen.actions}

    # Extract rendered buttons with exact DOM readback geometry (falling back to spec order).
    rendered_buttons: list[tuple[str, str, float, float]] = []
    nav_items: list[tuple[str, bool, float, float]] = []
    panel_items: list[tuple[str, float, float]] = []

    if readback and isinstance(readback.get("elements"), list):
        for el in readback["elements"]:
            role = str(el.get("role") or "")
            key = str(el.get("key") or "")
            ftype = str(el.get("field_type") or "")
            text = str(el.get("innerText") or "").strip()
            rect = el.get("rect") or {}
            rx = float(rect.get("x", 0.0))
            ry = float(rect.get("y", 0.0))
            rh = float(rect.get("height", 0.0))
            cy = ry + rh / 2.0
            if role == "button" and key in action_by_key and text:
                rendered_buttons.append((text, action_by_key[key].style, rx, cy))
            elif role == "nav_item" and text:
                nav_items.append((text, ftype == "nav_active", rx, cy))
            elif role in ("kpi_label", "field_label") and text:
                panel_items.append((text, rx, ry))

    if len(rendered_buttons) >= 2:
        rendered_buttons.sort(key=lambda item: (round(item[3] / 16.0), item[2]))
        buttons_single_row = (
            max(b[3] for b in rendered_buttons) - min(b[3] for b in rendered_buttons) <= 14.0
        )
    else:
        rendered_buttons = [
            (a.label, a.style, float(i * 120), 600.0) for i, a in enumerate(screen.actions)
        ]
        buttons_single_row = len(rendered_buttons) >= 2

    btn_labels = [b[0] for b in rendered_buttons]

    # P1-N6: Prioritize overlay-aware MCQ templates whenever modal/dropdown/toast overlays
    # or disabled_lookalike traps are active on this UI scenario.
    used_overlay_template = False
    chosen_candidate: tuple[str, str, str, list[str]] | None = None
    if screen.overlays or screen.disabled_lookalike:
        overlay_by_tid = _build_overlay_ui_mcq_candidates(
            screen,
            readback=readback,
            btn_labels=btn_labels,
            is_test=is_test,
            rng=rng,
        )
        valid_by_tid: dict[str, list[tuple[str, str, str, list[str]]]] = {}
        for tid, cands in overlay_by_tid.items():
            ok_cands = [
                c for c in cands if len(c[3]) == 3 and not _question_leaks_answer(c[1], c[2])
            ]
            if ok_cands:
                valid_by_tid[tid] = ok_cands

        if valid_by_tid:
            cue = str(custom_prompt or "").strip().lower()
            preferred_tids: list[str] = []
            if cue:
                if re.search(r"\b(modal|dialog|popup|pop-up)\b", cue) and "modal_primary_action_mcq" in valid_by_tid:
                    preferred_tids.append("modal_primary_action_mcq")
                if re.search(r"\b(dropdown|menu|option)\b", cue) and "dropdown_active_option_mcq" in valid_by_tid:
                    preferred_tids.append("dropdown_active_option_mcq")
                if re.search(r"\b(toast|banner|snackbar|notification)\b", cue) and "toast_message_action_mcq" in valid_by_tid:
                    preferred_tids.append("toast_message_action_mcq")
                if (
                    re.search(r"\b(disabled|look[\s_-]*alike|inactive|dimmed)\b", cue)
                    and "disabled_vs_enabled_control_mcq" in valid_by_tid
                ):
                    preferred_tids.append("disabled_vs_enabled_control_mcq")

            if preferred_tids:
                picked_tid = preferred_tids[0]
            else:
                active_overlay_tids = [
                    tid
                    for tid in (
                        "modal_primary_action_mcq",
                        "dropdown_active_option_mcq",
                        "toast_message_action_mcq",
                    )
                    if tid in valid_by_tid
                ]
                if active_overlay_tids:
                    picked_tid = rng.choice(active_overlay_tids)
                else:
                    picked_tid = "disabled_vs_enabled_control_mcq"
            chosen_candidate = valid_by_tid[picked_tid][0]
            used_overlay_template = True

    candidates: list[tuple[str, str, str, list[str]]] = []

    if chosen_candidate is None and not is_test:
        # --- Train / validation templates (strictly disjoint from TEST_UI_MCQ_TEMPLATE_IDS) ---
        if buttons_single_row and len(rendered_buttons) >= 4:
            for idx in range(len(rendered_buttons) - 1):
                anchor = rendered_buttons[idx][0]
                ans = rendered_buttons[idx + 1][0]
                q = (
                    "In this interface screenshot, which control button is positioned "
                    f"immediately to the right of '{anchor}'?"
                )
                dists = _pick_button_distractors(ans, btn_labels, exclude=anchor, rng=rng)
                candidates.append(("train_button_right_of", q, ans, dists))

            ans_left = rendered_buttons[0][0]
            q_left = (
                "In the horizontal strip of controls shown here, which button sits "
                "furthest to the left?"
            )
            dists_left = _pick_button_distractors(ans_left, btn_labels, rng=rng)
            candidates.append(("train_button_leftmost", q_left, ans_left, dists_left))

        primaries = [b[0] for b in rendered_buttons if b[1] == "primary"]
        if len(primaries) == 1 and len(btn_labels) >= 4:
            ans_prim = primaries[0]
            q_prim = (
                "Looking at the bottom control strip in this screenshot, which button uses "
                "the solid primary accent fill?"
            )
            dists_prim = _pick_button_distractors(ans_prim, btn_labels, rng=rng)
            candidates.append(("train_button_primary_accent", q_prim, ans_prim, dists_prim))

        if len(panel_items) >= 4:
            panel_items.sort(key=lambda item: (round(item[2] / 24.0), item[1]))
            all_panel_labels = [p[0] for p in panel_items]
            same_row = max(p[2] for p in panel_items) - min(p[2] for p in panel_items) <= 16.0
            if same_row and len(panel_items) == 4:
                ordinals = ("first", "second", "third", "fourth")
                pos_idx = rng.randrange(4)
                ans_panel = panel_items[pos_idx][0]
                q_panel = (
                    "Across the top horizontal strip of metric tiles, which heading is shown "
                    f"in the {ordinals[pos_idx]} column from the left?"
                )
                dists_panel = [lbl for lbl in all_panel_labels if lbl != ans_panel][:3]
                candidates.append(("train_panel_slot", q_panel, ans_panel, dists_panel))
            else:
                # Two-column grid: top-left (0), top-right (1), second-row-left (2), second-row-right (3).
                slot_names = (
                    "top-left",
                    "top-right",
                    "second-row left",
                    "second-row right",
                )
                pos_idx = rng.randrange(4)
                ans_panel = panel_items[pos_idx][0]
                q_panel = (
                    "Inside the two-column grid shown in this screenshot, which heading "
                    f"occupies the {slot_names[pos_idx]} slot?"
                )
                dists_panel = [lbl for lbl in all_panel_labels if lbl != ans_panel][:3]
                candidates.append(("train_panel_slot", q_panel, ans_panel, dists_panel))

        active_navs = [n[0] for n in nav_items if n[1]]
        all_navs = [n[0] for n in nav_items]
        if len(active_navs) == 1 and len(all_navs) >= 4:
            ans_nav = active_navs[0]
            q_nav = (
                "In the navigation bar of this web interface, which section tab is "
                "currently selected?"
            )
            dists_nav = [n for n in all_navs if n != ans_nav][:3]
            candidates.append(("train_nav_active", q_nav, ans_nav, dists_nav))
    elif chosen_candidate is None:
        # --- Held-out test templates (strictly disjoint from TRAIN_UI_MCQ_TEMPLATE_IDS) ---
        if buttons_single_row and len(rendered_buttons) >= 4:
            for idx in range(1, len(rendered_buttons)):
                anchor = rendered_buttons[idx][0]
                ans = rendered_buttons[idx - 1][0]
                q = (
                    "Inspect the lower toolbar in this screenshot: which button sits "
                    f"directly to the left of '{anchor}'?"
                )
                dists = _pick_button_distractors(ans, btn_labels, exclude=anchor, rng=rng)
                candidates.append(("test_button_left_of", q, ans, dists))

            ans_right = rendered_buttons[-1][0]
            q_right = (
                "Scan the lower toolbar from left to right. Which label belongs to the "
                "rightmost button?"
            )
            dists_right = _pick_button_distractors(ans_right, btn_labels, rng=rng)
            candidates.append(("test_button_rightmost", q_right, ans_right, dists_right))

        dangers = [b[0] for b in rendered_buttons if b[1] == "danger"]
        if len(dangers) == 1 and len(btn_labels) >= 4:
            ans_dang = dangers[0]
            q_dang = (
                "Among the toolbar controls rendered near the bottom, which button carries "
                "the red destructive styling?"
            )
            dists_dang = _pick_button_distractors(ans_dang, btn_labels, rng=rng)
            candidates.append(("test_button_danger_style", q_dang, ans_dang, dists_dang))

        if len(panel_items) >= 4:
            panel_items.sort(key=lambda item: (round(item[2] / 24.0), item[1]))
            all_panel_labels = [p[0] for p in panel_items]
            # Find adjacent same-row pairs directly from DOM readback coordinates.
            row_pairs: list[tuple[str, str]] = []
            for idx in range(len(panel_items) - 1):
                lbl_a, xa, ya = panel_items[idx]
                lbl_b, xb, yb = panel_items[idx + 1]
                if abs(ya - yb) <= 16.0 and xb > xa + 10.0:
                    row_pairs.append((lbl_a, lbl_b))
            if row_pairs:
                anchor_lbl, ans_lbl = rng.choice(row_pairs)
                q_nbr = (
                    f"Locate the heading '{anchor_lbl}' in this screenshot. Which heading "
                    "appears immediately beside it to the right on the same row?"
                )
                dists_nbr = [
                    lbl for lbl in all_panel_labels if lbl not in (ans_lbl, anchor_lbl)
                ]
                for extra_lbl in ("Billing Cycle", "Workspace ID", "Audit Status", "Cluster Zone"):
                    if len(dists_nbr) >= 3:
                        break
                    if extra_lbl not in (ans_lbl, anchor_lbl) and extra_lbl not in dists_nbr:
                        dists_nbr.append(extra_lbl)
                candidates.append(("test_panel_neighbor", q_nbr, ans_lbl, dists_nbr[:3]))

        active_navs = [n[0] for n in nav_items if n[1]]
        all_navs = [n[0] for n in nav_items]
        if len(active_navs) == 1 and len(all_navs) >= 4:
            ans_nav = active_navs[0]
            q_nav = (
                "Check the highlighted menu entry in the application menu. Which view "
                "is active?"
            )
            dists_nav = [n for n in all_navs if n != ans_nav][:3]
            candidates.append(("test_nav_highlighted", q_nav, ans_nav, dists_nav))

    if chosen_candidate is not None:
        template_id, question, correct_text, distractors = chosen_candidate
    else:
        valid_candidates = [
            cand
            for cand in candidates
            if len(cand[3]) == 3 and not _question_leaks_answer(cand[1], cand[2])
        ]
        if not valid_candidates:
            return None

        template_id, question, correct_text, distractors = rng.choice(valid_candidates)
    options = [correct_text, *distractors]
    rng.shuffle(options)
    correct_letter = _OPTION_LETTERS[options.index(correct_text)]

    lines = [
        question,
        "",
        *(f"{letter}) {opt}" for letter, opt in zip(_OPTION_LETTERS, options)),
        "",
        "Answer with a single uppercase letter (A, B, C, or D).",
    ]
    return UITask(
        task_kind="mcq",
        family="ui_action_mcq",
        prompt="\n".join(lines),
        reference=correct_letter,
        kind="choice",
        verifier_id="mcq_vqa.v1",
        metadata={
            **base_meta,
            "options": dict(zip(_OPTION_LETTERS, options)),
            "mcq_template_id": template_id,
            "mcq_split_pool": "test" if is_test else "train",
            "overlay_mcq_active": bool(used_overlay_template),
        },
    )


_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "button",
        "nav_item",
        "input",
        "sort_header",
        "filter_chip",
        "menu_item",
        "dialog_button",
        "toast_button",
    }
)


def extract_ui_grounding_targets(
    readback: dict[str, Any] | None,
    *,
    image_width: int,
    image_height: int,
) -> dict[str, Any]:
    """Partition rendered interactive ``[data-gt-id]`` controls into clickable vs occluded/disabled.

    Strictly excludes occluded elements (via real ``document.elementFromPoint`` stacking checks)
    and ``disabled`` / ``aria-disabled`` elements from ``clickable_targets``.
    """
    if not readback or not isinstance(readback.get("elements"), list):
        return {
            "interactive_elements": [],
            "clickable_targets": [],
            "occluded_targets": [],
            "disabled_targets": [],
            "excluded_occluded_ids": [],
            "excluded_disabled_ids": [],
        }

    vp = readback.get("viewport") or {}
    vp_w = float(vp.get("width") or image_width or 1.0)
    vp_h = float(vp.get("height") or image_height or 1.0)
    sx = float(image_width) / max(1.0, vp_w)
    sy = float(image_height) / max(1.0, vp_h)

    interactive: list[dict[str, Any]] = []
    clickable: list[dict[str, Any]] = []
    occluded_list: list[dict[str, Any]] = []
    disabled_list: list[dict[str, Any]] = []

    for el in readback["elements"]:
        role = str(el.get("role") or "")
        if role not in _INTERACTIVE_ROLES:
            continue
        if not el.get("visible", False):
            continue
        gt_id = str(el.get("gt_id") or el.get("key") or "").strip()
        if not gt_id:
            continue
        rect = el.get("rect") or {}
        rx = float(rect.get("x", 0.0))
        ry = float(rect.get("y", 0.0))
        rw = float(rect.get("width", 0.0))
        rh = float(rect.get("height", 0.0))
        if rw <= 0.0 or rh <= 0.0:
            continue

        x0 = max(0, min(image_width - 1, int(round(rx * sx))))
        y0 = max(0, min(image_height - 1, int(round(ry * sy))))
        x1 = max(x0 + 1, min(image_width, int(round((rx + rw) * sx))))
        y1 = max(y0 + 1, min(image_height, int(round((ry + rh) * sy))))

        is_occluded = bool(el.get("occluded", False))
        is_disabled = bool(el.get("disabled", False))
        is_aria_disabled = bool(el.get("aria_disabled", False))
        center_hit = bool(el.get("center_hit", not is_occluded))
        is_clickable = bool(
            el.get("clickable", not is_occluded and not is_disabled and not is_aria_disabled)
            and not is_occluded
            and not is_disabled
            and not is_aria_disabled
            and center_hit
        )

        entry: dict[str, Any] = {
            "gt_id": gt_id,
            "role": role,
            "label": str(el.get("innerText") or el.get("textContent") or gt_id).strip(),
            "bbox": [x0, y0, x1, y1],
            "visible": True,
            "clickable": is_clickable,
            "occluded": is_occluded,
            "occluding_element_id": el.get("occluding_element_id"),
            "center_hit": center_hit,
            "visible_probe_count": int(el.get("visible_probe_count", 5 if not is_occluded else 0)),
            "disabled": is_disabled,
            "aria_disabled": is_aria_disabled,
        }
        interactive.append(entry)
        if is_occluded:
            occluded_list.append(entry)
        if is_disabled or is_aria_disabled:
            disabled_list.append(entry)
        elif not is_occluded and is_clickable:
            clickable.append(entry)

    return {
        "interactive_elements": interactive,
        "clickable_targets": clickable,
        "occluded_targets": occluded_list,
        "disabled_targets": disabled_list,
        "excluded_occluded_ids": [e["gt_id"] for e in occluded_list],
        "excluded_disabled_ids": [e["gt_id"] for e in disabled_list],
    }


def build_ui_tasks(
    screen: UIScreenSpec,
    *,
    image_width: int,
    image_height: int,
    layout_regions: list[dict[str, Any]],
    seed: int,
    task_types: Sequence[UITaskKind] = UI_TASK_TYPES,
    readback: dict[str, Any] | None = None,
    split: str | None = None,
    custom_prompt: str | None = None,
    target_label: str | None = None,
) -> tuple[UITask, ...]:
    """Build exact ground-truth UI field extraction, layout, MCQ, grounding, and table QA tasks.

    When ``custom_prompt`` is supplied, it is honored for the primary task while preserving
    required JSON schema field keys (for ``fields``) or multiple-choice option blocks (for ``mcq``).
    """
    rng = random.Random(int(seed))
    tasks: list[UITask] = []
    cleaned_custom_prompt = str(custom_prompt or "").strip() or None
    primary_task_kind = task_types[0] if task_types else None

    base_meta: dict[str, Any] = {
        "screen_type": screen.screen_type,
        "theme_id": screen.theme_id,
        "image_width": int(image_width),
        "image_height": int(image_height),
    }
    if screen.skin:
        base_meta["skin"] = screen.skin
    if screen.overlays:
        base_meta["overlays"] = list(screen.overlays)

    if "fields" in task_types:
        key_list = ", ".join(f'"{k}"' for k in screen.fields)
        default_fields_prompt = (
            f"Extract the following structured fields from this {screen.screen_type} web UI "
            f"screenshot as a JSON object with exact keys {key_list}. Return only valid JSON."
        )
        if cleaned_custom_prompt and primary_task_kind == "fields":
            prompt = _ensure_prompt_has_field_keys(
                cleaned_custom_prompt, sorted(screen.fields.keys())
            )
        else:
            prompt = default_fields_prompt
        tasks.append(
            UITask(
                task_kind="fields",
                family="ui_fields",
                prompt=prompt,
                reference=dict(screen.fields),
                kind="fields",
                verifier_id="document_fields.v1",
                metadata={
                    **base_meta,
                    "field_types": dict(screen.field_types),
                },
            )
        )

    if "layout" in task_types:
        labels_present = sorted({str(r["label"]) for r in layout_regions})
        default_layout_prompt = (
            f"Localize the annotated UI elements (title, captions, tables, brand image, and "
            f"action buttons labeled as text) in this {image_width}x{image_height} "
            f"{screen.screen_type} screenshot. Return a JSON array of objects with exact keys "
            f'{{"label", "bbox"}} using labels from {labels_present} and pixel coordinates '
            f"[x0, y0, x1, y1]."
        )
        prompt = (
            compose_framed_prompt(cleaned_custom_prompt, default_layout_prompt)
            if (cleaned_custom_prompt and primary_task_kind == "layout")
            else default_layout_prompt
        )
        tasks.append(
            UITask(
                task_kind="layout",
                family="ui_layout",
                prompt=prompt,
                reference=[{"label": r["label"], "bbox": list(r["bbox"])} for r in layout_regions],
                kind="boxes",
                verifier_id="layout_detection.v1",
                metadata={
                    **base_meta,
                    "layout_policy": LAYOUT_POLICY,
                },
            )
        )

    if "mcq" in task_types and len(screen.actions) >= 4:
        eff_split = (split or screen.split or "").strip().lower()
        is_test = eff_split == "test" if eff_split else (screen.theme_id in TEST_UI_THEMES)
        mcq_task = _build_grounded_ui_mcq(
            screen,
            readback=readback,
            is_test=is_test,
            rng=rng,
            base_meta=base_meta,
            custom_prompt=cleaned_custom_prompt,
        )
        if mcq_task is not None:
            if cleaned_custom_prompt and primary_task_kind == "mcq":
                # R2-F8: Strip any builder-invented A)-D) option lines or inline option
                # blocks before framing so two conflicting option lists can never appear.
                kept_lines: list[str] = []
                for raw_line in cleaned_custom_prompt.splitlines():
                    if re.match(r"^\s*\(?[A-Da-d]\s*[\).:\-]\s+", raw_line):
                        continue
                    if re.match(
                        r"^\s*answer\s+with\s+a\s+single\s+uppercase\s+letter",
                        raw_line,
                        re.IGNORECASE,
                    ):
                        continue
                    kept_lines.append(raw_line)
                stripped_custom = "\n".join(kept_lines).strip()
                if re.search(r"(?:^|\s)[A-Da-d]\)\s+", stripped_custom) and re.search(
                    r"(?:^|\s)[B-Db-d]\)\s+", stripped_custom
                ):
                    inline_match = re.search(r"(?:^|\s)[A-Da-d]\)\s+", stripped_custom)
                    if inline_match is not None:
                        stripped_custom = stripped_custom[: inline_match.start()].strip()
                # W3-P1-2 / W3R2-P1-2: Strip both interrogative ('?') and imperative task-directive
                # sentences from custom MCQ prompts so a builder-supplied directive never stacks
                # above or contradicts the generated overlay MCQ question.
                imperative_mcq_re = re.compile(
                    r"^(?:please\s+)?(?:identify|select|choose|pick|find|determine|report|state|"
                    r"name|specify|indicate|tell|list|click|locate|return|answer|output|reply|"
                    r"extract|read|check|verify)\b",
                    re.IGNORECASE,
                )
                non_question_lines: list[str] = []
                for line in stripped_custom.splitlines():
                    line_s = line.strip()
                    if not line_s:
                        continue
                    kept_segs = [
                        seg.strip()
                        for seg in re.split(r"(?<=[.!?])\s+", line_s)
                        if seg.strip()
                        and "?" not in seg
                        and not imperative_mcq_re.match(seg.strip())
                    ]
                    if kept_segs:
                        non_question_lines.append(" ".join(kept_segs))
                stripped_custom = "\n".join(non_question_lines).strip()
                mcq_prompt = compose_framed_prompt(stripped_custom, mcq_task.prompt)
                mcq_task = replace(mcq_task, prompt=mcq_prompt)
            tasks.append(mcq_task)

    if "grounding" in task_types:
        g_info = extract_ui_grounding_targets(
            readback, image_width=image_width, image_height=image_height
        )
        clickable = g_info["clickable_targets"]
        # Prefer enabled unoccluded buttons (action/dialog/menu/toast controls) with visible labels.
        preferred = [
            c
            for c in clickable
            if c["role"] in ("button", "dialog_button", "menu_item", "toast_button")
            and c["label"]
            and c["gt_id"] != "btn_sidebar_toggle"
        ]
        pool = preferred or clickable
        if pool:
            eff_target_label = str(target_label or screen.target_label or "").strip() or None
            target = None
            if eff_target_label:
                low_target = eff_target_label.casefold()
                exact_hits = [
                    c
                    for c in preferred
                    if str(c.get("label") or "").strip().casefold() == low_target
                ] or [
                    c
                    for c in clickable
                    if str(c.get("label") or "").strip().casefold() == low_target
                ]
                if exact_hits:
                    # Prefer modal/menu/toast foreground controls over background toolbar controls.
                    role_rank = {"dialog_button": 0, "menu_item": 1, "toast_button": 2, "button": 3}
                    exact_hits.sort(key=lambda c: role_rank.get(str(c.get("role") or ""), 9))
                    target = exact_hits[0]
                else:
                    sub_hits = [
                        c
                        for c in pool
                        if low_target in str(c.get("label") or "").strip().casefold()
                    ]
                    if sub_hits:
                        target = sub_hits[0]
            if target is None:
                target = rng.choice(pool)
            default_grounding_prompt = (
                f"Locate the enabled, unoccluded '{target['label']}' control in this "
                f"{image_width}x{image_height} pixels interface screenshot. Return a JSON object "
                f'{{"x": <int px>, "y": <int px>, "bbox": [x1, y1, x2, y2]}} in raw pixel '
                f"coordinates within (0..{image_width}, 0..{image_height}) "
                f"(do NOT use 0-1000 normalized coordinates)."
            )
            prompt = (
                compose_framed_prompt(cleaned_custom_prompt, default_grounding_prompt)
                if (cleaned_custom_prompt and primary_task_kind == "grounding")
                else default_grounding_prompt
            )
            tasks.append(
                UITask(
                    task_kind="grounding",
                    family="ui_grounding",
                    prompt=prompt,
                    reference=list(target["bbox"]),
                    kind="bbox",
                    verifier_id="bbox_grounding.v1",
                    metadata={
                        **base_meta,
                        "target_gt_id": target["gt_id"],
                        "target_label": target["label"],
                        "target_role": target["role"],
                        "excluded_occluded_ids": g_info["excluded_occluded_ids"],
                        "excluded_disabled_ids": g_info["excluded_disabled_ids"],
                        "iou_threshold": 0.5,
                    },
                )
            )

    if "table_qa" in task_types and screen.table_cells:
        ref_cells = [dict(c) for c in screen.table_cells[:8]]
        default_table_prompt = (
            f"Extract the visible table cells from '{screen.title}' as a JSON array of "
            '{"row", "col", "value"} objects.'
        )
        prompt = (
            compose_framed_prompt(cleaned_custom_prompt, default_table_prompt)
            if (cleaned_custom_prompt and primary_task_kind == "table_qa")
            else default_table_prompt
        )
        tasks.append(
            UITask(
                task_kind="table_qa",
                family="ui_table_qa",
                prompt=prompt,
                reference=ref_cells,
                kind="table",
                verifier_id="table_qa.v1",
                metadata={
                    **base_meta,
                    "abs_tol": 0.05,
                    "rel_tol": 0.01,
                },
            )
        )

    return tuple(tasks)


def render_ui_screen(
    screen: UIScreenSpec,
    *,
    seed: int = 0,
    viewport_width: int | None = None,
    viewport_height: int | None = None,
    deadline_seconds: float = 45.0,
    task_types: Sequence[UITaskKind] = UI_TASK_TYPES,
    renderer: Any = None,
    custom_prompt: str | None = None,
) -> tuple[RenderedUIScreen | None, str | None]:
    """Render a :class:`UIScreenSpec` via offline Chromium with DOM GT readback & occlusion checks."""
    preset_w, preset_h = UI_VIEWPORT_PRESETS.get(screen.viewport_preset, (1280, 840))
    vp_w = int(viewport_width if viewport_width is not None else preset_w)
    vp_h = int(viewport_height if viewport_height is not None else preset_h)

    if renderer is not None and hasattr(renderer, "render_page"):
        rendered = renderer.render_page(
            screen.html,
            width=vp_w,
            height=vp_h,
            seed=seed,
            deadline_seconds=deadline_seconds,
            readback=DOM_GT_READBACK_JS,
        )
    elif callable(renderer):
        rendered = renderer(
            screen.html,
            width=vp_w,
            height=vp_h,
            seed=seed,
            deadline_seconds=deadline_seconds,
            readback=DOM_GT_READBACK_JS,
        )
    elif vp_w < 500 or vp_w >= 1400 or screen.viewport_preset in ("desktop_1440", "desktop", "mobile_375", "mobile"):
        from ..document.render import ChromiumPagePool  # noqa: PLC0415

        with ChromiumPagePool() as pool:
            rendered = pool.render_page(
                screen.html,
                width=vp_w,
                height=vp_h,
                seed=seed,
                deadline_seconds=deadline_seconds,
                readback=DOM_GT_READBACK_JS,
            )
    else:
        rendered = render_page(
            screen.html,
            width=vp_w,
            height=vp_h,
            seed=seed,
            deadline_seconds=deadline_seconds,
            readback=DOM_GT_READBACK_JS,
        )
    ok, reason, png_w, png_h, readback, regions = validate_ui_readback_and_extract_boxes(
        rendered, screen
    )
    if not ok:
        return None, reason or "ui_validation_failed"

    grounding = extract_ui_grounding_targets(readback, image_width=png_w, image_height=png_h)
    tasks = build_ui_tasks(
        screen,
        image_width=png_w,
        image_height=png_h,
        layout_regions=regions,
        seed=seed ^ 0x5A5A5A5A,
        task_types=task_types,
        readback=readback,
        split=screen.split,
        custom_prompt=custom_prompt,
    )
    if not tasks:
        return None, "no_ui_tasks"

    return (
        RenderedUIScreen(
            screen=screen,
            png=rendered.png,
            image_width=png_w,
            image_height=png_h,
            readback=readback,
            layout_regions=regions,
            tasks=tasks,
            grounding=grounding,
        ),
        None,
    )


def get_ui_theme(theme_id: str) -> UITheme:
    """Return the :class:`UITheme` for ``theme_id``."""
    return UI_THEMES[theme_id]


__all__ = [
    "ALL_UI_TASK_TYPES",
    "OVERLAY_UI_MCQ_TEMPLATE_IDS",
    "SAAS_SKINS",
    "SCREEN_TYPES",
    "TEST_UI_MCQ_TEMPLATE_IDS",
    "TEST_UI_THEMES",
    "TRAIN_UI_MCQ_TEMPLATE_IDS",
    "TRAIN_UI_THEMES",
    "UI_TASK_TYPES",
    "UI_THEMES",
    "UI_VIEWPORT_PRESETS",
    "RenderedUIScreen",
    "SaasSkin",
    "ScreenType",
    "UIActionSpec",
    "UIScreenSpec",
    "UITask",
    "UITaskKind",
    "UITheme",
    "UIViewportPreset",
    "build_saas_screen_spec",
    "build_ui_tasks",
    "extract_ui_grounding_targets",
    "generate_ui_screen_spec",
    "get_ui_theme",
    "normalize_viewport_preset",
    "render_ui_screen",
    "resolve_saas_skin",
    "select_ui_theme_for_split",
    "validate_ui_readback_and_extract_boxes",
]
