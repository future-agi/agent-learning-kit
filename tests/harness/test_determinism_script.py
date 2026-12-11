"""Unit tests for ``fi.alk.harness.url_gym.determinism``."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from fi.alk.harness.url_gym.determinism import (
    DETERMINISM_GUARD_SYMBOL,
    MAX_CAPTURE_EPOCH_MS,
    MAX_SEED,
    DeterminismScriptError,
    init_script,
    validate_determinism_params,
)

NODE_BIN = shutil.which("node")
UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
SAMPLE_EPOCH_MS = 1_765_238_400_000


def _run_node_json(script: str, probe_js: str) -> dict[str, object]:
    assert NODE_BIN is not None
    preamble = (
        'if (typeof globalThis.crypto === "undefined") {'
        ' globalThis.crypto = require("node:crypto").webcrypto; }\n'
    )
    program = f"{preamble}\n{script}\n{probe_js}\n"
    proc = subprocess.run(
        [NODE_BIN, "-e", program],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def test_init_script_static_structure_and_defaults() -> None:
    script = init_script(SAMPLE_EPOCH_MS, 1337)
    assert f'Symbol.for("{DETERMINISM_GUARD_SYMBOL}")' in script
    assert str(SAMPLE_EPOCH_MS) in script
    assert "1337" in script
    assert '"UTC"' in script
    assert '"en-US"' in script
    assert "Math.random" in script
    assert "randomUUID" in script
    assert "getRandomValues" in script
    assert "DateTimeFormat" in script


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capture_epoch_ms": -1, "seed": 1},
        {"capture_epoch_ms": MAX_CAPTURE_EPOCH_MS + 1, "seed": 1},
        {"capture_epoch_ms": True, "seed": 1},
        {"capture_epoch_ms": "1765238400000", "seed": 1},
        {"capture_epoch_ms": 1_765_238_400_000.5, "seed": 1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": -1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": MAX_SEED + 1},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": False},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": "1337"},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "timezone": ""},
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": 'UTC"; process.exit(1); //',
        },
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": "</script><script>alert(1)</script>",
        },
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "timezone": "America/../../etc/passwd",
        },
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": ""},
        {
            "capture_epoch_ms": SAMPLE_EPOCH_MS,
            "seed": 1,
            "locale": 'en-US"; throw new Error(1); //',
        },
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "locale": 123},
        {"capture_epoch_ms": SAMPLE_EPOCH_MS, "seed": 1, "freeze_clock": "yes"},
    ],
)
def test_strict_validation_and_injection_rejection(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(DeterminismScriptError):
        validate_determinism_params(**kwargs)  # type: ignore[arg-type]
    with pytest.raises(DeterminismScriptError):
        init_script(**kwargs)  # type: ignore[arg-type]


def test_valid_boundary_parameters_accepted() -> None:
    script = init_script(
        0,
        MAX_SEED,
        timezone="America/Argentina/Buenos_Aires",
        locale="zh-Hans-CN",
        freeze_clock=True,
    )
    assert "America/Argentina/Buenos_Aires" in script
    assert "zh-Hans-CN" in script
    assert "FREEZE_CLOCK = true" in script

    minimal = init_script(SAMPLE_EPOCH_MS, 0, timezone=None, locale=None)
    assert "TIMEZONE = null" in minimal
    assert "LOCALE = null" in minimal


@pytest.mark.skipif(NODE_BIN is None, reason="node binary is not installed")
def test_node_reproducibility_same_seed_vs_different_seed() -> None:
    probe_js = """
