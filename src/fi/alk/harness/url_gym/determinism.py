"""Browser determinism init-script builder for sealed URL-to-Gym worlds.

Builds a self-contained main-world JavaScript snippet for
``Page.addScriptToEvaluateOnNewDocument`` that deterministically anchors:

- ``Date`` / ``Date.now()`` to ``capture_epoch_ms`` (either ticking forward from
  ``capture_epoch_ms`` via ``performance.now()`` so animations and timers still work,
  or frozen when ``freeze_clock=True``), while preserving ``Date.UTC``, ``Date.parse``,
  ``new Date(x)``, ``Date()``, and ``instanceof Date``;
- ``performance.now()`` and ``performance.timeOrigin``;
- ``Math.random()`` using a seeded Mulberry32 PRNG;
- ``crypto.getRandomValues()`` (seeded from the same Mulberry32 stream) and
  ``crypto.randomUUID()`` (seeded counter-based RFC 4122 v4 UUIDs);
- ``Intl.DateTimeFormat`` default timezone and locale alignment.

All parameters are strictly validated and JSON-escaped before embedding so no
JavaScript injection is possible.
"""

from __future__ import annotations

import json
import re
from zoneinfo import available_timezones

DEFAULT_TIMEZONE = "UTC"
DEFAULT_LOCALE = "en-US"
DETERMINISM_GUARD_SYMBOL = "alk.det"
MAX_CAPTURE_EPOCH_MS = 8_640_000_000_000_000
MAX_SEED = 0xFFFFFFFF

_MAX_TIMEZONE_LEN = 64
_MAX_LOCALE_LEN = 35
_TIMEZONE_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_+-]{0,31}(?:/[A-Za-z0-9_+-]{1,32}){0,2}$",
    re.ASCII,
)
_LOCALE_RE = re.compile(
    r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$",
    re.ASCII,
)


class DeterminismScriptError(ValueError):
    """Raised when determinism script parameters fail strict validation."""


def _js_literal(value: str | int | bool | None) -> str:
    """Render a primitive Python value as a safe JavaScript literal."""
    return json.dumps(value, ensure_ascii=True).replace("</", "<\\/")


def _validate_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DeterminismScriptError(
            f"{name} must be an integer, got {type(value).__name__}"
        )
    if value < minimum or value > maximum:
        raise DeterminismScriptError(
            f"{name} must be between {minimum} and {maximum}, got {value}"
        )
    return value


def _validate_timezone(timezone: str | None) -> str | None:
    if timezone is None:
        return None
    if not isinstance(timezone, str):
        raise DeterminismScriptError(
            f"timezone must be a string or None, got {type(timezone).__name__}"
        )
    if (
        not timezone
        or len(timezone) > _MAX_TIMEZONE_LEN
        or ".." in timezone
        or not _TIMEZONE_RE.fullmatch(timezone)
    ):
        raise DeterminismScriptError(f"invalid IANA timezone: {timezone!r}")
    known_zones = available_timezones()
    if known_zones and timezone != "UTC" and timezone not in known_zones:
        raise DeterminismScriptError(f"unknown IANA timezone: {timezone!r}")
    return timezone


def _validate_locale(locale: str | None) -> str | None:
    if locale is None:
        return None
    if not isinstance(locale, str):
        raise DeterminismScriptError(
            f"locale must be a string or None, got {type(locale).__name__}"
        )
    if not locale or len(locale) > _MAX_LOCALE_LEN or not _LOCALE_RE.fullmatch(locale):
        raise DeterminismScriptError(f"invalid BCP-47 locale: {locale!r}")
    return locale


def validate_determinism_params(
    *,
    capture_epoch_ms: int,
    seed: int,
    timezone: str | None = DEFAULT_TIMEZONE,
    locale: str | None = DEFAULT_LOCALE,
    freeze_clock: bool = False,
) -> None:
    """Validate determinism script inputs fail-loudly."""
    _validate_int(
        "capture_epoch_ms",
        capture_epoch_ms,
        minimum=0,
        maximum=MAX_CAPTURE_EPOCH_MS,
    )
    _validate_int("seed", seed, minimum=0, maximum=MAX_SEED)
    _validate_timezone(timezone)
    _validate_locale(locale)
    if not isinstance(freeze_clock, bool):
        raise DeterminismScriptError(
            f"freeze_clock must be a bool, got {type(freeze_clock).__name__}"
        )


