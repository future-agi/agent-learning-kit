"""Autonomous bounded website Explorer for URL-to-Gym capture.

Drives an existing ``BrowserSession`` (never opens a new CDP client), arms
``LiveWebFetchGuard`` with ``on_blocked_write`` hooked to ``CaptureRecorder``,
and runs:
  Step 0: Pre-flight (robots.txt, HTTP 401 auth check, bot-wall / CAPTCHA + stealth retry)
  Step 1: Optional login (credential form or cookies/localStorage, SSO & MFA detection)
  Step 2: Frontier BFS (same-site links, destructive-link denylist, dHash dedup, AX/DOM/tokens)
  Step 3: Bounded flow probes (forms & widgets, <= 40% of max_states, <= 8 steps each)
  Step 4: Differential reload volatility detection (top 10 states loaded twice)
  Step 5: OpenAPI fusion & atomic ``SiteBlueprint`` persistence to ``output_dir/blueprint.json``
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.robotparser
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx
import yaml
from publicsuffixlist import PublicSuffixList

from ..browser_door import BrowserSession
from ..browser_environment import BrowserEgressPolicy
from ..cdp_transport import _CdpProtocolError
from ..egress_proxy import entry_admits, is_forbidden_ip
from ..live_web_guard import LiveWebPolicy, _is_ip_literal, is_ssrf_url
from ..run.live_web_health import classify_live_web_health
from ..visual_evidence import compute_dhash, hamming_distance
from .blueprint import (
    CaptureFailureCode,
    CaptureFailureError,
    CaptureWritePolicy,
    DesignTokens,
    Exchange,
    InteractionFlow,
    OpenApiDigest,
    SiteBlueprint,
    StateCapture,
    VolatileRules,
)
from .capture_recorder import CaptureRecorder, ExplorerBudget
from .scrub import (
    ScrubContext,
    extract_credential_secret_values,
    scrub_body_bytes,
    scrub_url,
)

logger = logging.getLogger(__name__)

MAX_EXTRA_ORIGINS = 10
MAX_OPENAPI_BYTES = 1024 * 1024
_MAX_ROBOTS_BYTES = 256 * 1024
_MAX_ROBOTS_REDIRECTS = 3
_ROBOTS_STREAM_CHUNK_BYTES = 16 * 1024
_DEFAULT_DHASH_DEDUP_THRESHOLD = 2
_MAX_RELOAD_STATES = 10
_MAX_PROBE_STEPS = 8

_PSL_LOCK = threading.Lock()
_PSL_INSTANCE: PublicSuffixList | None = None

DESTRUCTIVE_LINK_RE = re.compile(
    r"(log.?out|sign.?out|delete|remove\s+account|unsubscribe|cancel\s+(plan|subscription)|close\s+account)",
    re.IGNORECASE,
)

_UNSUPPORTED_HTTP_AUTH_RE = re.compile(r"\b(basic|ntlm|negotiate)\b", re.IGNORECASE)

_UUID_SEG_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_HEX_ID_SEG_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)
_INT_ID_SEG_RE = re.compile(r"^\d+$")

_MFA_TEXT_INDICATORS = (
    "two-factor",
    "two factor",
    "2-factor",
    "2fa",
    "multi-factor",
    "multifactor",
    "one-time code",
    "one-time password",
    "verification code",
    "authenticator app",
    "security key",
    "passkey",
    "webauthn",
    "enter the code",
    "6-digit code",
    "six-digit code",
)

_OPENAPI_HTTP_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options"}
)

_CAPTCHA_DETECT_JS = """(() => {
  const selectors = [
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="turnstile"]',
    '.g-recaptcha',
    '.h-captcha',
    '.cf-turnstile',
    '#px-captcha',
    '[data-sitekey]',
    'script[src*="recaptcha/api.js"]',
    'script[src*="challenges.cloudflare.com/turnstile"]',
    'script[src*="js.hcaptcha.com"]',
  ];
  const matched = [];
  for (const sel of selectors) {
    try {
      if (document.querySelector(sel)) matched.push(sel);
    } catch (e) {}
  }
  return { detected: matched.length > 0, selectors: matched };
})()"""

_CHALLENGE_PROBE_JS = """(() => {
  const selectors = [
    'input[autocomplete="one-time-code"]',
    'input[name*="otp" i]',
    'input[name*="totp" i]',
    'input[name*="mfa" i]',
    'input[name*="2fa" i]',
    'input[name*="verification_code" i]',
    'input[name*="auth_code" i]',
    'input[id*="otp" i]',
    'input[id*="totp" i]',
    'input[id*="mfa" i]',
    'input[id*="2fa" i]',
    '[data-webauthn]',
  ];
  const matched = [];
  for (const sel of selectors) {
    try {
      if (document.querySelector(sel)) matched.push(sel);
    } catch (e) {}
  }
  const hasInput = Boolean(document.querySelector('input:not([type="hidden"])'));
  const text = String((document.body && document.body.innerText) || '').slice(0, 8000);
  const title = String(document.title || '');
  return { matched, has_input: hasInput, text, title };
})()"""

_LOGIN_FORM_DISCOVER_JS = """(() => {
  const pw = document.querySelector('input[type="password"]');
  if (!pw) return { found: false };
  const form = pw.closest('form');
  const scope = form || document;
  const userCandidates = [
    'input[autocomplete="username"]',
    'input[type="email"]',
    'input[name*="email" i]',
    'input[name*="user" i]',
    'input[name*="login" i]',
    'input[type="text"]',
  ];
  let userSel = '';
  for (const sel of userCandidates) {
    const el = scope.querySelector(sel);
    if (el && el !== pw && !el.disabled && el.type !== 'hidden') {
      userSel = sel;
      break;
    }
  }
  const action = form ? (form.getAttribute('action') || window.location.href) : window.location.href;
  const resolvedAction = new URL(action, window.location.href).href;
  return {
    found: true,
    has_form: Boolean(form),
    user_selector: userSel,
    action_url: resolvedAction,
  };
})()"""

_PAGE_INSPECT_JS = """(() => {
  const MAX_DEPTH = 8;
  const MAX_NODES = 300;
  let count = 0;
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);

  function skeleton(node, depth) {
    if (!node || node.nodeType !== 1 || depth > MAX_DEPTH || count >= MAX_NODES) return null;
    if (SKIP.has(node.tagName)) return null;
    count++;
    const item = { tag: node.tagName.toLowerCase() };
    const role = node.getAttribute('role');
    if (role) item.role = role;
    const id = node.getAttribute('id');
    if (id) item.id = id.slice(0, 64);
    const aria = node.getAttribute('aria-label');
    if (aria) item.aria_label = aria.slice(0, 80);
    const name = node.getAttribute('name');
    if (name) item.name = name.slice(0, 64);
    const type = node.getAttribute('type');
    if (type) item.type = type.slice(0, 32);
    if (node.tagName === 'A') {
      const href = node.getAttribute('href');
      if (href) item.href = href.slice(0, 200);
    }
    if (node.childElementCount === 0) {
      const txt = (node.textContent || '').trim().replace(/\\s+/g, ' ');
      if (txt) item.text = txt.slice(0, 80);
    }
    const children = [];
    for (const child of node.children || []) {
      if (count >= MAX_NODES) break;
      const c = skeleton(child, depth + 1);
      if (c) children.push(c);
    }
    if (children.length > 0) item.children = children;
    return item;
  }

  const links = [];
  for (const a of Array.from(document.querySelectorAll('a[href]')).slice(0, 200)) {
    const rawHref = a.getAttribute('href') || '';
    let resolved = '';
    try { resolved = new URL(rawHref, window.location.href).href; } catch (e) { continue; }
    links.push({
      href: resolved,
      raw_href: rawHref,
      text: (a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
      aria_label: (a.getAttribute('aria-label') || '').trim().slice(0, 120),
    });
  }

  const forms = [];
  const formEls = Array.from(document.querySelectorAll('form')).slice(0, 20);
  for (let fi = 0; fi < formEls.length; fi++) {
    const form = formEls[fi];
    const hasPassword = Boolean(form.querySelector('input[type="password"]'));
    let action = window.location.href;
    try { action = new URL(form.getAttribute('action') || window.location.href, window.location.href).href; } catch (e) {}
    const method = (form.getAttribute('method') || 'GET').toUpperCase();
    const fields = [];
    for (const el of Array.from(form.querySelectorAll('input, textarea, select')).slice(0, 12)) {
      const t = (el.getAttribute('type') || el.tagName.toLowerCase()).toLowerCase();
      if (t === 'hidden' || t === 'submit' || t === 'button' || t === 'file' || el.disabled) continue;
      fields.push({
        tag: el.tagName.toLowerCase(),
        type: t,
        name: el.getAttribute('name') || '',
        id: el.getAttribute('id') || '',
        aria_label: el.getAttribute('aria-label') || '',
      });
    }
    const submitBtn = form.querySelector('button[type="submit"], input[type="submit"], button:not([type])');
    forms.push({
      form_index: fi,
      action,
      method,
      has_password: hasPassword,
      fields,
      submit_text: submitBtn ? ((submitBtn.value || submitBtn.textContent || '').trim().slice(0, 80)) : '',
      submit_aria: submitBtn ? (submitBtn.getAttribute('aria-label') || '') : '',
    });
  }

  const widgets = [];
  const btnEls = Array.from(document.querySelectorAll('button, [role="button"]')).slice(0, 30);
  for (let bi = 0; bi < btnEls.length; bi++) {
    const btn = btnEls[bi];
    if (btn.closest('form') || btn.disabled) continue;
    widgets.push({
      widget_index: bi,
      text: (btn.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
      aria_label: (btn.getAttribute('aria-label') || '').trim().slice(0, 80),
      id: btn.getAttribute('id') || '',
    });
  }

  const palette = new Set();
  const fonts = new Set();
  const spacing = new Set();
  const landmarks = {};
  const landmarkSelectors = ['body', 'header', 'nav', 'main', 'footer', 'h1', 'a', 'button'];
  for (const sel of landmarkSelectors) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const cs = window.getComputedStyle(el);
    if (!cs) continue;
    const color = cs.color || '';
    const bg = cs.backgroundColor || '';
    const font = cs.fontFamily || '';
    const pad = cs.padding || '';
    const mar = cs.margin || '';
    const gap = cs.gap || '';
    if (color) palette.add(color);
    if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') palette.add(bg);
    if (font) fonts.add(font);
    if (pad && pad !== '0px') spacing.add(pad);
    if (mar && mar !== '0px') spacing.add(mar);
    if (gap && gap !== 'normal' && gap !== '0px') spacing.add(gap);
    landmarks[sel] = {
      color,
      backgroundColor: bg,
      fontFamily: font,
      fontSize: cs.fontSize || '',
      padding: pad,
    };
  }

  return {
    url: String(window.location.href || ''),
    title: String(document.title || ''),
    dom_text_len: String((document.body && document.body.innerText) || '').length,
    skeleton: skeleton(document.body || document.documentElement, 0) || {},
    links,
    forms,
    widgets,
    tokens: {
      palette: Array.from(palette).slice(0, 32),
      fonts: Array.from(fonts).slice(0, 16),
      spacing: Array.from(spacing).slice(0, 24),
      landmarks,
    },
  };
})()"""


def is_destructive_link(
    *,
    text: str = "",
    aria_label: str = "",
    href: str = "",
) -> bool:
    """Return True if a link/button/form matches the destructive-action denylist."""
    candidates = (text, aria_label, href, unquote(href) if href else "")
    return any(
        bool(val) and DESTRUCTIVE_LINK_RE.search(val) is not None
        for val in candidates
    )


def _get_psl() -> PublicSuffixList:
    """Return the process-wide PublicSuffixList (ICANN + private sections)."""
    global _PSL_INSTANCE
    if _PSL_INSTANCE is None:
        with _PSL_LOCK:
            if _PSL_INSTANCE is None:
                _PSL_INSTANCE = PublicSuffixList(only_icann=False)
    return _PSL_INSTANCE


def registrable_domain(host: str) -> str:
    """Extract the registrable domain (eTLD+1) using the Mozilla Public Suffix List.

    Returns ``""`` immediately for IPv4/IPv6 literals, single-label hosts, and bare
    public suffixes so callers never synthesize invalid wildcard entries like ``*.0.5``.
    """
    norm = (host or "").strip().strip("[]").lower().rstrip(".")
    if not norm or "." not in norm:
        return ""
    if _is_ip_literal(norm):
        return ""
    suffix = _get_psl().privatesuffix(norm)
    return suffix.lower() if suffix else ""


def _normalize_origin_host(raw: str) -> str:
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        parsed = urlsplit(text)
        return (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    if "/" in text:
        text = text.split("/", 1)[0]
    if ":" in text and not text.endswith("]"):
        text = text.rsplit(":", 1)[0]
    return text.strip("[]").rstrip(".")


def _build_allowed_sites(
    target_host: str,
    extra_origins: Sequence[str] = (),
) -> tuple[str, ...]:
    """Build ``LiveWebPolicy.allowed_sites`` from target registrable domain + up to 10 extra origins."""
    allowed: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        if entry and entry not in seen:
            seen.add(entry)
            allowed.append(entry)

    norm_target = _normalize_origin_host(target_host)
    if norm_target:
        reg = registrable_domain(norm_target)
        _add(reg)
        if "." in reg:
            _add(f"*.{reg}")
        _add(norm_target)

    added_extras = 0
    for raw_extra in extra_origins:
        if added_extras >= MAX_EXTRA_ORIGINS:
            break
        host = _normalize_origin_host(str(raw_extra))
        if not host:
            continue
        _add(host)
        added_extras += 1

    return tuple(allowed)


def _host_is_allowed(host: str, allowed_sites: Sequence[str]) -> bool:
    norm = _normalize_origin_host(host)
    if not norm:
        return False
    return any(entry_admits(entry, norm) for entry in allowed_sites)


def _canonical_slug(host: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (host or "").lower()).strip("-")
    return slug or "site"


def _templatize_path(path: str) -> str:
    """Replace numeric IDs, UUIDs, and long hex tokens in path segments with ``{id}``."""
    raw = (path or "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    parts = raw.split("/")
    out: list[str] = []
    for seg in parts:
        if not seg:
            out.append("")
        elif (
            _INT_ID_SEG_RE.fullmatch(seg)
            or _UUID_SEG_RE.fullmatch(seg)
            or _HEX_ID_SEG_RE.fullmatch(seg)
        ):
            out.append("{id}")
        else:
            out.append(seg)
    normalized = "/".join(out)
    return normalized or "/"


def _normalize_frontier_url(url: str) -> str | None:
    """Normalize an HTTP(S) URL for BFS deduplication (strips fragment)."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return None
    path = parsed.path or "/"
    return urlunsplit((scheme, parsed.netloc.lower(), path, parsed.query, ""))