const webCrypto = globalThis.crypto;
const rand = Array.from({ length: 8 }, () => Math.random());
const uuids = Array.from({ length: 5 }, () => webCrypto.randomUUID());
const u8 = Array.from(webCrypto.getRandomValues(new Uint8Array(16)));
const u32 = Array.from(webCrypto.getRandomValues(new Uint32Array(4)));
const dNow = Date.now();
const dInst = new Date();
const dZero = new Date(0).getTime();
const dParsed = Date.parse("2020-01-01T00:00:00Z");
const dUtc = Date.UTC(2020, 0, 1);
const dStrType = typeof Date();
const isInstance = dInst instanceof Date;
const dtf = new Intl.DateTimeFormat().resolvedOptions();
const dtfExplicit = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Asia/Tokyo",
}).resolvedOptions();
class SubDate extends Date {}
const sub = new SubDate();
console.log(JSON.stringify({
  rand,
  uuids,
  u8,
  u32,
  dNow,
  dInstMs: dInst.getTime(),
  dZero,
  dParsed,
  dUtc,
  dStrType,
  isInstance,
  subIsSub: sub instanceof SubDate,
  subIsDate: sub instanceof Date,
  timeOrigin: performance.timeOrigin,
  perfNow: performance.now(),
  tz: dtf.timeZone,
  locale: dtf.locale,
  explicitTz: dtfExplicit.timeZone,
  explicitLocale: dtfExplicit.locale,
}));
"""
    script_seed_1 = init_script(
        SAMPLE_EPOCH_MS,
        1337,
        timezone="America/New_York",
        locale="fr-FR",
        freeze_clock=True,
    )
    run1 = _run_node_json(script_seed_1, probe_js)
    run2 = _run_node_json(script_seed_1, probe_js)

    # 100% bit-for-bit reproducible across two independent Node processes
    assert run1 == run2
    assert run1["dNow"] == SAMPLE_EPOCH_MS
    assert run1["dInstMs"] == SAMPLE_EPOCH_MS
    assert run1["dZero"] == 0
    assert run1["dParsed"] == 1_577_836_800_000
    assert run1["dUtc"] == 1_577_836_800_000
    assert run1["dStrType"] == "string"
    assert run1["isInstance"] is True
    assert run1["subIsSub"] is True
    assert run1["subIsDate"] is True
    assert run1["timeOrigin"] == SAMPLE_EPOCH_MS
    assert run1["perfNow"] == 0
    assert run1["tz"] == "America/New_York"
    assert str(run1["locale"]).startswith("fr")
    assert run1["explicitTz"] == "Asia/Tokyo"
    assert str(run1["explicitLocale"]).startswith("de")

    rand_vals = run1["rand"]
    assert isinstance(rand_vals, list)
    assert all(isinstance(x, (int, float)) and 0.0 <= x < 1.0 for x in rand_vals)
    assert len(set(rand_vals)) == len(rand_vals)

    uuids = run1["uuids"]
    assert isinstance(uuids, list)
    assert len(set(uuids)) == len(uuids)
    assert all(isinstance(u, str) and UUID_V4_RE.fullmatch(u) for u in uuids)

    # Different seed produces distinct PRNG, UUID, and getRandomValues outputs
    script_seed_2 = init_script(
        SAMPLE_EPOCH_MS,
        4242,
        timezone="America/New_York",
        locale="fr-FR",
        freeze_clock=True,
    )
    run_diff = _run_node_json(script_seed_2, probe_js)
    assert run_diff["rand"] != run1["rand"]
    assert run_diff["uuids"] != run1["uuids"]
    assert run_diff["u8"] != run1["u8"]
    assert run_diff["u32"] != run1["u32"]


@pytest.mark.skipif(NODE_BIN is None, reason="node binary is not installed")
def test_node_ticking_clock_and_idempotency_guard() -> None:
    script = init_script(SAMPLE_EPOCH_MS, 99)
    probe_js = f"""
const r1 = Math.random();
const u1 = globalThis.crypto.randomUUID();
const now1 = Date.now();
const p1 = performance.now();
// Re-executing the init script must be a no-op because of Symbol.for("alk.det")
{script}
const r2 = Math.random();
const u2 = globalThis.crypto.randomUUID();
const now2 = Date.now();
const p2 = performance.now();
const guard = globalThis[Symbol.for("alk.det")];
console.log(JSON.stringify({{
  r1,
  r2,
  u1,
  u2,
  now1,
  now2,
  p1,
  p2,
  guardFrozen: Object.isFrozen(guard),
  guardSeed: guard.seed,
  guardEpoch: guard.captureEpochMs,
}}));
"""
    out = _run_node_json(script, probe_js)

    # Second injection did NOT reset PRNG or UUID counter
    assert out["r1"] != out["r2"]
    assert out["u1"] != out["u2"]
    assert out["guardFrozen"] is True
    assert out["guardSeed"] == 99
    assert out["guardEpoch"] == SAMPLE_EPOCH_MS

    # Default ticking clock starts anchored at capture_epoch_ms and is monotonic
    now1 = out["now1"]
    now2 = out["now2"]
    assert isinstance(now1, int) and isinstance(now2, int)
    assert SAMPLE_EPOCH_MS <= now1 <= SAMPLE_EPOCH_MS + 10_000
    assert now2 >= now1
    assert isinstance(out["p1"], (int, float)) and out["p1"] >= 0
    assert isinstance(out["p2"], (int, float)) and out["p2"] >= out["p1"]


def test_unknown_non_iana_timezones_rejected() -> None:
    """P2-7: non-IANA abbreviations like PST or GMT+5 fail validation."""
    for bad_tz in ("PST", "GMT+5", "NotAReal/Zone"):
        with pytest.raises(DeterminismScriptError):
            validate_determinism_params(
                capture_epoch_ms=SAMPLE_EPOCH_MS,
                seed=1,
                timezone=bad_tz,
            )