def init_script(
    capture_epoch_ms: int,
    seed: int,
    *,
    timezone: str | None = DEFAULT_TIMEZONE,
    locale: str | None = DEFAULT_LOCALE,
    freeze_clock: bool = False,
) -> str:
    """Build the idempotent main-world determinism script for CDP injection.

    Args:
        capture_epoch_ms: Non-negative Unix epoch timestamp in milliseconds used to
            anchor ``Date.now()``, ``new Date()``, and ``performance.timeOrigin``.
        seed: Unsigned 32-bit integer seed for Mulberry32 (``Math.random``,
            ``crypto.getRandomValues``, and ``crypto.randomUUID``).
        timezone: Optional IANA timezone identifier (e.g. ``"UTC"``) applied as the
            default timezone for ``Intl.DateTimeFormat``. Pass ``None`` to skip.
        locale: Optional BCP-47 locale tag (e.g. ``"en-US"``) applied as the default
            locale for ``Intl.DateTimeFormat``. Pass ``None`` to skip.
        freeze_clock: If ``True``, ``Date.now()`` stays fixed at ``capture_epoch_ms``
            and ``performance.now()`` returns ``0``. Defaults to ``False``, ticking
            monotonically forward from ``capture_epoch_ms`` so animations and timers
            continue working.
    """
    validate_determinism_params(
        capture_epoch_ms=capture_epoch_ms,
        seed=seed,
        timezone=timezone,
        locale=locale,
        freeze_clock=freeze_clock,
    )

    guard_lit = _js_literal(DETERMINISM_GUARD_SYMBOL)
    epoch_lit = _js_literal(capture_epoch_ms)
    seed_lit = _js_literal(seed)
    tz_lit = _js_literal(timezone)
    locale_lit = _js_literal(locale)
    freeze_lit = _js_literal(freeze_clock)

    return f"""(function () {{
  "use strict";
  const GUARD = Symbol.for({guard_lit});
  if (globalThis[GUARD]) {{
    return;
  }}
  const EPOCH_MS = {epoch_lit};
  const SEED = {seed_lit} >>> 0;
  const TIMEZONE = {tz_lit};
  const LOCALE = {locale_lit};
  const FREEZE_CLOCK = {freeze_lit};

  Object.defineProperty(globalThis, GUARD, {{
    value: Object.freeze({{
      captureEpochMs: EPOCH_MS,
      seed: SEED,
      timezone: TIMEZONE,
      locale: LOCALE,
      freezeClock: FREEZE_CLOCK,
    }}),
    configurable: false,
    enumerable: false,
    writable: false,
  }});

  // --- Performance & Clock anchoring ---
  const perf = globalThis.performance;
  const origPerfNow =
    perf && typeof perf.now === "function"
      ? perf.now.bind(perf)
      : function fallbackNow() {{
          return 0;
        }};
  const t0 = origPerfNow();
  let lastElapsed = 0;

  function elapsedMs() {{
    if (FREEZE_CLOCK) {{
      return 0;
    }}
    const delta = origPerfNow() - t0;
    if (delta > lastElapsed) {{
      lastElapsed = delta;
    }}
    return lastElapsed;
  }}

  function currentEpochMs() {{
    return EPOCH_MS + Math.floor(elapsedMs());
  }}

  if (perf) {{
    try {{
      Object.defineProperty(perf, "now", {{
        value: function now() {{
          return elapsedMs();
        }},
        configurable: true,
        writable: true,
      }});
    }} catch (_err) {{
      // Ignore read-only performance.now in restricted realms.
    }}
    try {{
      Object.defineProperty(perf, "timeOrigin", {{
        get: function timeOrigin() {{
          return EPOCH_MS;
        }},
        configurable: true,
      }});
    }} catch (_err) {{
      // Ignore non-configurable performance.timeOrigin.
    }}
  }}

  const OrigDate = globalThis.Date;
  function PatchedDate(...args) {{
    if (!new.target) {{
      return new OrigDate(currentEpochMs()).toString();
    }}
    const effectiveArgs = args.length === 0 ? [currentEpochMs()] : args;
    return Reflect.construct(
      OrigDate,
      effectiveArgs,
      new.target === PatchedDate ? OrigDate : new.target
    );
  }}
  PatchedDate.prototype = OrigDate.prototype;
  Object.setPrototypeOf(PatchedDate, OrigDate);
  PatchedDate.now = function now() {{
    return currentEpochMs();
  }};
  PatchedDate.UTC = OrigDate.UTC;
  PatchedDate.parse = OrigDate.parse;
  try {{
    Object.defineProperty(OrigDate.prototype, "constructor", {{
      value: PatchedDate,
      configurable: true,
      writable: true,
    }});
  }} catch (_err) {{
    // Ignore if prototype constructor is locked.
  }}
  globalThis.Date = PatchedDate;

  // --- Mulberry32 PRNG ---
  let prngState = SEED;
  function nextUint32() {{
    prngState = (prngState + 0x6d2b79f5) >>> 0;
    let t = Math.imul(prngState ^ (prngState >>> 15), 1 | prngState);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return (t ^ (t >>> 14)) >>> 0;
  }}

  Math.random = function random() {{
    return nextUint32() / 4294967296;
  }};

  // --- Crypto deterministic overrides ---
  function mix32(x) {{
    const s = (x + 0x6d2b79f5) >>> 0;
    let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return (t ^ (t >>> 14)) >>> 0;
  }}

  let uuidCounter = 0;
  function patchedRandomUUID() {{
    uuidCounter = (uuidCounter + 1) >>> 0;
    const bytes = new Uint8Array(16);
    let state = (SEED ^ Math.imul(uuidCounter, 0x9e3779b1)) >>> 0;
    for (let i = 0; i < 16; i += 4) {{
      state = mix32((state + i) >>> 0);
      bytes[i] = state & 0xff;
      bytes[i + 1] = (state >>> 8) & 0xff;
      bytes[i + 2] = (state >>> 16) & 0xff;
      bytes[i + 3] = (state >>> 24) & 0xff;
    }}
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    let hex = "";
    for (let i = 0; i < 16; i += 1) {{
      hex += bytes[i].toString(16).padStart(2, "0");
    }}
    return (
      hex.slice(0, 8) +
      "-" +
      hex.slice(8, 12) +
      "-" +
      hex.slice(12, 16) +
      "-" +
      hex.slice(16, 20) +
      "-" +
      hex.slice(20, 32)
    );
  }}

  function patchedGetRandomValues(typedArray) {{
    if (
      !ArrayBuffer.isView(typedArray) ||
      typedArray instanceof DataView ||
      typedArray instanceof Float32Array ||
      typedArray instanceof Float64Array
    ) {{
      throw new TypeError(
        "crypto.getRandomValues requires an integer TypedArray"
      );
    }}
    if (typedArray.byteLength > 65536) {{
      throw new RangeError(
        "crypto.getRandomValues byteLength exceeds 65536"
      );
    }}
    const view = new Uint8Array(
      typedArray.buffer,
      typedArray.byteOffset,
      typedArray.byteLength
    );
    let i = 0;
    while (i < view.length) {{
      const word = nextUint32();
      view[i] = word & 0xff;
      if (i + 1 < view.length) view[i + 1] = (word >>> 8) & 0xff;
      if (i + 2 < view.length) view[i + 2] = (word >>> 16) & 0xff;
      if (i + 3 < view.length) view[i + 3] = (word >>> 24) & 0xff;
      i += 4;
    }}
    return typedArray;
  }}

  const cryptoObj = globalThis.crypto;
  if (cryptoObj && typeof cryptoObj === "object") {{
    try {{
      Object.defineProperty(cryptoObj, "getRandomValues", {{
        value: patchedGetRandomValues,
        configurable: true,
        writable: true,
      }});
    }} catch (_err) {{
      const proto = Object.getPrototypeOf(cryptoObj);
      if (proto) {{
        Object.defineProperty(proto, "getRandomValues", {{
          value: patchedGetRandomValues,
          configurable: true,
          writable: true,
        }});
      }}
    }}
    try {{
      Object.defineProperty(cryptoObj, "randomUUID", {{
        value: patchedRandomUUID,
        configurable: true,
        writable: true,
      }});
    }} catch (_err) {{
      const proto = Object.getPrototypeOf(cryptoObj);
      if (proto) {{
        Object.defineProperty(proto, "randomUUID", {{
          value: patchedRandomUUID,
          configurable: true,
          writable: true,
        }});
      }}
    }}
  }}

  // --- Intl.DateTimeFormat timezone & locale alignment ---
  if (
    (TIMEZONE !== null || LOCALE !== null) &&
    typeof globalThis.Intl === "object" &&
    globalThis.Intl !== null &&
    typeof globalThis.Intl.DateTimeFormat === "function"
  ) {{
    const OrigDTF = globalThis.Intl.DateTimeFormat;
    function PatchedDateTimeFormat(locales, options) {{
      const effLocales =
        locales === undefined && LOCALE !== null ? LOCALE : locales;
      let effOptions = options;
      if (TIMEZONE !== null) {{
        const merged = options ? Object.assign({{}}, options) : {{}};
        if (merged.timeZone === undefined) {{
          merged.timeZone = TIMEZONE;
        }}
        effOptions = merged;
      }}
      return new OrigDTF(effLocales, effOptions);
    }}
    PatchedDateTimeFormat.prototype = OrigDTF.prototype;
    Object.setPrototypeOf(PatchedDateTimeFormat, OrigDTF);
    PatchedDateTimeFormat.supportedLocalesOf = OrigDTF.supportedLocalesOf;
    globalThis.Intl.DateTimeFormat = PatchedDateTimeFormat;
  }}
}})();
"""