def _extract_robots_disallowed(robots_text: str) -> tuple[str, ...]:
    """Parse ``Disallow`` directives applicable to ``*`` or ``ALKExplorer``."""
    disallowed: list[str] = []
    seen: set[str] = set()
    active_agent = False
    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, val = line.split(":", 1)
        fname = field.strip().lower()
        fval = val.strip()
        if fname == "user-agent":
            ua = fval.lower()
            active_agent = ua in ("*", "alkexplorer", "futureagi")
        elif fname == "disallow" and active_agent and fval:
            if fval not in seen:
                seen.add(fval)
                disallowed.append(fval)
    return tuple(sorted(disallowed))


def _is_path_disallowed(
    url: str,
    robot_parser: urllib.robotparser.RobotFileParser | None,
    disallowed_paths: Sequence[str],
) -> bool:
    if robot_parser is not None:
        try:
            if not robot_parser.can_fetch("*", url):
                return True
        except Exception:  # noqa: BLE001
            pass
    path = urlsplit(url).path or "/"
    for prefix in disallowed_paths:
        if prefix == "/":
            return True
        if path.startswith(prefix):
            return True
    return False


def _validate_auth_credential(auth_credential: Any) -> str:
    """Validate ``auth_credential`` shape, returning ``'password'`` or ``'session'``."""
    if not isinstance(auth_credential, Mapping) or not auth_credential:
        raise CaptureFailureError(
            CaptureFailureCode.UNSUPPORTED_AUTH,
            "auth_credential must be a non-empty mapping",
        )
    has_user_pass = "username" in auth_credential or "password" in auth_credential
    has_cookies = "cookies" in auth_credential
    has_storage = "local_storage" in auth_credential

    if has_user_pass and (has_cookies or has_storage):
        raise CaptureFailureError(
            CaptureFailureCode.UNSUPPORTED_AUTH,
            "auth_credential cannot mix username/password with session cookies/local_storage",
        )

    if has_user_pass:
        allowed_keys = {"username", "password", "login_url"}
        unknown = set(auth_credential.keys()) - allowed_keys
        if unknown:
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"unrecognized credential fields: {sorted(unknown)}",
            )
        username = auth_credential.get("username")
        password = auth_credential.get("password")
        if (
            not isinstance(username, str)
            or not username.strip()
            or not isinstance(password, str)
            or not password
        ):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                "credential login requires non-empty string username and password",
            )
        login_url = auth_credential.get("login_url")
        if login_url is not None and (
            not isinstance(login_url, str) or not login_url.strip()
        ):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                "login_url must be a non-empty string when provided",
            )
        return "password"

    if has_cookies or has_storage:
        allowed_keys = {"cookies", "local_storage", "origin"}
        unknown = set(auth_credential.keys()) - allowed_keys
        if unknown:
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"unrecognized session credential fields: {sorted(unknown)}",
            )
        if has_cookies:
            cookies = auth_credential.get("cookies")
            if not isinstance(cookies, (list, tuple)) or not cookies:
                raise CaptureFailureError(
                    CaptureFailureCode.UNSUPPORTED_AUTH,
                    "cookies credential must be a non-empty list of cookie objects",
                )
            for item in cookies:
                if (
                    not isinstance(item, Mapping)
                    or not isinstance(item.get("name"), str)
                    or not item.get("name")
                    or not isinstance(item.get("value"), str)
                ):
                    raise CaptureFailureError(
                        CaptureFailureCode.UNSUPPORTED_AUTH,
                        "each cookie entry requires string 'name' and 'value'",
                    )
        if has_storage:
            ls = auth_credential.get("local_storage")
            if not isinstance(ls, Mapping) or not ls:
                raise CaptureFailureError(
                    CaptureFailureCode.UNSUPPORTED_AUTH,
                    "local_storage credential must be a non-empty string mapping",
                )
            for k, v in ls.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raise CaptureFailureError(
                        CaptureFailureCode.UNSUPPORTED_AUTH,
                        "local_storage keys and values must be strings",
                    )
        return "session"

    raise CaptureFailureError(
        CaptureFailureCode.UNSUPPORTED_AUTH,
        "unrecognized auth credential shape; expected username/password, cookies, or local_storage",
    )


