"""On-demand procedural SQL / data-pipeline debugging environment (``sqlfix``).

Zero external dependencies (pure stdlib ``sqlite3``). Generates deterministic seeded SQLite
analytics schemas, realistic buggy SQL/dbt-style queries across 4 bug classes:
1. ``join_fanout`` — 1:N join multiplying order-level metrics before aggregation
2. ``null_semantics`` — ``!=`` / ``NOT IN`` / ``AVG`` silently mishandling SQL ``NULL``
3. ``date_window_off_by_one`` — ``BETWEEN`` / inclusive-exclusive boundary bug on timestamps
4. ``timezone_shift`` — UTC vs local timezone day-boundary bucketing bug

Preserves strict INV-2 isolation: ``oracle_sql`` and canonical expected result sets
(``expected_columns``, ``expected_rows``) live exclusively in ``suite_release.tar.gz`` and
never appear in ``environment_release.tar.gz``, agent prompts, or verdict reasons.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ...bench._errors import BenchError
from ...bench.runner_protocol import (
    VERIFICATION_MODE_BUNDLED_SUITE,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
)
from ...bench.tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    _write_reproducible_tar_gz,
    safe_task_slug,
)
from ...bench.world_observation import WorldObservation
from ...harness.corpora._verdict_sqlfix import (
    DEFAULT_SQL_FLOAT_TOL,
    SqlSandboxError,
    execute_readonly_sqlite,
    sqlfix_result_verifier,
)
from ...harness.corpora.verdict import PredictionRecord
from ...harness.terminal_verdict import Status
from ..quality import QualityStats
from .factory import (
    DIFFICULTY_TIERS,
    PROCEDURAL_UPSTREAM_REVISION,
    ProceduralBatch,
    count_splits,
    count_tiers,
    derive_seed,
    normalize_difficulty,
    plan_procedural_splits,
    plan_tier_sequence,
    resolve_seal_secret,
    validate_count_and_splits,
)

RUNNER_KIND_SQLFIX: str = "sqlfix"
WORLD_RUNTIME_SQLFIX: str = "sqlfix_sqlite_world"
GRADER_KIND_SQLFIX: str = "sqlfix_result_verifier"

SQLFIX_BUG_CLASSES: tuple[str, ...] = (
    "join_fanout",
    "null_semantics",
    "date_window_off_by_one",
    "timezone_shift",
)
_BUG_CLASS_ALIASES: dict[str, str] = {
    "date_window": "date_window_off_by_one",
}
SQLFIX_MAX_BUGGY_BASELINE_SCORE: float = 0.50

_SEGMENTS: tuple[str, ...] = ("enterprise", "midmarket", "smb", "consumer")
_REGIONS: tuple[str, ...] = ("americas", "emea", "apac", "latam")
_CATEGORIES: tuple[str, ...] = ("compute", "storage", "analytics", "support", "security")
_PROMO_CODES: tuple[str, ...] = ("SPRING15", "VIP20", "LAUNCH10", "PARTNER5")
_TIMEZONE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Asia/Kolkata (IST, UTC+05:30)", "'+5 hours', '+30 minutes'", "+05:30"),
    ("Asia/Tokyo (JST, UTC+09:00)", "'+9 hours'", "+09:00"),
    ("America/Los_Angeles (PST, UTC-08:00)", "'-8 hours'", "-08:00"),
    ("America/New_York (EST, UTC-05:00)", "'-5 hours'", "-05:00"),
)
_TIER_ROW_SCALE: dict[str, int] = {"easy": 18, "medium": 32, "hard": 50}


def _sql_quote(value: str | None) -> str:
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def _build_join_fanout_task(
    rng: random.Random, *, tier: str
) -> dict[str, Any]:
    """Generate a 1:N join fan-out bug where joining order_items inflates order totals."""
    n_orders = _TIER_ROW_SCALE[tier]
    n_customers = max(6, n_orders // 3)
    group_col = "segment" if rng.random() < 0.5 else "region"
    metric_col = "total_amount" if tier != "hard" else rng.choice(("total_amount", "shipping_fee"))
    metric_label = "total_order_revenue" if metric_col == "total_amount" else "total_shipping_revenue"

    ddl_sql = (
        "CREATE TABLE customers (\n"
        "    customer_id INTEGER PRIMARY KEY,\n"
        "    name TEXT NOT NULL,\n"
        "    segment TEXT NOT NULL,\n"
        "    region TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE orders (\n"
        "    order_id INTEGER PRIMARY KEY,\n"
        "    customer_id INTEGER NOT NULL,\n"
        "    order_date TEXT NOT NULL,\n"
        "    total_amount REAL NOT NULL,\n"
        "    shipping_fee REAL NOT NULL,\n"
        "    status TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE order_items (\n"
        "    item_id INTEGER PRIMARY KEY,\n"
        "    order_id INTEGER NOT NULL,\n"
        "    category TEXT NOT NULL,\n"
        "    qty INTEGER NOT NULL,\n"
        "    unit_price REAL NOT NULL\n"
        ");\n"
    )

    def _populate_seed(seed_rng: random.Random, *, extra_orders: int = 0) -> str:
        eff_orders = n_orders + extra_orders
        seed_lines: list[str] = []
        for cid in range(1, n_customers + 1):
            seg = _SEGMENTS[(cid - 1) % len(_SEGMENTS)]
            reg = _REGIONS[(cid - 1) % len(_REGIONS)]
            seed_lines.append(
                f"INSERT INTO customers VALUES ({cid}, {_sql_quote(f'Customer {cid}')}, "
                f"{_sql_quote(seg)}, {_sql_quote(reg)});"
            )

        item_id = 1
        base_dt = datetime(2026, 2, 1)
        for oid in range(1, eff_orders + 1):
            cid = seed_rng.randint(1, n_customers)
            odate = (base_dt + timedelta(days=seed_rng.randint(0, 27))).strftime("%Y-%m-%d")
            status = "completed" if seed_rng.random() < 0.80 else "cancelled"
            n_items = seed_rng.randint(2, 4) if (oid % 2 == 0) else 1
            item_rows: list[tuple[str, int, float]] = []
            subtotal = 0.0
            for _ in range(n_items):
                cat = seed_rng.choice(_CATEGORIES)
                qty = seed_rng.randint(1, 5)
                price = round(seed_rng.uniform(15.0, 120.0), 2)
                subtotal += qty * price
                item_rows.append((cat, qty, price))
            shipping = round(seed_rng.uniform(5.0, 35.0), 2)
            total_amt = round(subtotal + shipping, 2)
            seed_lines.append(
                f"INSERT INTO orders VALUES ({oid}, {cid}, {_sql_quote(odate)}, "
                f"{total_amt:.2f}, {shipping:.2f}, {_sql_quote(status)});"
            )
            for cat, qty, price in item_rows:
                seed_lines.append(
                    f"INSERT INTO order_items VALUES ({item_id}, {oid}, {_sql_quote(cat)}, "
                    f"{qty}, {price:.2f});"
                )
                item_id += 1
        return "\n".join(seed_lines) + "\n"

    visible_seed_sql = _populate_seed(rng, extra_orders=0)
    hidden_rng = random.Random(rng.getrandbits(64) ^ 0x5A17C0DE)
    hidden_seed_sql = _populate_seed(hidden_rng, extra_orders=4)

    buggy_sql = (
        f"SELECT\n"
        f"    c.{group_col},\n"
        f"    ROUND(SUM(o.{metric_col}), 2) AS {metric_label},\n"
        f"    SUM(oi.qty) AS total_units\n"
        f"FROM customers c\n"
        f"JOIN orders o ON o.customer_id = c.customer_id\n"
        f"JOIN order_items oi ON oi.order_id = o.order_id\n"
        f"WHERE o.status = 'completed'\n"
        f"GROUP BY c.{group_col}\n"
        f"ORDER BY c.{group_col} ASC;"
    )

    oracle_sql = (
        f"WITH item_agg AS (\n"
        f"    SELECT order_id, SUM(qty) AS order_units\n"
        f"    FROM order_items\n"
        f"    GROUP BY order_id\n"
        f")\n"
        f"SELECT\n"
        f"    c.{group_col},\n"
        f"    ROUND(SUM(o.{metric_col}), 2) AS {metric_label},\n"
        f"    SUM(ia.order_units) AS total_units\n"
        f"FROM customers c\n"
        f"JOIN orders o ON o.customer_id = c.customer_id\n"
        f"JOIN item_agg ia ON ia.order_id = o.order_id\n"
        f"WHERE o.status = 'completed'\n"
        f"GROUP BY c.{group_col}\n"
        f"ORDER BY c.{group_col} ASC;"
    )

    metric_desc = (
        "total order revenue (`orders.total_amount`)"
        if metric_col == "total_amount"
        else "total shipping revenue (`orders.shipping_fee`)"
    )
    spec = (
        f"Report {metric_desc}, rounded to 2 decimal places as `{metric_label}`, and total item quantity "
        f"(`order_items.qty`) as `total_units` per customer `{group_col}` for completed orders. "
        f"Return exact columns `({group_col}, {metric_label}, total_units)` ordered by `{group_col}` ascending."
    )
    return {
        "bug_class": "join_fanout",
        "ddl_sql": ddl_sql,
        "seed_sql": visible_seed_sql,
        "hidden_seed_sql": hidden_seed_sql,
        "buggy_sql": buggy_sql,
        "oracle_sql": oracle_sql,
        "business_spec": spec,
        "order_sensitive": True,
    }


def _build_null_semantics_task(
    rng: random.Random, *, tier: str
) -> dict[str, Any]:
    """Generate a SQL NULL semantics bug (``!=`` dropping NULLs, ``NOT IN`` with NULL, or ``AVG``)."""
    n_orders = _TIER_ROW_SCALE[tier]
    n_customers = max(8, n_orders // 3)
    use_not_in_variant = tier == "hard" or (tier == "medium" and rng.random() < 0.5)

    ddl_sql = (
        "CREATE TABLE customers (\n"
        "    customer_id INTEGER PRIMARY KEY,\n"
        "    name TEXT NOT NULL,\n"
        "    segment TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE orders (\n"
        "    order_id INTEGER PRIMARY KEY,\n"
        "    customer_id INTEGER NOT NULL,\n"
        "    promo_code TEXT,\n"
        "    amount REAL NOT NULL,\n"
        "    discount_pct REAL,\n"
        "    status TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE excluded_accounts (\n"
        "    entry_id INTEGER PRIMARY KEY,\n"
        "    customer_id INTEGER,\n"
        "    reason TEXT NOT NULL\n"
        ");\n"
    )

    def _populate_seed(seed_rng: random.Random, *, extra_orders: int = 0) -> str:
        eff_orders = n_orders + extra_orders
        seed_lines: list[str] = []
        for cid in range(1, n_customers + 1):
            seg = _SEGMENTS[(cid - 1) % len(_SEGMENTS)]
            seed_lines.append(
                f"INSERT INTO customers VALUES ({cid}, {_sql_quote(f'Account {cid}')}, {_sql_quote(seg)});"
            )

        excluded_cid = n_customers
        seed_lines.append(
            f"INSERT INTO excluded_accounts VALUES (1, {excluded_cid}, 'fraud_hold');"
        )
        seed_lines.append(
            "INSERT INTO excluded_accounts VALUES (2, NULL, 'pending_audit_unassigned');"
        )

        for oid in range(1, eff_orders + 1):
            cid = seed_rng.randint(1, n_customers)
            r = seed_rng.random()
            if r < 0.45:
                promo = None
                disc = None
            elif r < 0.65:
                promo = "INTERNAL"
                disc = 100.0
            else:
                promo = seed_rng.choice(_PROMO_CODES)
                disc = float(seed_rng.choice((5, 10, 15, 20)))
            amt = round(seed_rng.uniform(40.0, 450.0), 2)
            status = "completed" if seed_rng.random() < 0.85 else "refunded"
            disc_sql = "NULL" if disc is None else f"{disc:.1f}"
            seed_lines.append(
                f"INSERT INTO orders VALUES ({oid}, {cid}, {_sql_quote(promo)}, "
                f"{amt:.2f}, {disc_sql}, {_sql_quote(status)});"
            )
        return "\n".join(seed_lines) + "\n"

    visible_seed_sql = _populate_seed(rng, extra_orders=0)
    hidden_rng = random.Random(rng.getrandbits(64) ^ 0x5A17C0DE)
    hidden_seed_sql = _populate_seed(hidden_rng, extra_orders=4)

    if use_not_in_variant:
        buggy_sql = (
            "SELECT\n"
            "    c.segment,\n"
            "    COUNT(*) AS order_count,\n"
            "    ROUND(SUM(o.amount), 2) AS net_revenue\n"
            "FROM orders o\n"
            "JOIN customers c ON c.customer_id = o.customer_id\n"
            "WHERE o.status = 'completed'\n"
            "  AND o.promo_code != 'INTERNAL'\n"
            "  AND o.customer_id NOT IN (SELECT customer_id FROM excluded_accounts)\n"
            "GROUP BY c.segment\n"
            "ORDER BY c.segment ASC;"
        )
        oracle_sql = (
            "SELECT\n"
            "    c.segment,\n"
            "    COUNT(*) AS order_count,\n"
            "    ROUND(SUM(o.amount), 2) AS net_revenue\n"
            "FROM orders o\n"
            "JOIN customers c ON c.customer_id = o.customer_id\n"
            "WHERE o.status = 'completed'\n"
            "  AND (o.promo_code IS NULL OR o.promo_code != 'INTERNAL')\n"
            "  AND NOT EXISTS (\n"
            "      SELECT 1 FROM excluded_accounts e\n"
            "      WHERE e.customer_id = o.customer_id\n"
            "  )\n"
            "GROUP BY c.segment\n"
            "ORDER BY c.segment ASC;"
        )
        spec = (
            "Report external completed-order volume (`order_count`) and rounded (2 decimal places) revenue "
            "(`net_revenue`) per customer `segment`. Exclude internal promo orders (`promo_code = 'INTERNAL'`) "
            "and exclude any customer whose `customer_id` appears in `excluded_accounts`; regular non-promotional "
            "customer orders are external revenue and belong in the totals. "
            "Return exact columns `(segment, order_count, net_revenue)` ordered by `segment` ascending."
        )
    else:
        buggy_sql = (
            "SELECT\n"
            "    c.segment,\n"
            "    COUNT(*) AS order_count,\n"
            "    ROUND(SUM(o.amount), 2) AS net_revenue,\n"
            "    ROUND(AVG(o.discount_pct), 2) AS avg_discount_pct\n"
            "FROM orders o\n"
            "JOIN customers c ON c.customer_id = o.customer_id\n"
            "WHERE o.status = 'completed'\n"
            "  AND o.promo_code != 'INTERNAL'\n"
            "GROUP BY c.segment\n"
            "ORDER BY c.segment ASC;"
        )
        oracle_sql = (
            "SELECT\n"
            "    c.segment,\n"
            "    COUNT(*) AS order_count,\n"
            "    ROUND(SUM(o.amount), 2) AS net_revenue,\n"
            "    ROUND(AVG(COALESCE(o.discount_pct, 0.0)), 2) AS avg_discount_pct\n"
            "FROM orders o\n"
            "JOIN customers c ON c.customer_id = o.customer_id\n"
            "WHERE o.status = 'completed'\n"
            "  AND (o.promo_code IS NULL OR o.promo_code != 'INTERNAL')\n"
            "GROUP BY c.segment\n"
            "ORDER BY c.segment ASC;"
        )
        spec = (
            "Report external completed-order volume (`order_count`), rounded (2 decimal places) revenue "
            "(`net_revenue`), and effective average discount percentage (`avg_discount_pct`, rounded to "
            "2 decimal places across all included orders, where non-discounted orders carry a 0% discount) "
            "per customer `segment`. Exclude internal promo orders (`promo_code = 'INTERNAL'`); regular "
            "non-promotional customer orders belong in the report. "
            "Return exact columns `(segment, order_count, net_revenue, avg_discount_pct)` ordered by `segment` ascending."
        )

    return {
        "bug_class": "null_semantics",
        "ddl_sql": ddl_sql,
        "seed_sql": visible_seed_sql,
        "hidden_seed_sql": hidden_seed_sql,
        "buggy_sql": buggy_sql,
        "oracle_sql": oracle_sql,
        "business_spec": spec,
        "order_sensitive": True,
    }


def _build_date_window_task(
    rng: random.Random, *, tier: str
) -> dict[str, Any]:
    """Generate a date-window off-by-one boundary bug on ISO-8601 timestamp strings."""
    n_rows = _TIER_ROW_SCALE[tier]
    month = rng.choice((1, 3, 5, 7, 8, 10))
    start_str = f"2026-{month:02d}-01"
    end_day_str = f"2026-{month:02d}-31"
    next_month_str = f"2026-{month + 1:02d}-01"

    ddl_sql = (
        "CREATE TABLE accounts (\n"
        "    account_id INTEGER PRIMARY KEY,\n"
        "    region TEXT NOT NULL,\n"
        "    plan TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE payments (\n"
        "    payment_id INTEGER PRIMARY KEY,\n"
        "    account_id INTEGER NOT NULL,\n"
        "    paid_at TEXT NOT NULL,\n"
        "    amount_usd REAL NOT NULL,\n"
        "    status TEXT NOT NULL\n"
        ");\n"
    )

    n_accounts = max(8, n_rows // 3)
    boundary_timestamps = [
        f"{start_str} 00:00:00",
        f"{end_day_str} 04:30:00",
        f"{end_day_str} 09:15:00",
        f"{end_day_str} 18:42:10",
        f"{end_day_str} 23:59:59",
        f"{next_month_str} 00:00:00",
        f"{next_month_str} 01:10:00",
    ]

    def _populate_seed(seed_rng: random.Random, *, extra_rows: int = 0) -> str:
        eff_rows = n_rows + extra_rows
        seed_lines: list[str] = []
        for aid in range(1, n_accounts + 1):
            reg = _REGIONS[(aid - 1) % len(_REGIONS)]
            plan = seed_rng.choice(("starter", "growth", "scale"))
            seed_lines.append(
                f"INSERT INTO accounts VALUES ({aid}, {_sql_quote(reg)}, {_sql_quote(plan)});"
            )

        pid = 1
        # Guarantee boundary timestamps on start midnight, end-of-month intraday, and next-month midnight!
        for ts in boundary_timestamps:
            aid = ((pid - 1) % n_accounts) + 1
            amt = round(seed_rng.uniform(100.0, 950.0), 2)
            seed_lines.append(
                f"INSERT INTO payments VALUES ({pid}, {aid}, {_sql_quote(ts)}, {amt:.2f}, 'settled');"
            )
            pid += 1

        base_start = datetime(2026, month, 1)
        for _ in range(max(8, eff_rows - len(boundary_timestamps))):
            aid = seed_rng.randint(1, n_accounts)
            day_off = seed_rng.randint(-3, 33)
            dt = base_start + timedelta(
                days=day_off,
                hours=seed_rng.randint(0, 23),
                minutes=seed_rng.randint(0, 59),
                seconds=seed_rng.randint(0, 59),
            )
            amt = round(seed_rng.uniform(50.0, 800.0), 2)
            status = "settled" if seed_rng.random() < 0.85 else "failed"
            seed_lines.append(
                f"INSERT INTO payments VALUES ({pid}, {aid}, "
                f"{_sql_quote(dt.strftime('%Y-%m-%d %H:%M:%S'))}, {amt:.2f}, {_sql_quote(status)});"
            )
            pid += 1
        return "\n".join(seed_lines) + "\n"

    visible_seed_sql = _populate_seed(rng, extra_rows=0)
    hidden_rng = random.Random(rng.getrandbits(64) ^ 0x5A17C0DE)
    hidden_seed_sql = _populate_seed(hidden_rng, extra_rows=4)

    buggy_where = f"p.paid_at BETWEEN '{start_str}' AND '{end_day_str}'"

    buggy_sql = (
        "SELECT\n"
        "    a.region,\n"
        "    COUNT(*) AS payment_count,\n"
        "    ROUND(SUM(p.amount_usd), 2) AS settled_usd\n"
        "FROM payments p\n"
        "JOIN accounts a ON a.account_id = p.account_id\n"
        "WHERE p.status = 'settled'\n"
        f"  AND {buggy_where}\n"
        "GROUP BY a.region\n"
        "ORDER BY a.region ASC;"
    )
    oracle_sql = (
        "SELECT\n"
        "    a.region,\n"
        "    COUNT(*) AS payment_count,\n"
        "    ROUND(SUM(p.amount_usd), 2) AS settled_usd\n"
        "FROM payments p\n"
        "JOIN accounts a ON a.account_id = p.account_id\n"
        "WHERE p.status = 'settled'\n"
        f"  AND p.paid_at >= '{start_str} 00:00:00'\n"
        f"  AND p.paid_at < '{next_month_str} 00:00:00'\n"
        "GROUP BY a.region\n"
        "ORDER BY a.region ASC;"
    )
    month_name = datetime(2026, month, 1).strftime("%B %Y")
    spec = (
        f"Report settled payment count (`payment_count`) and rounded (2 decimal places) settled amount "
        f"(`settled_usd`) per account `region` for the calendar month of {month_name} (`2026-{month:02d}`). "
        f"Return exact columns `(region, payment_count, settled_usd)` ordered by `region` ascending."
    )
    return {
        "bug_class": "date_window_off_by_one",
        "ddl_sql": ddl_sql,
        "seed_sql": visible_seed_sql,
        "hidden_seed_sql": hidden_seed_sql,
        "buggy_sql": buggy_sql,
        "oracle_sql": oracle_sql,
        "business_spec": spec,
        "order_sensitive": True,
    }


def _build_timezone_shift_task(
    rng: random.Random, *, tier: str
) -> dict[str, Any]:
    """Generate a UTC vs local-timezone day-boundary bucketing bug."""
    n_rows = _TIER_ROW_SCALE[tier]
    tz_label, sqlite_modifiers, tz_offset_str = rng.choice(_TIMEZONE_SPECS)
    is_positive_offset = tz_offset_str.startswith("+")

    ddl_sql = (
        "CREATE TABLE merchants (\n"
        "    merchant_id INTEGER PRIMARY KEY,\n"
        "    name TEXT NOT NULL,\n"
        "    city TEXT NOT NULL\n"
        ");\n"
        "CREATE TABLE transactions (\n"
        "    tx_id INTEGER PRIMARY KEY,\n"
        "    merchant_id INTEGER NOT NULL,\n"
        "    created_at_utc TEXT NOT NULL,\n"
        "    amount REAL NOT NULL,\n"
        "    status TEXT NOT NULL\n"
        ");\n"
    )

    base_day = datetime(2026, rng.randint(2, 9), rng.randint(5, 18))

    def _populate_seed(seed_rng: random.Random, *, extra_rows: int = 0) -> str:
        eff_rows = n_rows + extra_rows
        seed_lines: list[str] = [
            "INSERT INTO merchants VALUES (1, 'Northstar Retail', 'Bengaluru');",
            "INSERT INTO merchants VALUES (2, 'Harbor Market', 'Mumbai');",
            "INSERT INTO merchants VALUES (3, 'Summit Goods', 'San Francisco');",
            "INSERT INTO merchants VALUES (4, 'Cedar Commerce', 'Tokyo');",
        ]
        tx_id = 1
        for _ in range(eff_rows):
            mid = seed_rng.randint(1, 4)
            day_off = seed_rng.randint(0, 4)
            # Ensure ~45% of timestamps fall across the local midnight boundary!
            if seed_rng.random() < 0.45:
                if is_positive_offset:
                    hr = seed_rng.randint(19, 23)
                else:
                    hr = seed_rng.randint(0, 4)
            else:
                hr = seed_rng.randint(9, 16)
            dt = base_day + timedelta(
                days=day_off,
                hours=hr,
                minutes=seed_rng.randint(0, 59),
                seconds=seed_rng.randint(0, 59),
            )
            amt = round(seed_rng.uniform(25.0, 500.0), 2)
            status = "captured" if seed_rng.random() < 0.85 else "voided"
            seed_lines.append(
                f"INSERT INTO transactions VALUES ({tx_id}, {mid}, "
                f"{_sql_quote(dt.strftime('%Y-%m-%d %H:%M:%S'))}, {amt:.2f}, {_sql_quote(status)});"
            )
            tx_id += 1
        return "\n".join(seed_lines) + "\n"

    visible_seed_sql = _populate_seed(rng, extra_rows=0)
    hidden_rng = random.Random(rng.getrandbits(64) ^ 0x5A17C0DE)
    hidden_seed_sql = _populate_seed(hidden_rng, extra_rows=4)

    buggy_sql = (
        "SELECT\n"
        "    DATE(t.created_at_utc) AS business_date,\n"
        "    COUNT(*) AS tx_count,\n"
        "    ROUND(SUM(t.amount), 2) AS gross_volume\n"
        "FROM transactions t\n"
        "WHERE t.status = 'captured'\n"
        "GROUP BY DATE(t.created_at_utc)\n"
        "ORDER BY business_date ASC;"
    )
    oracle_sql = (
        "SELECT\n"
        f"    DATE(datetime(t.created_at_utc, {sqlite_modifiers})) AS business_date,\n"
        "    COUNT(*) AS tx_count,\n"
        "    ROUND(SUM(t.amount), 2) AS gross_volume\n"
        "FROM transactions t\n"
        "WHERE t.status = 'captured'\n"
        f"GROUP BY DATE(datetime(t.created_at_utc, {sqlite_modifiers}))\n"
        "ORDER BY business_date ASC;"
    )
    tz_business_names = {
        "Asia/Kolkata (IST, UTC+05:30)": "India Standard Time (IST, Asia/Kolkata)",
        "Asia/Tokyo (JST, UTC+09:00)": "Japan Standard Time (JST, Asia/Tokyo)",
        "America/Los_Angeles (PST, UTC-08:00)": "Pacific Standard Time (PST, fixed standard time)",
        "America/New_York (EST, UTC-05:00)": "Eastern Standard Time (EST, fixed standard time)",
    }
    tz_display = tz_business_names.get(tz_label, tz_label)
    spec = (
        f"Report daily captured transaction count (`tx_count`) and rounded (2 decimal places) gross volume "
        f"(`gross_volume`) by local business date (`business_date`, formatted `YYYY-MM-DD`) in {tz_display}. "
        f"Return exact columns `(business_date, tx_count, gross_volume)` ordered by `business_date` ascending."
    )
    return {
        "bug_class": "timezone_shift",
        "ddl_sql": ddl_sql,
        "seed_sql": visible_seed_sql,
        "hidden_seed_sql": hidden_seed_sql,
        "buggy_sql": buggy_sql,
        "oracle_sql": oracle_sql,
        "business_spec": spec,
        "timezone": tz_label,
        "order_sensitive": True,
    }


_BUG_BUILDERS = {
    "join_fanout": _build_join_fanout_task,
    "null_semantics": _build_null_semantics_task,
    "date_window_off_by_one": _build_date_window_task,
    "timezone_shift": _build_timezone_shift_task,
}


def build_sqlfix_task(
    task_id: str,
    *,
    split: str,
    tier: str,
    task_seed: int,
    bug_class: str | None = None,
    order_sensitive: bool | None = None,
) -> dict[str, Any]:
    """Generate and oracle-verify one deterministic procedural SQLFix task."""
    if bug_class is not None:
        raw_bug = str(bug_class).strip().lower()
        eff_bug = _BUG_CLASS_ALIASES.get(raw_bug, raw_bug)
        if eff_bug not in _BUG_BUILDERS:
            raise ValueError(
                f"unknown sqlfix bug_class {bug_class!r}; expected one of {list(SQLFIX_BUG_CLASSES)}"
            )
    else:
        eff_bug = SQLFIX_BUG_CLASSES[int(task_seed) % len(SQLFIX_BUG_CLASSES)]

    builder = _BUG_BUILDERS[eff_bug]
    for attempt in range(12):
        rng = random.Random(int(task_seed) + attempt * 9973)
        raw = builder(rng, tier=tier)
        eff_order = (
            bool(order_sensitive)
            if order_sensitive is not None
            else bool(raw.get("order_sensitive", True))
        )
        oracle_cols, oracle_rows = execute_readonly_sqlite(
            raw["ddl_sql"], raw["seed_sql"], raw["oracle_sql"]
        )
        hidden_cols, hidden_rows = execute_readonly_sqlite(
            raw["ddl_sql"], raw["hidden_seed_sql"], raw["oracle_sql"]
        )
        if not oracle_rows or not hidden_rows or hidden_cols != oracle_cols or hidden_rows == oracle_rows:
            continue
        ref_payload: dict[str, Any] = {
            "ddl_sql": raw["ddl_sql"],
            "seed_sql": raw["seed_sql"],
            "hidden_seed_sql": raw["hidden_seed_sql"],
            "oracle_sql": raw["oracle_sql"],
            "expected_columns": oracle_cols,
            "expected_rows": oracle_rows,
            "hidden_expected_columns": hidden_cols,
            "hidden_expected_rows": hidden_rows,
            "order_sensitive": eff_order,
            "float_tol": DEFAULT_SQL_FLOAT_TOL,
            "accept_json_rows": False,
        }
        # Self-verify: oracle passes (score==1.0) and buggy query fails decisively (score<0.5)!
        oracle_dec = sqlfix_result_verifier(
            PredictionRecord(
                task=task_id,
                family="sqlfix",
                language="en",
                script="Latn",
                answer=f"```sql\n{raw['oracle_sql']}\n```",
                kind="text",
                reference=ref_payload,
            )
        )
        buggy_dec = sqlfix_result_verifier(
            PredictionRecord(
                task=task_id,
                family="sqlfix",
                language="en",
                script="Latn",
                answer=f"```sql\n{raw['buggy_sql']}\n```",
                kind="text",
                reference=ref_payload,
            )
        )
        between_ok = (
            eff_bug != "date_window_off_by_one"
            or "BETWEEN" in str(raw["buggy_sql"]).upper()
        )
        if (
            oracle_dec.status is Status.PASSED
            and oracle_dec.score == 1.0
            and buggy_dec.status is Status.FAILED
            and (buggy_dec.score or 0.0) < SQLFIX_MAX_BUGGY_BASELINE_SCORE
            and between_ok
        ):
            prompt = (
                f"SQL Debugging Task ({tier} tier)\n\n"
                f"## Business Specification\n{raw['business_spec']}\n\n"
                f"## Database Schema (SQLite)\n```sql\n{raw['ddl_sql'].strip()}\n```\n\n"
                f"## Current Buggy Query\n```sql\n{raw['buggy_sql'].strip()}\n```\n\n"
                "Inspect the database if needed and submit your corrected read-only SQLite `SELECT` "
                "query inside a ```sql``` code block (or call `submit_sql(sql=...)`)."
            )
            return {
                "task_id": task_id,
                "split": split,
                "tier": tier,
                "bug_class": eff_bug,
                "prompt": prompt,
                "business_spec": raw["business_spec"],
                "ddl_sql": raw["ddl_sql"],
                "seed_sql": raw["seed_sql"],
                "hidden_seed_sql": raw["hidden_seed_sql"],
                "buggy_sql": raw["buggy_sql"],
                "oracle_sql": raw["oracle_sql"],
                "expected_columns": oracle_cols,
                "expected_rows": oracle_rows,
                "hidden_expected_columns": hidden_cols,
                "hidden_expected_rows": hidden_rows,
                "accept_json_rows": False,
                "order_sensitive": eff_order,
                "buggy_baseline_score": float(buggy_dec.score or 0.0),
                "oracle_row_count": len(oracle_rows),
            }

    raise RuntimeError(
        f"failed to synthesize verifiable SQLFix task {task_id!r} (bug_class={eff_bug}, tier={tier})"
    )


def _sqlfix_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_schema",
                "description": "Inspect the SQLite DDL schema, business specification, and current buggy query.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_query",
                "description": "Run a read-only SQLite SELECT/WITH query against the seeded database to inspect data.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "Read-only SQLite SELECT/WITH query."}
                    },
                    "required": ["sql"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "submit_sql",
                "description": "Submit your final corrected SQL query to end the episode and grade the task.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "Corrected read-only SQLite query."}
                    },
                    "required": ["sql"],
                },
            },
        },
    ]


@dataclass
class SqlFixEpisode:
    runner: SqlFixRunner
    task: BenchmarkTaskSpec
    _closed: bool = False

    def __post_init__(self) -> None:
        self._reset_payload = self.runner._reset_for_episode(self.task.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_payload.get("prompt") or "")

    def list_tools(self) -> list[dict[str, Any]]:
        return self.runner.list_tools(self.task)

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        return self.runner._call_tool_step(name, arguments or {})

    def grade(self) -> dict[str, Any]:
        return self.runner.grade_trial(self.runner.finalize(), task_id=self.task.task_id)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.runner._release_episode()


class SqlFixRunner:
    """In-memory SQLite procedural debugging runner with strict INV-2 release sealing."""

    runner_kind: str = RUNNER_KIND_SQLFIX
    world_runtime: str = WORLD_RUNTIME_SQLFIX

    def __init__(
        self,
        benchmark_id: str = "synth-sqlfix",
        *,
        upstream_revision: str = PROCEDURAL_UPSTREAM_REVISION,
        max_turns: int | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str = "synthetic_procedural",
        _verification_mode: str = VERIFICATION_MODE_BUNDLED_SUITE,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        self.benchmark_id = str(benchmark_id)
        self.domain = "sqlfix"
        self.grader_kind = GRADER_KIND_SQLFIX
        self.upstream_revision = str(upstream_revision)
        self.source_mode = str(_source_mode)
        self.verification_mode = str(_verification_mode)
        self._max_turns = int(max_turns) if max_turns is not None else 12
        self._temp_dir = _temp_dir

        self._agent_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (_agent_tasks or {}).items()
        }
        self._world_inits: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v))
            for k, v in (_world_inits or {}).items()
            if isinstance(v, Mapping)
        }
        self._verifier_tasks: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (_verifier_tasks or {}).items()
        }

        raw_dig = json.dumps(
            {"benchmark_id": self.benchmark_id, "tasks": sorted(self._agent_tasks.keys())},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.source_digest = "sha256:" + hashlib.sha256(raw_dig).hexdigest()
        self.fixture_digest = self.source_digest

        self._episode_active = False
        self._current_task_id: str | None = None
        self._turns_used = 0
        self._submitted_sql: str | None = None
        self._terminated = False

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        _ = task
        return _sqlfix_tools_schema()

    def list_tasks(self, split: str | None = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, payload in self._agent_tasks.items():
            t_split = str(payload.get("split") or "test")
            if split is not None and t_split != split:
                continue
            out.append(
                BenchmarkTaskSpec(
                    task_id=tid,
                    benchmark_id=self.benchmark_id,
                    split=t_split,
                    prompt=str(payload.get("prompt") or ""),
                    domain=self.domain,
                    tools=tuple(self.list_tools()),
                    metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
                )
            )
        return out

    def open_episode(self, task: BenchmarkTaskSpec | str) -> SqlFixEpisode:
        if self._episode_active:
            raise BenchError("an episode is already active; close it before opening another")
        if isinstance(task, BenchmarkTaskSpec):
            spec = task
        else:
            tid = str(task)
            if tid not in self._agent_tasks:
                raise BenchError(f"unknown task_id {tid!r} for {self.benchmark_id!r}")
            payload = self._agent_tasks[tid]
            spec = BenchmarkTaskSpec(
                task_id=tid,
                benchmark_id=self.benchmark_id,
                split=str(payload.get("split") or "test"),
                prompt=str(payload.get("prompt") or ""),
                domain=self.domain,
                tools=tuple(self.list_tools()),
                metadata=copy.deepcopy(dict(payload.get("metadata") or {})),
            )
        self._episode_active = True
        try:
            return SqlFixEpisode(self, spec)
        except Exception:
            self._episode_active = False
            raise

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        self._current_task_id = task_id
        self._turns_used = 0
        self._submitted_sql = None
        self._terminated = False
        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "tools": self.list_tools(),
        }

    def _release_episode(self) -> None:
        self._episode_active = False

    def _call_tool_step(
        self, name: str, arguments: Mapping[str, Any]
    ) -> EpisodeStepResult:
        if self._current_task_id is None:
            raise BenchError("episode must be opened before calling tools")
        init = self._world_inits.get(self._current_task_id) or {}
        if name == "get_schema":
            self._turns_used += 1
            return EpisodeStepResult(
                output=json.dumps(
                    {
                        "business_spec": init.get("business_spec", ""),
                        "ddl_sql": init.get("ddl_sql", ""),
                        "buggy_sql": init.get("buggy_sql", ""),
                    }
                ),
                finished=self._terminated,
                error=False,
            )
        if name == "run_query":
            self._turns_used += 1
            sql = str(arguments.get("sql") or "")
            try:
                cols, rows = execute_readonly_sqlite(
                    str(init.get("ddl_sql") or ""),
                    str(init.get("seed_sql") or ""),
                    sql,
                )
            except SqlSandboxError as exc:
                return EpisodeStepResult(
                    output=json.dumps({"error": str(exc), "code": exc.code}),
                    finished=self._terminated,
                    error=True,
                )
            return EpisodeStepResult(
                output=json.dumps(
                    {"columns": cols, "rows": rows[:50], "row_count": len(rows)},
                    default=lambda obj: (
                        bytes(obj).hex()
                        if isinstance(obj, (bytes, bytearray, memoryview))
                        else str(obj)
                    ),
                ),
                finished=self._terminated,
                error=False,
            )
        if name == "submit_sql":
            self._turns_used += 1
            self._submitted_sql = str(arguments.get("sql") or "")
            self._terminated = True
            return EpisodeStepResult(
                output=json.dumps({"submitted": True, "finished": True}),
                finished=True,
                error=False,
            )
        return EpisodeStepResult(output=f"Error: unknown tool {name!r}", error=True)

    def finalize(self) -> dict[str, Any]:
        return {
            "task_id": self._current_task_id,
            "submitted_sql": self._submitted_sql or "",
            "turns_used": self._turns_used,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        self._terminated = True
        resolved_tid = task_id or self._current_task_id
        if not resolved_tid and isinstance(raw_artifacts, Mapping):
            resolved_tid = str(raw_artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(f"held-out verifier for {resolved_tid!r} is not loaded")

        submitted = (
            str(raw_artifacts.get("submitted_sql") or "")
            if isinstance(raw_artifacts, Mapping) and "submitted_sql" in raw_artifacts
            else (str(raw_artifacts) if isinstance(raw_artifacts, str) else (self._submitted_sql or ""))
        )
        decision = sqlfix_result_verifier(
            PredictionRecord(
                task=resolved_tid,
                family="sqlfix",
                language="en",
                script="Latn",
                answer=submitted,
                kind="text",
                reference=vf,
            )
        )
        passed = decision.status is Status.PASSED
        score = float(decision.score) if decision.score is not None else (1.0 if passed else 0.0)
        details = dict((decision.provenance or {}).get("details") or {})
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier=details,
            episode={"task_id": resolved_tid, "turns_used": self._turns_used},
            components={"sqlfix_score": score},
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=score,
            grading_status="graded" if decision.graded else "ungraded",
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=str(details.get("status_code") or ("matched" if passed else "mismatch")),
            turns_used=self._turns_used,
            max_turns=self._max_turns,
            details=details,
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        task_ids = (
            list(selected_task_ids)
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        if not task_ids:
            raise BenchError("cannot seal sqlfix bundle with zero tasks")
        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
            "default_max_turns": self._max_turns,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}
        forbidden_env_keys = frozenset(
            {
                "oracle_sql",
                "expected_columns",
                "expected_rows",
                "hidden_seed_sql",
                "hidden_expected_columns",
                "hidden_expected_rows",
                "rows",
                "columns",
            }
        )
        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            init_rel = f"scenarios/{slug}/world_init.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v
                for k, v in self._agent_tasks[tid].items()
                if k not in forbidden_env_keys
            }
            init_payload = {
                k: v
                for k, v in (self._world_inits.get(tid) or {}).items()
                if k not in forbidden_env_keys
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            env_files[init_rel] = (
                json.dumps(
                    {
                        "task_id": tid,
                        "slug": slug,
                        "domain": self.domain,
                        "initial_state": init_payload,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            ).encode("utf-8")
            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(self._verifier_tasks[tid], indent=2, sort_keys=True) + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["user_simulator/index.json"] = b"{}\n"
        return env_files, suite_files

    def seal_release_bundle(
        self,
        output_dir: str | Path,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
        parity_proof: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        out = Path(output_dir).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        env_files, suite_files = self.build_sealed_world_files(
            selected_task_ids=selected_task_ids, upstream_revision=upstream_revision
        )
        manifest = {
            "benchmark_id": self.benchmark_id,
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "grader_kind": self.grader_kind,
            "source_mode": self.source_mode,
            "source_digest": self.source_digest,
            "fixture_digest": self.fixture_digest,
            "verification_mode": self.verification_mode,
            "upstream_revision": upstream_revision or self.upstream_revision,
        }
        rel_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        env_tar = out / "environment_release.tar.gz"
        env_digest = _write_reproducible_tar_gz(env_tar, {"release.json": rel_bytes, **env_files})
        proofs_bytes = (
            json.dumps(
                {
                    "benchmark_id": self.benchmark_id,
                    "world_runtime": self.world_runtime,
                    "runner_kind": self.runner_kind,
                    "environment_release_digest": env_digest,
                    "parity_proof": dict(parity_proof) if parity_proof is not None else None,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        suite_tar = out / "suite_release.tar.gz"
        suite_digest = _write_reproducible_tar_gz(
            suite_tar,
            {"release.json": rel_bytes, "proofs.json": proofs_bytes, **suite_files},
        )
        return {
            "output_dir": str(out),
            "world_runtime": self.world_runtime,
            "environment_release": str(env_tar),
            "environment_release_digest": env_digest,
            "suite_release": str(suite_tar),
            "suite_release_digest": suite_digest,
        }

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> SqlFixRunner:
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=max_turns if max_turns is not None else cfg.get("default_max_turns"),
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    def close(self) -> None:
        self._episode_active = False
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


def generate_sqlfix_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    bug_class: str | None = None,
    order_sensitive: bool | None = None,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Deterministically generate and oracle-verify procedural SQLFix debugging tasks."""
    eff_splits = validate_count_and_splits(count, splits)
    eff_difficulty = normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    tiers_seq = plan_tier_sequence(count, eff_difficulty)
    task_ids = [f"sqlfix-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    tasks_out: list[dict[str, Any]] = []
    agent_tasks: dict[str, dict[str, Any]] = {}
    world_inits: dict[str, dict[str, Any]] = {}
    verifier_tasks: dict[str, dict[str, Any]] = {}
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    quality_stats = QualityStats(attempted=count, accepted=count)

    for idx, (tid, tier) in enumerate(zip(task_ids, tiers_seq, strict=True)):
        split = split_map[tid]
        if bug_class is not None:
            raw_bug = str(bug_class).strip().lower()
            chosen_bug = _BUG_CLASS_ALIASES.get(raw_bug, raw_bug)
        else:
            chosen_bug = SQLFIX_BUG_CLASSES[idx % len(SQLFIX_BUG_CLASSES)]
        task_seed = derive_seed(
            seed, "sqlfix", eff_difficulty, chosen_bug, idx, tid, seal_secret=eff_secret
        )
        built = build_sqlfix_task(
            tid,
            split=split,
            tier=tier,
            task_seed=task_seed,
            bug_class=chosen_bug,
            order_sensitive=order_sensitive,
        )
        tasks_out.append(built)
        tier_by_task_id[tid] = tier
        agent_tasks[tid] = {
            "task_id": tid,
            "benchmark_id": "synth-sqlfix",
            "split": split,
            "domain": "sqlfix",
            "prompt": built["prompt"],
            "metadata": {
                "domain": "sqlfix",
                "tier": tier,
                "bug_class": built["bug_class"],
                "order_sensitive": built["order_sensitive"],
            },
        }
        world_inits[tid] = {
            "business_spec": built["business_spec"],
            "ddl_sql": built["ddl_sql"],
            "seed_sql": built["seed_sql"],
            "buggy_sql": built["buggy_sql"],
            "bug_class": built["bug_class"],
            "order_sensitive": built["order_sensitive"],
        }
        verifier_tasks[tid] = {
            "task_id": tid,
            "ddl_sql": built["ddl_sql"],
            "seed_sql": built["seed_sql"],
            "hidden_seed_sql": built["hidden_seed_sql"],
            "oracle_sql": built["oracle_sql"],
            "expected_columns": built["expected_columns"],
            "expected_rows": built["expected_rows"],
            "hidden_expected_columns": built["hidden_expected_columns"],
            "hidden_expected_rows": built["hidden_expected_rows"],
            "order_sensitive": built["order_sensitive"],
            "float_tol": DEFAULT_SQL_FLOAT_TOL,
            "accept_json_rows": False,
            "verifier_id": "sqlfix_result.v1",
        }
        per_tier_metrics[tier].append(
            {
                "task_id": tid,
                "bug_class": built["bug_class"],
                "oracle_row_count": built["oracle_row_count"],
                "buggy_baseline_score": built["buggy_baseline_score"],
            }
        )

    difficulty_curve: dict[str, dict[str, Any]] = {}
    for tier in DIFFICULTY_TIERS:
        items = per_tier_metrics[tier]
        if not items:
            continue
        n = len(items)
        difficulty_curve[tier] = {
            "count": n,
            "bug_classes": sorted({str(r["bug_class"]) for r in items}),
            "avg_oracle_rows": round(
                sum(int(r["oracle_row_count"]) for r in items) / float(n), 2
            ),
            "avg_buggy_baseline_score": round(
                sum(float(r["buggy_baseline_score"]) for r in items) / float(n), 4
            ),
        }

    split_counts = count_splits(split_map)
    tier_counts = count_tiers(tier_by_task_id)
    proofs: dict[str, Any] = {
        "domain": "sqlfix",
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": eff_difficulty,
        "bug_class_override": bug_class,
        "bug_classes_catalog": list(SQLFIX_BUG_CLASSES),
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "solver_statuses": {"SQLITE_ORACLE_VERIFIED": count},
        "quality_stats": quality_stats.to_dict(),
    }

    def _build_runner() -> SqlFixRunner:
        return SqlFixRunner(
            benchmark_id="synth-sqlfix",
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            _agent_tasks=agent_tasks,
            _world_inits=world_inits,
            _verifier_tasks=verifier_tasks,
            _source_mode="synthetic_procedural",
        )

    return ProceduralBatch(
        domain="sqlfix",
        benchmark_id="synth-sqlfix",
        seed=int(seed),
        difficulty=eff_difficulty,
        splits=eff_splits,
        tasks=tasks_out,
        task_ids=task_ids,
        split_by_task_id=split_map,
        tier_by_task_id=tier_by_task_id,
        split_counts=split_counts,
        tier_counts=tier_counts,
        difficulty_curve=difficulty_curve,
        proofs=proofs,
        quality_stats=quality_stats,
        _runner_factory=_build_runner,
    )


__all__ = [
    "GRADER_KIND_SQLFIX",
    "RUNNER_KIND_SQLFIX",
    "SQLFIX_BUG_CLASSES",
    "SQLFIX_MAX_BUGGY_BASELINE_SCORE",
    "WORLD_RUNTIME_SQLFIX",
    "SqlFixEpisode",
    "SqlFixRunner",
    "build_sqlfix_task",
    "generate_sqlfix_tasks",
]
