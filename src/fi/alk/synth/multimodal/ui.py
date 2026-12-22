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
from collections.abc import Sequence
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
from ..spec import SynthSpec

ScreenType = Literal["dashboard", "settings", "checkout", "orders"]
UITaskKind = Literal["fields", "layout", "mcq"]

SCREEN_TYPES: tuple[ScreenType, ...] = ("dashboard", "settings", "checkout", "orders")
UI_TASK_TYPES: tuple[UITaskKind, ...] = ("fields", "layout", "mcq")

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


@dataclass(frozen=True)
class UITask:
    """One ground-truth task derived from a verified rendered UI screen."""

    task_kind: UITaskKind
    family: str
    prompt: str
    reference: Any
    kind: Literal["fields", "boxes", "choice"]
    verifier_id: Literal["document_fields.v1", "layout_detection.v1", "mcq_vqa.v1"]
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
        f'data-gt="nav_tab_{idx}" data-gt-role="nav_item" '
        f'data-gt-type="{"nav_active" if t.lower() == active_tab else "nav_inactive"}">'
        f"{_esc(t)}</div>"
        for idx, t in enumerate(tabs)
    )
    initials = "".join(part[0] for part in brand.split()[:2]).upper()
    return (
        '<aside class="nav">'
        f'<div class="nav-brand">'
        f'<div class="avatar" data-gt="brand_logo" data-gt-role="image" data-gt-type="image">{_esc(initials)}</div>'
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
        btns.append(
            f'<div class="{cls}" role="button" data-gt="{_esc(act.key)}" '
            f'data-gt-role="button" data-gt-type="text">{_esc(act.label)}</div>'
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


def _wrap_html(theme: UITheme, title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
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
) -> UIScreenSpec:
    """Deterministically generate one :class:`UIScreenSpec` with split-disjoint CSS theme."""
    rng = random.Random(int(seed))
    extra = spec.extra or {}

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

        if not el.get("visible", False):
            return False, f"hidden_gt:{key}", png_w, png_h, readback, []
        if el.get("overflow", False):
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


def _build_grounded_ui_mcq(
    screen: UIScreenSpec,
    *,
    readback: dict[str, Any] | None,
    is_test: bool,
    rng: random.Random,
    base_meta: dict[str, Any],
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
    candidates: list[tuple[str, str, str, list[str]]] = []

    if not is_test:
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
    else:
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
        },
    )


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
) -> tuple[UITask, ...]:
    """Build exact ground-truth UI field extraction, layout localization, and grounded MCQ tasks."""
    rng = random.Random(int(seed))
    tasks: list[UITask] = []

    base_meta = {
        "screen_type": screen.screen_type,
        "theme_id": screen.theme_id,
        "image_width": int(image_width),
        "image_height": int(image_height),
    }

    if "fields" in task_types:
        key_list = ", ".join(f'"{k}"' for k in screen.fields)
        prompt = (
            f"Extract the following structured fields from this {screen.screen_type} web UI "
            f"screenshot as a JSON object with exact keys {key_list}. Return only valid JSON."
        )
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
        prompt = (
            f"Localize the annotated UI elements (title, captions, tables, brand image, and "
            f"action buttons labeled as text) in this {image_width}x{image_height} "
            f"{screen.screen_type} screenshot. Return a JSON array of objects with exact keys "
            f'{{"label", "bbox"}} using labels from {labels_present} and pixel coordinates '
            f"[x0, y0, x1, y1]."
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
        )
        if mcq_task is not None:
            tasks.append(mcq_task)

    return tuple(tasks)


def render_ui_screen(
    screen: UIScreenSpec,
    *,
    seed: int = 0,
    viewport_width: int = 1280,
    viewport_height: int = 840,
    deadline_seconds: float = 45.0,
    task_types: Sequence[UITaskKind] = UI_TASK_TYPES,
) -> tuple[RenderedUIScreen | None, str | None]:
    """Render a :class:`UIScreenSpec` via offline Chromium with DOM GT readback & overflow checks."""
    rendered = render_page(
        screen.html,
        width=viewport_width,
        height=viewport_height,
        seed=seed,
        deadline_seconds=deadline_seconds,
        readback=DOM_GT_READBACK_JS,
    )
    ok, reason, png_w, png_h, readback, regions = validate_ui_readback_and_extract_boxes(
        rendered, screen
    )
    if not ok:
        return None, reason or "ui_validation_failed"

    tasks = build_ui_tasks(
        screen,
        image_width=png_w,
        image_height=png_h,
        layout_regions=regions,
        seed=seed ^ 0x5A5A5A5A,
        task_types=task_types,
        readback=readback,
        split=screen.split,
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
        ),
        None,
    )


def get_ui_theme(theme_id: str) -> UITheme:
    """Return the :class:`UITheme` for ``theme_id``."""
    return UI_THEMES[theme_id]


__all__ = [
    "SCREEN_TYPES",
    "TEST_UI_MCQ_TEMPLATE_IDS",
    "TEST_UI_THEMES",
    "TRAIN_UI_MCQ_TEMPLATE_IDS",
    "TRAIN_UI_THEMES",
    "UI_TASK_TYPES",
    "UI_THEMES",
    "RenderedUIScreen",
    "ScreenType",
    "UIActionSpec",
    "UIScreenSpec",
    "UITask",
    "UITaskKind",
    "UITheme",
    "build_ui_tasks",
    "generate_ui_screen_spec",
    "get_ui_theme",
    "render_ui_screen",
    "select_ui_theme_for_split",
    "validate_ui_readback_and_extract_boxes",
]