# Compatibility alias for the SSOT extractor in ``scrub.py``.
_extract_credential_secrets = extract_credential_secret_values


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects alias tokens/events to block YAML alias bombs."""

    def fetch_alias(self) -> Any:
        raise ValueError("YAML aliases are not allowed in openapi_spec")

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.events.AliasEvent):
            raise ValueError("YAML aliases are not allowed in openapi_spec")
        return super().compose_node(parent, index)


def parse_openapi_digest(
    raw_spec: str | bytes | Mapping[str, Any] | None,
) -> OpenApiDigest | None:
    """Parse an optional inline OpenAPI/Swagger spec (JSON or YAML, <= 1 MiB) into ``OpenApiDigest``."""
    if raw_spec is None:
        return None
    if isinstance(raw_spec, Mapping):
        doc: Any = dict(raw_spec)
    else:
        raw_bytes = (
            raw_spec if isinstance(raw_spec, bytes) else str(raw_spec).encode("utf-8")
        )
        if len(raw_bytes) > MAX_OPENAPI_BYTES:
            raise ValueError(
                f"openapi_spec exceeds {MAX_OPENAPI_BYTES} byte limit ({len(raw_bytes)} bytes)"
            )
        text = raw_bytes.decode("utf-8")
        if not text.strip():
            return None
        try:
            doc = json.loads(text)
        except ValueError:
            try:
                doc = yaml.load(text, Loader=_NoAliasSafeLoader)  # nosec B506 — SafeLoader subclass rejecting aliases
            except yaml.YAMLError as exc:
                raise ValueError(f"invalid openapi_spec YAML: {exc}") from exc

    if not isinstance(doc, Mapping):
        raise ValueError("openapi_spec must parse to a JSON/YAML mapping")

    try:
        expanded = json.dumps(doc, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"openapi_spec could not be serialized: {exc}") from exc
    if len(expanded) > MAX_OPENAPI_BYTES:
        raise ValueError(
            f"openapi_spec exceeds {MAX_OPENAPI_BYTES} byte limit ({len(expanded)} bytes)"
        )

    info = doc.get("info") if isinstance(doc.get("info"), Mapping) else {}
    title = str(info.get("title") or "")
    version = str(info.get("version") or "")

    servers: list[str] = []
    raw_servers = doc.get("servers")
    if isinstance(raw_servers, list):
        for srv in raw_servers:
            if isinstance(srv, Mapping) and srv.get("url"):
                servers.append(str(srv["url"]))
    elif doc.get("host"):
        base_path = str(doc.get("basePath") or "")
        schemes = doc.get("schemes")
        scheme = (
            str(schemes[0])
            if isinstance(schemes, list) and schemes
            else "https"
        )
        servers.append(f"{scheme}://{doc['host']}{base_path}")

    operations: list[dict[str, Any]] = []
    paths = doc.get("paths")
    if isinstance(paths, Mapping):
        for raw_path, path_item in paths.items():
            if not isinstance(path_item, Mapping):
                continue
            for method_key, op_obj in path_item.items():
                m_lower = str(method_key).strip().lower()
                if m_lower not in _OPENAPI_HTTP_METHODS or not isinstance(
                    op_obj, Mapping
                ):
                    continue
                params_out: list[dict[str, Any]] = []
                for p in op_obj.get("parameters") or ():
                    if isinstance(p, Mapping) and p.get("name"):
                        params_out.append(
                            {
                                "name": str(p["name"]),
                                "in": str(p.get("in") or ""),
                                "required": bool(p.get("required", False)),
                            }
                        )
                op_entry: dict[str, Any] = {
                    "method": m_lower.upper(),
                    "path": str(raw_path),
                    "operation_id": str(op_obj.get("operationId") or ""),
                    "summary": str(op_obj.get("summary") or ""),
                    "parameters": params_out,
                    "has_request_body": bool(op_obj.get("requestBody")),
                }
                operations.append(op_entry)

    schemas_out: dict[str, dict[str, Any]] = {}
    components = doc.get("components")
    raw_schemas = (
        components.get("schemas")
        if isinstance(components, Mapping)
        and isinstance(components.get("schemas"), Mapping)
        else doc.get("definitions")
    )
    if isinstance(raw_schemas, Mapping):
        for sname, sobj in raw_schemas.items():
            if isinstance(sobj, Mapping):
                schemas_out[str(sname)] = dict(sobj)

    return OpenApiDigest(
        title=title,
        version=version,
        servers=tuple(servers),
        operations=tuple(operations),
        schemas=schemas_out,
    )


def _diff_json_paths(
    left: Any,
    right: Any,
    *,
    prefix: str = "",
    out: set[str],
) -> None:
    """Collect dot-separated JSON paths whose values differ across two loads."""
    if type(left) is not type(right):
        if prefix:
            out.add(prefix)
        return
    if isinstance(left, Mapping):
        all_keys = set(left.keys()) | set(right.keys())
        for key in all_keys:
            child_path = f"{prefix}.{key}" if prefix else str(key)
            if key not in left or key not in right:
                out.add(child_path)
            else:
                _diff_json_paths(left[key], right[key], prefix=child_path, out=out)
        return
    if isinstance(left, list):
        if len(left) != len(right) and prefix:
            out.add(prefix)
        for a, b in zip(left, right):
            child_path = f"{prefix}[]" if prefix else "[]"
            _diff_json_paths(a, b, prefix=child_path, out=out)
        return
    if left != right and prefix:
        out.add(prefix)


class PerHostRateLimiter:
    """Thread-safe per-host rate limiter enforcing ``per_host_rps``."""

    def __init__(
        self,
        per_host_rps: float = 2.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if per_host_rps <= 0:
            raise ValueError("per_host_rps must be positive")
        self._min_interval = 1.0 / float(per_host_rps)
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._last_by_host: dict[str, float] = {}

    @property
    def min_interval_seconds(self) -> float:
        return self._min_interval

    def wait(self, host: str) -> float:
        """Sleep as needed to maintain ``per_host_rps`` for ``host``; return slept seconds."""
        key = _normalize_origin_host(host) or "_default"
        slept = 0.0
        with self._lock:
            now = self._clock()
            prev = self._last_by_host.get(key)
            if prev is not None:
                remaining = self._min_interval - (now - prev)
                if remaining > 0:
                    self._sleeper(remaining)
                    slept = remaining
                    now = self._clock()
            self._last_by_host[key] = now
        return slept


def _origin_write_patterns(raw_origin: str) -> tuple[str, ...]:
    """Convert a target URL or extra origin into ``LiveWebPolicy.allowed_write_patterns``."""
    text = (raw_origin or "").strip()
    if not text:
        return ()
    if "://" in text:
        try:
            parsed = urlsplit(text)
        except ValueError:
            return ()
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
        if scheme not in ("http", "https") or not host:
            return ()
        try:
            port = parsed.port
        except ValueError:
            return ()
        host_fmt = f"[{host}]" if ":" in host else host
        netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
        return (f"{scheme}://{netloc}/*",)
    host_part = text.split("/", 1)[0].strip().lower()
    if not host_part:
        return ()
    return (f"https://{host_part}/*", f"http://{host_part}/*")


def _normalize_robots_host(raw_host: str) -> str:
    """Normalize a hostname to lowercase ASCII/IDNA without brackets or trailing dots."""
    host = (raw_host or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return ""
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return ""
    return host


def _validate_robots_hop(url: str, *, check_dns: bool) -> str | None:
    """Validate one robots.txt HTTP(S) hop against SSRF and return the pinned IP (or ``None``).

    When ``check_dns=True``, resolves DNS once, rejects any forbidden/private IP across all
    returned records, and returns the exact validated IP string so the HTTP transport connects
    directly to that IP without a second DNS lookup (preventing DNS rebinding).
    When ``check_dns=False``, returns the normalized host string (or canonical IP for literals).
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return None
    if is_ssrf_url(url):
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    host = _normalize_robots_host(parsed.hostname)
    if not host:
        return None
    if _is_ip_literal(host):
        try:
            canonical = str(ipaddress.ip_address(host))
        except ValueError:
            # Public obfuscated IPv4 literal that passed is_ssrf_url; resolve to canonical IP.
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError:
                return None
            for info in infos:
                sockaddr = info[4]
                if sockaddr and sockaddr[0]:
                    ip_str = str(sockaddr[0]).split("%", 1)[0]
                    try:
                        if ip_str and not is_forbidden_ip(ip_str, allow_loopback=False):
                            return ip_str
                    except ValueError:
                        return None
            return None
        try:
            if is_forbidden_ip(canonical, allow_loopback=False):
                return None
        except ValueError:
            return None
        return canonical
    if not check_dns:
        return host
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    resolved_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if not ip_str:
            continue
        try:
            if is_forbidden_ip(ip_str, allow_loopback=False):
                return None
        except ValueError:
            return None
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    if not resolved_ips:
        return None
    if is_ssrf_url(url, resolved_ips=resolved_ips):
        return None
    return resolved_ips[0]


class _PinnedIPTransport(httpx.HTTPTransport):
    """``httpx.HTTPTransport`` that connects strictly to pre-validated IPs (anti-DNS-rebinding)."""

    def __init__(
        self,
        pinned_ips: dict[tuple[str, int], str],
        *,
        check_dns: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._pinned_ips = pinned_ips
        self._check_dns = check_dns

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme.lower()
        orig_host = _normalize_robots_host(request.url.host)
        port = request.url.port or (443 if scheme == "https" else 80)
        pinned_ip = self._pinned_ips.get((orig_host, port))
        if self._check_dns and not pinned_ip:
            raise httpx.ConnectError(
                f"refusing unvalidated robots.txt connection to {orig_host}:{port}",
                request=request,
            )
        if pinned_ip and pinned_ip != orig_host:
            headers = request.headers.copy()
            if "host" not in {k.lower() for k in headers.keys()}:
                default_port = 443 if scheme == "https" else 80
                host_fmt = f"[{orig_host}]" if ":" in orig_host else orig_host
                headers["Host"] = (
                    f"{host_fmt}:{port}" if port != default_port else host_fmt
                )
            extensions = dict(request.extensions)
            if scheme == "https" and "sni_hostname" not in extensions:
                extensions["sni_hostname"] = orig_host.encode("ascii")
            pinned_url = request.url.copy_with(host=pinned_ip)
            pinned_request = httpx.Request(
                method=request.method,
                url=pinned_url,
                headers=headers,
                stream=request.stream,
                extensions=extensions,
            )
            return super().handle_request(pinned_request)
        return super().handle_request(request)


_LOGIN_SUBMIT_FN_JS = """function(uSel, uVal, pVal) {
  const setVal = (el, val) => {
    if (!el) return;
    el.focus();
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    if (setter) setter.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const pw = this.querySelector('input[type="password"]');
  if (!pw) return {submitted: false};
  const form = pw.closest('form');
  const scope = form || this;
  const uEl = uSel ? scope.querySelector(uSel) : null;
  if (uEl) setVal(uEl, uVal);
  setVal(pw, pVal);
  const btn = scope.querySelector('button[type="submit"], input[type="submit"], button:not([type])');
  if (btn) { btn.click(); return {submitted: true, via: 'button'}; }
  if (form) { if (form.requestSubmit) form.requestSubmit(); else form.submit(); return {submitted: true, via: 'form'}; }
  return {submitted: false};
}"""


def _disallow_all_robots(robots_url: str) -> tuple[urllib.robotparser.RobotFileParser, tuple[str, ...]]:
    """Return an RFC 9309 fail-closed parser disallowing all paths when robots.txt is unavailable."""
    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    rp.parse(["User-agent: *", "Disallow: /"])
    return rp, ("/",)


def _ssrf_safe_fetch_robots(
    url: str,
    *,
    check_dns: bool = True,
    max_bytes: int = _MAX_ROBOTS_BYTES,
    max_redirects: int = _MAX_ROBOTS_REDIRECTS,
    timeout: float = 5.0,
) -> tuple[Literal["ok", "not_found", "unavailable"], str | None]:
    """Fetch robots.txt with per-hop SSRF/DNS pinning and RFC 9309 status classification.

    Returns ``("ok", text)`` for 2xx, ``("not_found", None)`` for 4xx (allow per RFC 9309),
    and ``("unavailable", None)`` for 5xx, SSRF blocks, redirect exhaustion, or unexpected encoding.
    """
    current_url = url
    pinned_ips: dict[tuple[str, int], str] = {}
    with _PinnedIPTransport(pinned_ips, check_dns=check_dns) as transport:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client:
            for hop in range(max_redirects + 1):
                parsed_hop = urlsplit(current_url)
                hop_scheme = (parsed_hop.scheme or "").lower()
                hop_host = _normalize_robots_host(parsed_hop.hostname or "")
                validated_ip = _validate_robots_hop(current_url, check_dns=check_dns)
                if validated_ip is None:
                    logger.debug(
                        "SSRF check blocked robots.txt hop for host=%s",
                        hop_host or "<invalid>",
                    )
                    return "unavailable", None
                hop_port = parsed_hop.port or (443 if hop_scheme == "https" else 80)
                pinned_ips[(hop_host, hop_port)] = validated_ip
                with client.stream(
                    "GET",
                    current_url,
                    headers={
                        "User-Agent": "ALKExplorer/1.0",
                        "Accept-Encoding": "identity",
                        "Connection": "close",
                    },
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        if hop >= max_redirects:
                            return "unavailable", None
                        location = (resp.headers.get("location") or "").strip()
                        if not location:
                            return "unavailable", None
                        current_url = urljoin(current_url, location)
                        continue
                    if 200 <= resp.status_code < 300:
                        content_encoding = (
                            resp.headers.get("content-encoding") or ""
                        ).strip().lower()
                        if content_encoding not in ("", "identity"):
                            logger.debug(
                                "Rejecting unexpected compressed robots.txt (%s) for host=%s",
                                content_encoding,
                                hop_host or "<invalid>",
                            )
                            return "unavailable", None
                        buf = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=_ROBOTS_STREAM_CHUNK_BYTES):
                            if not chunk:
                                continue
                            remaining = max_bytes - len(buf)
                            if remaining <= 0:
                                break
                            if len(chunk) >= remaining:
                                buf.extend(chunk[:remaining])
                                break
                            buf.extend(chunk)
                        return "ok", bytes(buf).decode("utf-8", errors="replace")
                    if 400 <= resp.status_code < 500:
                        return "not_found", None
                    return "unavailable", None
    return "unavailable", None


def _ssrf_safe_fetch_text(
    url: str,
    *,
    check_dns: bool = True,
    max_bytes: int = _MAX_ROBOTS_BYTES,
    max_redirects: int = _MAX_ROBOTS_REDIRECTS,
    timeout: float = 5.0,
) -> str | None:
    """Fetch a small text resource with per-hop SSRF/DNS pinning and a strict byte cap."""
    status, text = _ssrf_safe_fetch_robots(
        url,
        check_dns=check_dns,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
        timeout=timeout,
    )
    return text if status == "ok" else None


class Explorer:
    """Bounded autonomous website explorer producing a scrubbed ``SiteBlueprint``."""

    def __init__(
        self,
        session: BrowserSession,
        output_dir: Path,
        *,
        budget: ExplorerBudget | None = None,
        requested_max_states: int | None = None,
        extra_origins: Sequence[str] = (),
        capture_write_policy: CaptureWritePolicy | str = CaptureWritePolicy.BLOCK,
        auth_credential: Mapping[str, Any] | None = None,
        secret_values: Sequence[str] = (),
        openapi_spec: str | bytes | Mapping[str, Any] | None = None,
        retry_with_stealth: Callable[[], BrowserSession | None] | None = None,
        robots_fetcher: Callable[[str], str | None] | None = None,
        reload_delay_seconds: float = 2.0,
        nav_wait_seconds: float = 0.35,
        probe_max_steps: int = _MAX_PROBE_STEPS,
        max_reload_states: int = _MAX_RELOAD_STATES,
        prng_seed: int | None = None,
        capture_epoch_ms: int | None = None,
        check_dns: bool = True,
    ) -> None:
        self._session = session
        self._output_dir = Path(output_dir)
        self._budget = budget if budget is not None else ExplorerBudget()
        if requested_max_states is not None:
            self._max_states = min(
                max(1, int(requested_max_states)), self._budget.max_states
            )
        else:
            self._max_states = self._budget.max_states
        self._extra_origins = tuple(extra_origins)[:MAX_EXTRA_ORIGINS]
        self._write_policy = (
            capture_write_policy
            if isinstance(capture_write_policy, CaptureWritePolicy)
            else CaptureWritePolicy(str(capture_write_policy))
        )
        self._auth_credential = auth_credential
        self._explicit_secrets = tuple(str(s) for s in secret_values if s)
        self._openapi_spec = openapi_spec
        self._retry_with_stealth = retry_with_stealth
        self._robots_fetcher = robots_fetcher
        self._reload_delay_seconds = max(0.0, float(reload_delay_seconds))
        self._nav_wait_seconds = max(0.0, float(nav_wait_seconds))
        self._probe_max_steps = max(1, min(_MAX_PROBE_STEPS, int(probe_max_steps)))
        self._max_reload_states = max(0, min(_MAX_RELOAD_STATES, int(max_reload_states)))
        self._prng_seed = prng_seed
        self._capture_epoch_ms = capture_epoch_ms
        self._check_dns = bool(check_dns)
        self._active_target_url: str | None = None
        self._rate_limiter = PerHostRateLimiter(self._budget.per_host_rps)

    def _sandbox_write_patterns(
        self,
        allowed_sites: tuple[str, ...],
        *,
        target_url: str | None = None,
    ) -> tuple[str, ...]:
        """Build write patterns limited strictly to the target origin and ``extra_origins``."""
        patterns: list[str] = []
        effective_target = target_url or self._active_target_url
        if effective_target:
            patterns.extend(_origin_write_patterns(effective_target))
            for raw_extra in self._extra_origins:
                patterns.extend(_origin_write_patterns(str(raw_extra)))
        else:
            for entry in allowed_sites:
                patterns.extend(_origin_write_patterns(entry))
            for raw_extra in self._extra_origins:
                patterns.extend(_origin_write_patterns(str(raw_extra)))
        return tuple(dict.fromkeys(patterns))

    def _build_policy(
        self,
        allowed_sites: tuple[str, ...],
        *,
        allowed_write_patterns: tuple[str, ...] = (),
        target_url: str | None = None,
    ) -> LiveWebPolicy:
        effective_write_patterns = list(allowed_write_patterns)
        if self._write_policy == CaptureWritePolicy.SANDBOX_TENANT:
            effective_write_patterns = list(
                dict.fromkeys(
                    [
                        *self._sandbox_write_patterns(
                            allowed_sites, target_url=target_url
                        ),
                        *effective_write_patterns,
                    ]
                )
            )
        return LiveWebPolicy(
            egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
            allowed_sites=allowed_sites,
            read_only_writes=True,
            allowed_write_patterns=tuple(effective_write_patterns),
            block_heavy_media=True,
            check_dns=self._check_dns,
        )

    def _enable_network(self) -> None:
        try:
            self._session.cdp_call("Network.enable", {}, internal=True, timeout=5.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Network.enable skipped: %s", exc)

    def _fetch_robots(
        self, target_url: str
    ) -> tuple[urllib.robotparser.RobotFileParser | None, tuple[str, ...]]:
        parsed = urlsplit(target_url)
        robots_host = (parsed.hostname or "").strip().lower().rstrip(".")
        if (
            not robots_host
            or parsed.scheme.lower() not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or "@" in (parsed.netloc or "")
        ):
            return _disallow_all_robots("https://invalid.invalid/robots.txt")
        host_part = f"[{robots_host}]" if ":" in robots_host else robots_host
        try:
            port = parsed.port
        except ValueError:
            return _disallow_all_robots("https://invalid.invalid/robots.txt")
        authority = f"{host_part}:{port}" if port is not None else host_part
        robots_url = f"{parsed.scheme.lower()}://{authority}/robots.txt"
        robots_text: str | None = None
        fetch_status: Literal["ok", "not_found", "unavailable"] = "not_found"
        if self._robots_fetcher is not None:
            try:
                robots_text = self._robots_fetcher(robots_url)
                fetch_status = "ok"
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "robots_fetcher failed for host=%s (%s)",
                    robots_host,
                    type(exc).__name__,
                )
                return _disallow_all_robots(robots_url)
        else:
            try:
                fetch_status, robots_text = _ssrf_safe_fetch_robots(
                    robots_url,
                    check_dns=self._check_dns,
                    max_bytes=_MAX_ROBOTS_BYTES,
                    max_redirects=_MAX_ROBOTS_REDIRECTS,
                    timeout=5.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "robots.txt fetch unavailable for host=%s (%s)",
                    robots_host,
                    type(exc).__name__,
                )
                return _disallow_all_robots(robots_url)

        if fetch_status == "unavailable":
            return _disallow_all_robots(robots_url)
        if fetch_status == "not_found" or not robots_text or not robots_text.strip():
            return None, ()
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(robots_url)
        rp.parse(robots_text.splitlines())
        disallowed = _extract_robots_disallowed(robots_text)
        return rp, disallowed

    def _check_http_401_auth_challenge(
        self,
        recorder: CaptureRecorder,
        snap: Mapping[str, Any],
    ) -> None:
        for challenge in recorder.auth_challenges():
            www_auth = str(challenge.get("www_authenticate") or "")
            if _UNSUPPORTED_HTTP_AUTH_RE.search(www_auth):
                raise CaptureFailureError(
                    CaptureFailureCode.UNSUPPORTED_AUTH,
                    f"HTTP 401 WWW-Authenticate challenge ({www_auth.split()[0]}) is unsupported",
                )
        for doc_resp in snap.get("document_responses") or ():
            if not isinstance(doc_resp, Mapping):
                continue
            status = doc_resp.get("status")
            if status != 401:
                continue
            headers = doc_resp.get("headers")
            if isinstance(headers, Mapping):
                for hk, hv in headers.items():
                    if (
                        str(hk).strip().lower() == "www-authenticate"
                        and hv is not None
                        and _UNSUPPORTED_HTTP_AUTH_RE.search(str(hv))
                    ):
                        raise CaptureFailureError(
                            CaptureFailureCode.UNSUPPORTED_AUTH,
                            "HTTP 401 WWW-Authenticate challenge (Basic/NTLM/Negotiate) is unsupported",
                        )

    def _detect_bot_wall(self, snap: Mapping[str, Any]) -> tuple[bool, tuple[str, ...]]:
        health = classify_live_web_health(snap)
        signals = list(health.signals)
        blocked = health.status == "bot_challenge" and not health.cleared
        try:
            captcha_info = self._session.evaluate(_CAPTCHA_DETECT_JS, internal=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("CAPTCHA widget probe skipped: %s", exc)
            captcha_info = None
        if isinstance(captcha_info, Mapping) and captcha_info.get("detected"):
            blocked = True
            for sel in captcha_info.get("selectors") or ():
                signals.append(f"captcha:{sel}")
        return blocked, tuple(dict.fromkeys(signals))

    def _check_external_sso_redirect(
        self,
        *,
        allowed_sites: tuple[str, ...],
        recorder: CaptureRecorder,
        snap: Mapping[str, Any],
        prior_redirect_count: int,
        prior_refusal_count: int,
    ) -> None:
        cur_url = str(snap.get("url") or "")
        if cur_url.startswith(("http://", "https://")):
            cur_host = _normalize_origin_host(cur_url)
            if cur_host and not _host_is_allowed(cur_host, allowed_sites):
                raise CaptureFailureError(
                    CaptureFailureCode.UNSUPPORTED_AUTH,
                    f"login redirected to external SSO/OAuth/SAML host {cur_host!r}",
                )

        for redir in recorder.redirects()[prior_redirect_count:]:
            to_url = str(redir.get("to_url") or "")
            if to_url.startswith(("http://", "https://")):
                to_host = _normalize_origin_host(to_url)
                if to_host and not _host_is_allowed(to_host, allowed_sites):
                    raise CaptureFailureError(
                        CaptureFailureCode.UNSUPPORTED_AUTH,
                        f"login redirected to external SSO/OAuth/SAML host {to_host!r}",
                    )

        refusals = snap.get("refusals") or ()
        for refusal in refusals[prior_refusal_count:]:
            if not isinstance(refusal, Mapping):
                continue
            if (
                refusal.get("refusal_code") == "egress_blocked"
                and str(refusal.get("resource_type") or "").lower() in ("document", "")
            ):
                ref_url = str(refusal.get("url") or "")
                ref_host = _normalize_origin_host(ref_url)
                if ref_host and not _host_is_allowed(ref_host, allowed_sites):
                    raise CaptureFailureError(
                        CaptureFailureCode.UNSUPPORTED_AUTH,
                        f"login attempted external SSO/OAuth/SAML redirect to {ref_host!r}",
                    )

    def _detect_mfa_prompt(self, snap: Mapping[str, Any]) -> bool:
        try:
            probe = self._session.evaluate(_CHALLENGE_PROBE_JS, internal=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("MFA probe skipped: %s", exc)
            probe = None
        if isinstance(probe, Mapping):
            if probe.get("matched"):
                return True
            combined = f"{probe.get('title') or ''}\n{probe.get('text') or ''}".lower()
            if any(marker in combined for marker in _MFA_TEXT_INDICATORS):
                return True
        dom_text = f"{snap.get('title') or ''}\n{snap.get('dom_text') or ''}".lower()
        return any(marker in dom_text for marker in _MFA_TEXT_INDICATORS)

    def _perform_login(
        self,
        *,
        target_url: str,
        allowed_sites: tuple[str, ...],
        recorder: CaptureRecorder,
    ) -> None:
        assert self._auth_credential is not None
        kind = _validate_auth_credential(self._auth_credential)

        if kind == "session":
            cookies = self._auth_credential.get("cookies")
            if isinstance(cookies, (list, tuple)) and cookies:
                cdp_cookies: list[dict[str, Any]] = []
                for c in cookies:
                    entry = {
                        k: c[k]
                        for k in (
                            "name",
                            "value",
                            "domain",
                            "path",
                            "url",
                            "secure",
                            "httpOnly",
                            "sameSite",
                            "expires",
                        )
                        if k in c and c[k] is not None
                    }
                    if "url" not in entry and "domain" not in entry:
                        entry["url"] = target_url
                    cdp_cookies.append(entry)
                try:
                    self._session.cdp_call(
                        "Network.setCookies",
                        {"cookies": cdp_cookies},
                        internal=True,
                        timeout=5.0,
                    )
                except (_CdpProtocolError, RuntimeError):
                    for cookie_item in cdp_cookies:
                        self._session.cdp_call(
                            "Network.setCookie",
                            cookie_item,
                            internal=True,
                            timeout=5.0,
                        )

            ls = self._auth_credential.get("local_storage")
            if isinstance(ls, Mapping) and ls:
                ls_origin = str(self._auth_credential.get("origin") or target_url)
                self._rate_limiter.wait(_normalize_origin_host(ls_origin))
                self._session.navigate(
                    ls_origin, wait_seconds=self._nav_wait_seconds, internal=True
                )
                set_js = (
                    "(() => { "
                    f"const data = {json.dumps(dict(ls))}; "
                    "for (const [k, v] of Object.entries(data)) { window.localStorage.setItem(k, String(v)); } "
                    "return true; })()"
                )
                self._session.evaluate(set_js, internal=True)

            self._rate_limiter.wait(_normalize_origin_host(target_url))
            self._session.navigate(
                target_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=3.0)
            return

        # Credential (username + password) login.
        raw_login_url = str(self._auth_credential.get("login_url") or target_url).strip()
        parsed_login = urlsplit(raw_login_url)
        if (
            parsed_login.username is not None
            or parsed_login.password is not None
            or "@" in (parsed_login.netloc or "")
        ):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                "login_url must not contain embedded userinfo credentials",
            )
        login_url = raw_login_url
        login_host = _normalize_origin_host(login_url)
        if not _host_is_allowed(login_host, allowed_sites):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"login_url host {login_host!r} is outside target registrable domain and extra_origins",
            )

        prior_redirects = len(recorder.redirects())
        prior_refusals = len(self._session.snapshot().get("refusals") or ())

        if _normalize_frontier_url(login_url) != _normalize_frontier_url(target_url):
            self._rate_limiter.wait(login_host)
            self._session.navigate(
                login_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=3.0)

        snap = self._session.snapshot()
        self._check_http_401_auth_challenge(recorder, snap)
        self._check_external_sso_redirect(
            allowed_sites=allowed_sites,
            recorder=recorder,
            snap=snap,
            prior_redirect_count=prior_redirects,
            prior_refusal_count=prior_refusals,
        )
        bot_blocked, bot_signals = self._detect_bot_wall(snap)
        if bot_blocked:
            raise CaptureFailureError(
                CaptureFailureCode.BOT_WALL,
                f"bot wall or CAPTCHA on login page ({', '.join(bot_signals)})",
            )

        form_info = self._session.evaluate(_LOGIN_FORM_DISCOVER_JS, internal=True)
        if not isinstance(form_info, Mapping) or not form_info.get("found"):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                "no password input form found on login page",
            )

        action_url = str(form_info.get("action_url") or login_url)
        action_host = _normalize_origin_host(action_url)
        if action_host and not _host_is_allowed(action_host, allowed_sites):
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"login form posts to external host {action_host!r}",
            )

        username = str(self._auth_credential["username"])
        credential_value = str(self._auth_credential["password"])
        user_sel = str(form_info.get("user_selector") or "")

        # Temporarily permit the login POST while submitting credentials, then restore immediately.
        parsed_action = urlsplit(action_url)
        login_write_patterns: tuple[str, ...] = ()
        if parsed_action.scheme in ("http", "https") and parsed_action.netloc:
            action_base = f"{parsed_action.scheme}://{parsed_action.netloc}"
            login_write_patterns = tuple(
                dict.fromkeys(
                    (
                        action_url,
                        f"{action_base}{parsed_action.path or '/'}*",
                        login_url,
                    )
                )
            )
        if login_write_patterns:
            self._session.arm_live_web_guard(
                self._build_policy(
                    allowed_sites, allowed_write_patterns=login_write_patterns
                )
            )

        post_submit_prior_redirects = len(recorder.redirects())
        post_submit_prior_refusals = len(self._session.snapshot().get("refusals") or ())
        try:
            self._rate_limiter.wait(action_host or login_host)
            self._session.call_function_on_document(
                _LOGIN_SUBMIT_FN_JS, [user_sel, username, credential_value]
            )
            if self._nav_wait_seconds > 0:
                time.sleep(self._nav_wait_seconds)
            recorder.flush(timeout=3.0)
        finally:
            # Always restore strict write guard after login submit.
            self._session.arm_live_web_guard(self._build_policy(allowed_sites))

        post_snap = self._session.snapshot()
        self._check_external_sso_redirect(
            allowed_sites=allowed_sites,
            recorder=recorder,
            snap=post_snap,
            prior_redirect_count=post_submit_prior_redirects,
            prior_refusal_count=post_submit_prior_refusals,
        )
        post_bot, post_bot_signals = self._detect_bot_wall(post_snap)
        if post_bot:
            raise CaptureFailureError(
                CaptureFailureCode.BOT_WALL,
                f"bot wall or CAPTCHA after login submit ({', '.join(post_bot_signals)})",
            )
        if self._detect_mfa_prompt(post_snap):
            raise CaptureFailureError(
                CaptureFailureCode.MFA_REQUIRED,
                "MFA/OTP/2FA/WebAuthn challenge detected after login submit",
            )

    def _save_content_addressed(
        self, subdir: Path, data: bytes, *, suffix: str = ""
    ) -> str:
        subdir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        filename = f"{digest}{suffix}"
        target = subdir / filename
        if not target.exists():
            tmp = subdir / f".{filename}.{os.getpid()}.tmp"
            tmp.write_bytes(data)
            tmp.replace(target)
        return f"{subdir.name}/{filename}"

    def _capture_state(
        self,
        *,
        state_id: int,
        url: str,
        scrub_ctx: ScrubContext,
        seen_by_template: dict[str, list[str]],
    ) -> tuple[StateCapture | None, dict[str, Any]]:
        """Capture screenshot, AX tree, pruned DOM skeleton, links, forms, and design tokens."""
        raw_inspect = self._session.evaluate(_PAGE_INSPECT_JS, internal=True)
        info: dict[str, Any] = (
            dict(raw_inspect) if isinstance(raw_inspect, Mapping) else {}
        )
        actual_url = str(info.get("url") or url)
        title = str(info.get("title") or "")

        png_bytes = self._session.screenshot()
        dhash = compute_dhash(png_bytes) or hashlib.sha256(png_bytes or actual_url.encode("utf-8")).hexdigest()[:16]
        path_template = _templatize_path(urlsplit(actual_url).path)

        # Deduplicate states by (path_template, dhash).
        for existing_dhash in seen_by_template.get(path_template, ()):
            if existing_dhash == dhash:
                return None, info
            dist = hamming_distance(existing_dhash, dhash)
            if dist is not None and dist <= _DEFAULT_DHASH_DEDUP_THRESHOLD:
                return None, info

        seen_by_template.setdefault(path_template, []).append(dhash)

        # Save screenshot under reference/state_<id>.png AND content-addressed ref.
        ref_dir = self._output_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        ref_path = ref_dir / f"state_{state_id}.png"
        ref_path.write_bytes(png_bytes)
        if png_bytes:
            self._save_content_addressed(
                self._output_dir / "bodies", png_bytes, suffix=""
            )
        screenshot_ref = f"reference/state_{state_id}.png"

        # Capture & scrub AX tree.
        try:
            ax_tree = self._session.cdp_call(
                "Accessibility.getFullAXTree", {}, internal=True, timeout=5.0
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Accessibility.getFullAXTree skipped: %s", exc)
            ax_tree = {"nodes": []}
        ax_bytes = scrub_body_bytes(
            json.dumps(ax_tree, ensure_ascii=False).encode("utf-8"),
            "application/json",
            scrub_ctx,
        )
        ax_ref = self._save_content_addressed(
            self._output_dir / "ax", ax_bytes, suffix=".json"
        )

        # Scrub & save pruned DOM skeleton.
        skeleton = info.get("skeleton") if isinstance(info.get("skeleton"), Mapping) else {}
        dom_bytes = scrub_body_bytes(
            json.dumps(skeleton, ensure_ascii=False).encode("utf-8"),
            "application/json",
            scrub_ctx,
        )
        dom_ref = self._save_content_addressed(
            self._output_dir / "dom", dom_bytes, suffix=".json"
        )

        state = StateCapture(
            id=state_id,
            url=scrub_url(actual_url, scrub_ctx, strip_query=False),
            path_template=scrub_ctx.scrub_text(path_template, _scrub_inline_urls=False),
            title=scrub_ctx.scrub_text(title),
            screenshot_ref=screenshot_ref,
            ax_tree_ref=ax_ref,
            dom_skeleton_ref=dom_ref,
            dhash=dhash,
        )
        return state, info

    def _run_flow_probes(
        self,
        *,
        seeds: Sequence[dict[str, Any]],
        recorder: CaptureRecorder,
        scrub_ctx: ScrubContext,
        deadline: float,
    ) -> tuple[list[InteractionFlow], bool]:
        max_flows = (
            max(1, int(math.floor(self._max_states * 0.4)))
            if self._max_states > 0
            else 0
        )
        if max_flows == 0 or not seeds:
            return [], False

        flows: list[InteractionFlow] = []
        truncated = False
        for idx, seed in enumerate(seeds[:max_flows]):
            if time.monotonic() >= deadline:
                truncated = True
                break
            state_url = str(seed.get("state_url") or "")
            if not state_url:
                continue
            seed_kind = str(seed.get("kind") or "")
            # Never execute destructive seeds or re-submit login password forms.
            if seed_kind == "form":
                if seed.get("has_password"):
                    continue
                if is_destructive_link(
                    text=str(seed.get("submit_text") or ""),
                    aria_label=str(seed.get("submit_aria") or ""),
                    href=str(seed.get("action") or ""),
                ):
                    continue
            elif seed_kind == "widget":
                if is_destructive_link(
                    text=str(seed.get("text") or ""),
                    aria_label=str(seed.get("aria_label") or ""),
                ):
                    continue

            self._rate_limiter.wait(_normalize_origin_host(state_url))
            recorder.set_current_state(seed.get("state_id"))
            self._session.navigate(
                state_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=2.0)

            before_info = self._session.evaluate(
                "({url: String(window.location.href || ''), title: String(document.title || ''), "
                "len: String((document.body && document.body.innerText) || '').length})",
                internal=True,
            )
            before_map = before_info if isinstance(before_info, Mapping) else {}
            url_before = scrub_url(
                str(before_map.get("url") or state_url), scrub_ctx, strip_query=False
            )
            exchanges_before = {ex.id for ex in recorder.exchanges()}
            steps: list[dict[str, Any]] = []

            if seed_kind == "form":
                form_index = int(seed.get("form_index") or 0)
                fields = list(seed.get("fields") or ())[: max(0, self._probe_max_steps - 1)]
                for fi_idx, field in enumerate(fields):
                    if len(steps) >= self._probe_max_steps - 1:
                        break
                    ftype = str(field.get("type") or "text").lower()
                    fname = str(field.get("name") or "")
                    fid = str(field.get("id") or "")
                    sample = (
                        "probe@example.test"
                        if ftype == "email"
                        else ("1" if ftype == "number" else "sample query")
                    )
                    fill_js = (
                        "(() => {"
                        f"  const form = document.querySelectorAll('form')[{form_index}];"
                        "  if (!form) return false;"
                        f"  const name = {json.dumps(fname)}; const fid = {json.dumps(fid)};"
                        "  let el = fid ? form.querySelector('#' + CSS.escape(fid)) : null;"
                        "  if (!el && name) el = form.querySelector('[name=' + JSON.stringify(name) + ']');"
                        "  if (!el) return false;"
                        "  if (el.tagName === 'SELECT') {"
                        "    const opt = Array.from(el.options).find(o => o.value);"
                        "    if (opt) { el.value = opt.value; el.dispatchEvent(new Event('change', {bubbles: true})); return true; }"
                        "    return false;"
                        "  }"
                        "  if (el.type === 'checkbox' || el.type === 'radio') {"
                        "    el.checked = true; el.dispatchEvent(new Event('change', {bubbles: true})); return true;"
                        "  }"
                        "  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
                        "  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
                        f"  if (setter) setter.call(el, {json.dumps(sample)}); else el.value = {json.dumps(sample)};"
                        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
                        "  el.dispatchEvent(new Event('change', {bubbles: true}));"
                        "  return true;"
                        "})()"
                    )
                    ok = bool(self._session.evaluate(fill_js, internal=True))
                    raw_field = fname or fid or f"field_{fi_idx}"
                    steps.append(
                        {
                            "step": fi_idx + 1,
                            "action": "fill",
                            "field": scrub_ctx.scrub_text(raw_field),
                            "ok": ok,
                        }
                    )

                if len(steps) < self._probe_max_steps:
                    submit_js = (
                        "(() => {"
                        f"  const form = document.querySelectorAll('form')[{form_index}];"
                        "  if (!form) return false;"
                        "  const btn = form.querySelector('button[type=\"submit\"], input[type=\"submit\"], button:not([type])');"
                        "  if (btn) { btn.click(); return true; }"
                        "  if (form.requestSubmit) { form.requestSubmit(); return true; }"
                        "  form.submit(); return true;"
                        "})()"
                    )
                    ok = bool(self._session.evaluate(submit_js, internal=True))
                    steps.append(
                        {"step": len(steps) + 1, "action": "submit_form", "ok": ok}
                    )
            elif seed_kind == "widget":
                widget_index = int(seed.get("widget_index") or 0)
                click_js = (
                    "(() => {"
                    f"  const btn = document.querySelectorAll('button, [role=\"button\"]')[{widget_index}];"
                    "  if (!btn || btn.disabled) return false;"
                    "  btn.click(); return true;"
                    "})()"
                )
                ok = bool(self._session.evaluate(click_js, internal=True))
                raw_label = str(seed.get("text") or seed.get("aria_label") or "")
                steps.append(
                    {
                        "step": 1,
                        "action": "click_widget",
                        "label": scrub_ctx.scrub_text(raw_label),
                        "ok": ok,
                    }
                )

            if self._nav_wait_seconds > 0:
                time.sleep(self._nav_wait_seconds)
            recorder.flush(timeout=2.0)

            after_info = self._session.evaluate(
                "({url: String(window.location.href || ''), title: String(document.title || ''), "
                "len: String((document.body && document.body.innerText) || '').length})",
                internal=True,
            )
            after_map = after_info if isinstance(after_info, Mapping) else {}
            url_after = scrub_url(
                str(after_map.get("url") or state_url), scrub_ctx, strip_query=False
            )
            new_exchange_ids = tuple(
                ex.id for ex in recorder.exchanges() if ex.id not in exchanges_before
            )
            if seed_kind == "form" and seed.get("action"):
                scrubbed_seed_val = scrub_url(
                    str(seed["action"]), scrub_ctx, strip_query=False
                )
            else:
                raw_seed_val = str(seed.get("action") or seed.get("text") or idx)
                if raw_seed_val.startswith(("http://", "https://")):
                    scrubbed_seed_val = scrub_url(
                        raw_seed_val, scrub_ctx, strip_query=False
                    )
                else:
                    scrubbed_seed_val = scrub_ctx.scrub_text(raw_seed_val)
            flows.append(
                InteractionFlow(
                    id=f"flow_{idx}",
                    seed=f"{seed_kind}:{scrubbed_seed_val}",
                    steps=tuple(steps[: self._probe_max_steps]),
                    url_before=url_before,
                    url_after=url_after,
                    exchanges=new_exchange_ids,
                    dom_diff={
                        "before_len": int(before_map.get("len") or 0),
                        "after_len": int(after_map.get("len") or 0),
                        "title_before": scrub_ctx.scrub_text(
                            str(before_map.get("title") or "")
                        ),
                        "title_after": scrub_ctx.scrub_text(
                            str(after_map.get("title") or "")
                        ),
                        "url_changed": url_before != url_after,
                    },
                )
            )
        return flows, truncated

    def _detect_volatility(
        self,
        *,
        states: Sequence[StateCapture],
        state_raw_urls: Mapping[int, str],
        recorder: CaptureRecorder,
        deadline: float,
    ) -> VolatileRules:
        volatile_params: set[str] = set()
        volatile_json_paths: set[str] = set()
        volatile_headers: set[str] = set()

        for state in states[: self._max_reload_states]:
            if time.monotonic() >= deadline:
                break
            raw_url = state_raw_urls.get(state.id, state.url)
            host = _normalize_origin_host(raw_url)
            recorder.set_current_state(state.id)

            before_1 = {ex.id for ex in recorder.exchanges()}
            self._rate_limiter.wait(host)
            self._session.navigate(
                raw_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=2.0)
            batch_1 = [ex for ex in recorder.exchanges() if ex.id not in before_1]

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._reload_delay_seconds > 0:
                time.sleep(min(self._reload_delay_seconds, remaining))

            before_2 = {ex.id for ex in recorder.exchanges()}
            self._rate_limiter.wait(host)
            self._session.navigate(
                raw_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=2.0)
            batch_2 = [ex for ex in recorder.exchanges() if ex.id not in before_2]

            by_key_1: dict[tuple[str, str, str], Exchange] = {}
            for ex in batch_1:
                by_key_1.setdefault((ex.method, ex.origin, ex.path), ex)
            by_key_2: dict[tuple[str, str, str], Exchange] = {}
            for ex in batch_2:
                by_key_2.setdefault((ex.method, ex.origin, ex.path), ex)

            for key, ex1 in by_key_1.items():
                ex2 = by_key_2.get(key)
                if ex2 is None:
                    continue
                q1 = dict(ex1.query)
                q2 = dict(ex2.query)
                for qk in set(q1.keys()) | set(q2.keys()):
                    if q1.get(qk) != q2.get(qk):
                        volatile_params.add(qk)

                h1 = {k.lower(): v for k, v in ex1.resp_headers.items()}
                h2 = {k.lower(): v for k, v in ex2.resp_headers.items()}
                for hk in set(h1.keys()) | set(h2.keys()):
                    if h1.get(hk) != h2.get(hk):
                        volatile_headers.add(hk)

                if (
                    ex1.resp_body_ref
                    and ex2.resp_body_ref
                    and ex1.resp_body_ref != ex2.resp_body_ref
                    and ("json" in ex1.mime.lower() or "json" in ex2.mime.lower())
                ):
                    try:
                        p1 = recorder.body_path(ex1.resp_body_ref)
                        p2 = recorder.body_path(ex2.resp_body_ref)
                        obj1 = json.loads(p1.read_text(encoding="utf-8"))
                        obj2 = json.loads(p2.read_text(encoding="utf-8"))
                        _diff_json_paths(obj1, obj2, out=volatile_json_paths)
                    except (OSError, ValueError):
                        pass

        return VolatileRules(
            volatile_params=tuple(sorted(volatile_params)),
            volatile_json_paths=tuple(sorted(volatile_json_paths)),
            volatile_headers=tuple(sorted(volatile_headers)),
            token_sort_params=(),
        )

    def _detect_spa_fallback_prefixes(
        self, exchanges: Sequence[Exchange]
    ) -> tuple[str, ...]:
        """Detect SPA fallback prefixes when distinct HTML paths serve identical body digests."""
        paths_by_digest: dict[str, set[str]] = {}
        for ex in exchanges:
            if (
                ex.method == "GET"
                and ex.status == 200
                and ex.resp_body_ref
                and "text/html" in ex.mime.lower()
            ):
                paths_by_digest.setdefault(ex.resp_body_ref, set()).add(ex.path)
        prefixes: set[str] = set()
        for paths in paths_by_digest.values():
            if len(paths) < 2:
                continue
            split_paths = [p.strip("/").split("/") for p in sorted(paths)]
            common: list[str] = []
            for parts in zip(*split_paths):
                if len(set(parts)) == 1 and parts[0]:
                    common.append(parts[0])
                else:
                    break
            prefixes.add("/" + "/".join(common) if common else "/")
        return tuple(sorted(prefixes))

    def explore(self, target_url: str) -> SiteBlueprint:
        """Run bounded autonomous capture against ``target_url`` and persist ``blueprint.json``."""
        parsed_target = urlsplit((target_url or "").strip())
        if parsed_target.scheme.lower() not in ("http", "https") or not parsed_target.hostname:
            raise ValueError(f"target_url must be an absolute http(s) URL: {target_url!r}")

        transport = self._session._transport
        if transport is None:
            raise RuntimeError("BrowserSession must be started before running Explorer")

        self._output_dir.mkdir(parents=True, exist_ok=True)
        start_mono = time.monotonic()
        deadline = start_mono + float(self._budget.wall_seconds)
        target_host = _normalize_origin_host(target_url)
        allowed_sites = _build_allowed_sites(target_host, self._extra_origins)
        all_secrets = tuple(
            dict.fromkeys(
                [
                    *self._explicit_secrets,
                    *extract_credential_secret_values(self._auth_credential),
                ]
            )
        )
        scrub_ctx = ScrubContext(secret_values=all_secrets)
        body_dir = self._output_dir / "bodies"

        # Parse optional OpenAPI spec upfront so malformed or >1 MiB specs fail fast.
        openapi_digest = parse_openapi_digest(self._openapi_spec)

        recorder = CaptureRecorder(
            transport,
            body_dir,
            budget=self._budget,
            scrub_ctx=scrub_ctx,
            session_id=self._session._session_id,
        )

        try:
            self._active_target_url = target_url
            self._enable_network()
            self._session.set_blocked_write_hook(recorder.on_blocked_write)
            self._session.arm_live_web_guard(self._build_policy(allowed_sites))

            # Step 0 — Pre-flight: robots.txt, initial load, HTTP 401 check, bot wall + stealth retry.
            robot_parser, robots_disallowed = self._fetch_robots(target_url)
            self._rate_limiter.wait(target_host)
            self._session.navigate(
                target_url, wait_seconds=self._nav_wait_seconds, internal=True
            )
            recorder.flush(timeout=3.0)
            snap = self._session.snapshot()
            self._check_http_401_auth_challenge(recorder, snap)

            bot_blocked, bot_signals = self._detect_bot_wall(snap)
            if bot_blocked and self._retry_with_stealth is not None:
                maybe_new_session = self._retry_with_stealth()
                if maybe_new_session is not None and maybe_new_session is not self._session:
                    recorder.detach()
                    self._session.set_blocked_write_hook(None)
                    self._session = maybe_new_session
                    new_transport = self._session._transport
                    if new_transport is None:
                        raise RuntimeError(
                            "retry_with_stealth returned an unstarted BrowserSession"
                        )
                    recorder = CaptureRecorder(
                        new_transport,
                        body_dir,
                        budget=self._budget,
                        scrub_ctx=scrub_ctx,
                        session_id=self._session._session_id,
                    )
                    self._enable_network()
                    self._session.set_blocked_write_hook(recorder.on_blocked_write)
                    self._session.arm_live_web_guard(self._build_policy(allowed_sites))
                self._rate_limiter.wait(target_host)
                self._session.navigate(
                    target_url, wait_seconds=self._nav_wait_seconds, internal=True
                )
                recorder.flush(timeout=3.0)
                snap = self._session.snapshot()
                self._check_http_401_auth_challenge(recorder, snap)
                bot_blocked, bot_signals = self._detect_bot_wall(snap)

            if bot_blocked:
                raise CaptureFailureError(
                    CaptureFailureCode.BOT_WALL,
                    f"bot wall or CAPTCHA detected ({', '.join(bot_signals)})",
                )

            # Step 1 — Optional Login.
            if self._auth_credential is not None:
                self._perform_login(
                    target_url=target_url,
                    allowed_sites=allowed_sites,
                    recorder=recorder,
                )

            # Step 2 — Frontier BFS.
            frontier: deque[str] = deque()
            queued: set[str] = set()
            norm_start = _normalize_frontier_url(target_url)
            if norm_start:
                frontier.append(norm_start)
                queued.add(norm_start)
            current_after_login = _normalize_frontier_url(
                str(self._session.snapshot().get("url") or "")
            )
            if (
                current_after_login
                and current_after_login not in queued
                and _host_is_allowed(_normalize_origin_host(current_after_login), allowed_sites)
                and not _is_path_disallowed(
                    current_after_login, robot_parser, robots_disallowed
                )
                and not is_destructive_link(href=current_after_login)
            ):
                frontier.append(current_after_login)
                queued.add(current_after_login)

            states: list[StateCapture] = []
            state_raw_urls: dict[int, str] = {}
            seen_by_template: dict[str, list[str]] = {}
            probe_seeds: list[dict[str, Any]] = []
            palette_acc: list[str] = []
            fonts_acc: list[str] = []
            spacing_acc: list[str] = []
            landmarks_acc: dict[str, dict[str, str]] = {}
            truncated = False
            first_visit = True

            while frontier:
                if len(states) >= self._max_states:
                    truncated = True
                    break
                if time.monotonic() >= deadline:
                    truncated = True
                    break

                next_url = frontier.popleft()
                if is_destructive_link(href=next_url):
                    continue
                if _is_path_disallowed(next_url, robot_parser, robots_disallowed):
                    continue
                next_host = _normalize_origin_host(next_url)
                if not _host_is_allowed(next_host, allowed_sites):
                    continue

                state_id = len(states)
                recorder.set_current_state(state_id)

                # Skip re-navigating if we are already positioned on the initial URL.
                already_on_page = False
                if first_visit:
                    first_visit = False
                    try:
                        cur_href = str(
                            self._session.evaluate("window.location.href", internal=True)
                            or ""
                        )
                        already_on_page = (
                            _normalize_frontier_url(cur_href) == next_url
                        )
                    except Exception:  # noqa: BLE001
                        already_on_page = False

                if not already_on_page:
                    self._rate_limiter.wait(next_host)
                    self._session.navigate(
                        next_url, wait_seconds=self._nav_wait_seconds, internal=True
                    )
                    recorder.flush(timeout=2.0)

                captured_state, page_info = self._capture_state(
                    state_id=state_id,
                    url=next_url,
                    scrub_ctx=scrub_ctx,
                    seen_by_template=seen_by_template,
                )
                if captured_state is not None:
                    states.append(captured_state)
                    state_raw_urls[captured_state.id] = next_url

                    tokens = page_info.get("tokens")
                    if isinstance(tokens, Mapping):
                        for item in tokens.get("palette") or ():
                            s = str(item)
                            if s and s not in palette_acc:
                                palette_acc.append(s)
                        for item in tokens.get("fonts") or ():
                            s = str(item)
                            if s and s not in fonts_acc:
                                fonts_acc.append(s)
                        for item in tokens.get("spacing") or ():
                            s = str(item)
                            if s and s not in spacing_acc:
                                spacing_acc.append(s)
                        raw_lm = tokens.get("landmarks")
                        if isinstance(raw_lm, Mapping):
                            for lm_key, lm_val in raw_lm.items():
                                if lm_key not in landmarks_acc and isinstance(
                                    lm_val, Mapping
                                ):
                                    landmarks_acc[str(lm_key)] = {
                                        str(k): str(v) for k, v in lm_val.items()
                                    }

                    for form in page_info.get("forms") or ():
                        if isinstance(form, Mapping):
                            probe_seeds.append(
                                {
                                    **dict(form),
                                    "kind": "form",
                                    "state_id": captured_state.id,
                                    "state_url": next_url,
                                }
                            )
                    for widget in page_info.get("widgets") or ():
                        if isinstance(widget, Mapping):
                            probe_seeds.append(
                                {
                                    **dict(widget),
                                    "kind": "widget",
                                    "state_id": captured_state.id,
                                    "state_url": next_url,
                                }
                            )

                # Discover same-site <a href> links.
                for link in page_info.get("links") or ():
                    if not isinstance(link, Mapping):
                        continue
                    href = str(link.get("href") or "")
                    text = str(link.get("text") or "")
                    aria = str(link.get("aria_label") or "")
                    if is_destructive_link(text=text, aria_label=aria, href=href):
                        continue
                    norm_href = _normalize_frontier_url(href)
                    if not norm_href or norm_href in queued:
                        continue
                    if not _host_is_allowed(
                        _normalize_origin_host(norm_href), allowed_sites
                    ):
                        continue
                    if _is_path_disallowed(norm_href, robot_parser, robots_disallowed):
                        continue
                    queued.add(norm_href)
                    frontier.append(norm_href)

            # Step 3 — Bounded Flow Probes.
            flows, probes_truncated = self._run_flow_probes(
                seeds=probe_seeds,
                recorder=recorder,
                scrub_ctx=scrub_ctx,
                deadline=deadline,
            )
            truncated = truncated or probes_truncated

            # Step 4 — Differential Reload Volatility Detection.
            volatile_rules = self._detect_volatility(
                states=states,
                state_raw_urls=state_raw_urls,
                recorder=recorder,
                deadline=deadline,
            )

            recorder.flush(timeout=5.0)
            exchanges = recorder.exchanges()
            mutations = recorder.mutations()
            origins = recorder.origins()
            spa_prefixes = self._detect_spa_fallback_prefixes(exchanges)

            # Step 5 — OpenAPI Fusion & Blueprint Persistence.
            capture_epoch_ms = (
                int(self._capture_epoch_ms)
                if self._capture_epoch_ms is not None
                else int(time.time() * 1000)
            )
            slug = _canonical_slug(target_host)
            prng_seed = (
                int(self._prng_seed)
                if self._prng_seed is not None
                else int(
                    hashlib.sha256(f"{slug}:{capture_epoch_ms}".encode("utf-8")).hexdigest()[:8],
                    16,
                )
            )
            blueprint = SiteBlueprint(
                target_url=scrub_url(target_url, scrub_ctx, strip_query=False),
                canonical_slug=slug,
                capture_epoch_ms=capture_epoch_ms,
                prng_seed=prng_seed,
                origins=origins,
                states=tuple(states),
                exchanges=exchanges,
                flows=tuple(flows),
                mutations=mutations,
                volatile_params=volatile_rules,
                design_tokens=DesignTokens(
                    palette=tuple(palette_acc[:32]),
                    fonts=tuple(fonts_acc[:16]),
                    spacing=tuple(spacing_acc[:24]),
                    landmarks=landmarks_acc,
                ),
                spa_fallback_prefixes=spa_prefixes,
                realtime_required=recorder.realtime_required,
                openapi=openapi_digest,
                robots_disallowed=robots_disallowed,
                truncated=bool(truncated or recorder.truncated),
                self_check=None,
            )

            bp_path = self._output_dir / "blueprint.json"
            bp_tmp = self._output_dir / f".blueprint.json.{os.getpid()}.tmp"
            bp_tmp.write_text(
                blueprint.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
            bp_tmp.replace(bp_path)

            cookies_seed = recorder.cookies_seed()
            if cookies_seed:
                cs_path = self._output_dir / "cookies_seed.json"
                cs_tmp = self._output_dir / f".cookies_seed.json.{os.getpid()}.tmp"
                cs_tmp.write_text(
                    json.dumps(cookies_seed, indent=2) + "\n", encoding="utf-8"
                )
                cs_tmp.replace(cs_path)

            return blueprint
        finally:
            self._active_target_url = None
            recorder.detach()
            self._session.set_blocked_write_hook(None)


__all__ = [
    "DESTRUCTIVE_LINK_RE",
    "Explorer",
    "MAX_EXTRA_ORIGINS",
    "MAX_OPENAPI_BYTES",
    "PerHostRateLimiter",
    "is_destructive_link",
    "parse_openapi_digest",
    "registrable_domain",
]
