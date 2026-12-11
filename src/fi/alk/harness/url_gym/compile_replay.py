"""Offline replay world compiler for URL-to-Gym ``SiteBlueprint`` artifacts."""

from __future__ import annotations

import codecs
import hashlib
import html
import json
import os
import re
import shutil
import stat
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fi.alk.harness.json_file import write_json_atomic
from fi.alk.harness.releases import (
    REPLAY,
    SITE,
    SITE_MANIFEST,
    ReleaseError,
    _check_replay,
    validate_site_host,
)
from fi.alk.harness.visual_evidence import _strip_url_secrets

from .blueprint import (
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_SCHEMA_VERSION,
    Exchange,
    SiteBlueprint,
)
from .classify import TrackDecision, classify_track
from .determinism import (
    DEFAULT_LOCALE,
    DEFAULT_TIMEZONE,
    validate_determinism_params,
)
from .replay_archive import ArchiveWriter, validate_replay_aliases
from .replay_matcher import ReplayRules, normalize_origin, normalize_path
from .scrub import assert_sealed_artifact_clean

_TAG_NAME_RE = re.compile(r"^<\s*([^\s/>]+)")
_HOISTED_ATTR = "data-alk-s"
_CLOSE_STYLE_RE = re.compile(r"</\s*style", re.IGNORECASE)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_PROP_NAME_RE = re.compile(r"^(?:--[A-Za-z0-9_-]+|[A-Za-z-][A-Za-z0-9-]*)$", re.ASCII)
_CSS_TRAILING_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", re.IGNORECASE)
_CSS_DANGEROUS_VAL_RE = re.compile(
    r"@import\b|expression\s*\(|javascript\s*:|vbscript\s*:|</\s*style|[{}]|/\*|\*/",
    re.IGNORECASE,
)
_CSS_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CSS_ESCAPE_RE = re.compile(r"\\(?:[0-9a-fA-F]{1,6}\s?|.)", re.ASCII)
_HEADER_CHARSET_RE = re.compile(
    r"""charset\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s;,]+))""",
    re.IGNORECASE,
)
_META_CHARSET_RE = re.compile(
    r"""<meta\b[^>]*?\bcharset\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"';/>]+))""",
    re.IGNORECASE,
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_RAW_PASSTHROUGH_TAGS = frozenset({"script", "style", "textarea", "title"})


def _unescape_css_for_check(value: str) -> str:
    """Decode CSS backslash escapes so obfuscated ``@import`` / ``expression(`` cannot slip past."""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)[1:].strip()
        if not token:
            return ""
        if all(ch in "0123456789abcdefABCDEF" for ch in token):
            try:
                cp = int(token, 16)
                if 0 < cp <= 0x10FFFF:
                    return chr(cp)
            except ValueError:
                return ""
            return ""
        return token

    return _CSS_ESCAPE_RE.sub(_replace, value)


def _split_css_declarations(text: str) -> list[str]:
    """Split ``text`` on ``;`` outside quotes and parentheses; drop trailing unbalanced tokens."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    paren_depth = 0
    escaped = False

    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            if paren_depth <= 0:
                # Unbalanced closing parenthesis — discard this declaration.
                return parts
            paren_depth -= 1
            buf.append(ch)
            continue
        if ch == ";" and paren_depth == 0:
            segment = "".join(buf).strip()
            if segment:
                parts.append(segment)
            buf = []
            continue
        buf.append(ch)

    if quote is None and paren_depth == 0 and not escaped:
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
    return parts


def _safe_css_declaration(raw_style: str) -> str:
    """Sanitize inline CSS declarations and append ``!important`` to preserve inline specificity.

    Neutralizes brace breakouts (``{`` / ``}``), comment breakouts (``/*`` / ``*/``),
    ``</style`` breakouts, ``@import``, ``expression(``, and unbalanced quotes/parens.
    """
    if not raw_style:
        return ""
    cleaned = html.unescape(raw_style)
    cleaned = _CSS_CONTROL_RE.sub("", cleaned)

    # Strip closed comments, truncate at any unclosed comment, and strip stray comment closers.
    cleaned = _CSS_COMMENT_RE.sub(" ", cleaned)
    if "/*" in cleaned:
        cleaned = cleaned.split("/*", 1)[0]
    cleaned = cleaned.replace("*/", "")

    # Truncate before any </style breakout attempt.
    close_match = _CLOSE_STYLE_RE.search(cleaned)
    if close_match is not None:
        cleaned = cleaned[: close_match.start()]

    # Truncate before any rule-block brace breakout ({ or }).
    brace_pos = min(
        (idx for idx in (cleaned.find("{"), cleaned.find("}")) if idx != -1),
        default=-1,
    )
    if brace_pos != -1:
        cleaned = cleaned[:brace_pos]

    cleaned = cleaned.strip()
    if not cleaned:
        return ""

    safe_decls: list[str] = []
    for raw_decl in _split_css_declarations(cleaned):
        if ":" not in raw_decl:
            continue
        prop_raw, val_raw = raw_decl.split(":", 1)
        prop = prop_raw.strip()
        val = val_raw.strip()
        if not prop or not val:
            continue
        if _CSS_PROP_NAME_RE.fullmatch(prop) is None:
            continue
        val_check = _unescape_css_for_check(val)
        if _CSS_DANGEROUS_VAL_RE.search(val) or _CSS_DANGEROUS_VAL_RE.search(val_check):
            continue
        val_no_imp = _CSS_TRAILING_IMPORTANT_RE.sub("", val).strip()
        if not val_no_imp:
            continue
        safe_decls.append(f"{prop}: {val_no_imp} !important")

    joined = "; ".join(safe_decls)
    if not joined or _CSS_DANGEROUS_VAL_RE.search(joined):
        return ""
    return joined


class _ExistingHoistedStyleScanner(HTMLParser):
    """Find any pre-existing ``data-alk-s="<N>"`` attributes so generated indices never collide."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.max_index = -1

    def _scan_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name.lower() == _HOISTED_ATTR and value and value.strip().isdigit():
                self.max_index = max(self.max_index, int(value.strip()))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._scan_attrs(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._scan_attrs(attrs)


class _InlineStyleHoister(HTMLParser):
    """Rewrite inline ``style="..."`` attributes into ``data-alk-s="N"`` attribute selectors.

    Generates ``[data-alk-s="N"] { <decls with !important> }`` inside a hashable
    ``<style data-alk-hoisted="1">`` block so hoisted styles preserve inline specificity.
    Preserves ``<script>``, ``<style>``, ``<textarea>``, ``<title>``, HTML comments,
    entities, and non-styled start tags verbatim.
    """

    def __init__(self, *, start_index: int = 0) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._rule_to_id: dict[str, str] = {}
        self._rules: list[tuple[str, str]] = []
        self._next_index = start_index
        self._head_close_idx: int | None = None
        self._body_close_idx: int | None = None
        self._raw_tag_depth: int = 0
        self._raw_tag_name: str | None = None
        self.modified: bool = False

    def _id_for_declaration(self, decl: str) -> str:
        existing = self._rule_to_id.get(decl)
        if existing is not None:
            return existing
        style_id = str(self._next_index)
        self._next_index += 1
        self._rule_to_id[decl] = style_id
        self._rules.append((style_id, decl))
        return style_id

    def _rewrite_tag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> str:
        raw_tag = self.get_starttag_text() or (
            f"<{tag}/>" if self_closing else f"<{tag}>"
        )
        if self._raw_tag_depth > 0 or tag.lower() in _RAW_PASSTHROUGH_TAGS:
            return raw_tag

        style_indices = [
            idx for idx, (name, _val) in enumerate(attrs) if name.lower() == "style"
        ]
        if not style_indices:
            return raw_tag

        self.modified = True
        style_parts: list[str] = []
        for idx in style_indices:
            raw_val = attrs[idx][1]
            if raw_val:
                stripped = raw_val.strip()
                if stripped:
                    style_parts.append(stripped.rstrip(";"))

        hoisted_id: str | None = None
        if style_parts:
            combined = _safe_css_declaration("; ".join(style_parts))
            if combined:
                hoisted_id = self._id_for_declaration(combined)

        name_match = _TAG_NAME_RE.match(raw_tag)
        tag_name = name_match.group(1) if name_match else tag

        rebuilt_attrs: list[tuple[str, str | None]] = []
        attr_replaced = False
        for idx, (attr_name, attr_val) in enumerate(attrs):
            if idx in style_indices:
                continue
            if attr_name.lower() == _HOISTED_ATTR and hoisted_id is not None:
                if not attr_replaced:
                    rebuilt_attrs.append((_HOISTED_ATTR, hoisted_id))
                    attr_replaced = True
                continue
            rebuilt_attrs.append((attr_name, attr_val))

        if hoisted_id is not None and not attr_replaced:
            rebuilt_attrs.append((_HOISTED_ATTR, hoisted_id))

        parts = [tag_name]
        for attr_name, attr_val in rebuilt_attrs:
            if attr_val is None:
                parts.append(attr_name)
            else:
                parts.append(f'{attr_name}="{html.escape(attr_val, quote=True)}"')

        suffix = " />" if self_closing else ">"
        return "<" + " ".join(parts) + suffix

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        self._chunks.append(self._rewrite_tag(tag, attrs, self_closing=False))
        if self._raw_tag_depth == 0 and lower in _RAW_PASSTHROUGH_TAGS:
            self._raw_tag_depth = 1
            self._raw_tag_name = lower
        elif self._raw_tag_depth > 0 and lower == self._raw_tag_name:
            self._raw_tag_depth += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._chunks.append(self._rewrite_tag(tag, attrs, self_closing=True))

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._raw_tag_depth > 0 and lower == self._raw_tag_name:
            self._raw_tag_depth -= 1
            if self._raw_tag_depth == 0:
                self._raw_tag_name = None
        if self._raw_tag_depth == 0:
            if lower == "head" and self._head_close_idx is None:
                self._head_close_idx = len(self._chunks)
            elif lower == "body" and self._body_close_idx is None:
                self._body_close_idx = len(self._chunks)
        self._chunks.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._chunks.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self._chunks.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        self._chunks.append(f"<!{decl}>")

    def handle_pi(self, data: str) -> None:
        self._chunks.append(f"<?{data}>")

    def unknown_decl(self, data: str) -> None:
        self._chunks.append(f"<![{data}]>")

    def render(self) -> str:
        if not self._rules:
            return "".join(self._chunks)
        css_lines = "\n".join(
            f'[{_HOISTED_ATTR}="{style_id}"] {{ {decl} }}'
            for style_id, decl in self._rules
        )
        style_block = f'<style data-alk-hoisted="1">\n{css_lines}\n</style>'
        chunks = list(self._chunks)
        if self._head_close_idx is not None:
            chunks.insert(self._head_close_idx, style_block)
        elif self._body_close_idx is not None:
            chunks.insert(self._body_close_idx, style_block)
        else:
            chunks.insert(0, style_block)
        return "".join(chunks)


def _lookup_valid_charset(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip().strip("\"'").lower()
    if not candidate:
        return None
    try:
        codecs.lookup(candidate)
    except LookupError:
        return None
    return candidate


def _extract_header_charset(content_type: str | None) -> str | None:
    if not content_type:
        return None
    match = _HEADER_CHARSET_RE.search(content_type)
    if match is None:
        return None
    raw = match.group(1) or match.group(2) or match.group(3)
    return _lookup_valid_charset(raw)


def _extract_meta_charset(html_body: bytes) -> str | None:
    head_sample = html_body[:4096].decode("latin-1")
    match = _META_CHARSET_RE.search(head_sample)
    if match is None:
        return None
    raw = match.group(1) or match.group(2) or match.group(3)
    return _lookup_valid_charset(raw)


def _detect_html_charset(
    html_body: bytes,
    content_type: str | None = None,
) -> str:
    header_cs = _extract_header_charset(content_type)
    if header_cs:
        return header_cs
    if html_body.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if html_body.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if html_body.startswith(b"\xfe\xff"):
        return "utf-16-be"
    meta_cs = _extract_meta_charset(html_body)
    if meta_cs:
        return meta_cs
    return "utf-8"


def _decode_html_bytes(
    html_body: bytes,
    content_type: str | None = None,
) -> tuple[str, str]:
    """Decode HTML bytes without corrupting non-UTF-8 characters to ``U+FFFD``."""
    preferred = _detect_html_charset(html_body, content_type)
    for charset in (preferred, "cp1252", "latin-1"):
        try:
            return html_body.decode(charset, errors="strict"), charset
        except UnicodeDecodeError:
            continue
    return html_body.decode("latin-1"), "latin-1"


def _hoist_inline_styles_with_encoding(
    html_body: bytes,
    *,
    content_type: str | None = None,
) -> tuple[bytes, bool]:
    """Hoist inline styles while preserving non-UTF-8 encodings; returns ``(bytes, forced_utf8)``."""
    if not html_body or b"style" not in html_body.lower():
        return html_body, False
    text, effective_charset = _decode_html_bytes(html_body, content_type)

    scanner = _ExistingHoistedStyleScanner()
    scanner.feed(text)
    scanner.close()

    hoister = _InlineStyleHoister(start_index=scanner.max_index + 1)
    hoister.feed(text)
    hoister.close()

    if not hoister.modified:
        return html_body, False

    rendered = hoister.render()
    try:
        return rendered.encode(effective_charset, errors="strict"), False
    except UnicodeEncodeError:
        return rendered.encode("utf-8"), True


def hoist_inline_styles(
    html_body: bytes,
    *,
    content_type: str | None = None,
) -> bytes:
    """Hoist inline ``style="..."`` attributes in HTML into a hashable ``<style>`` block.

    Preserves non-UTF-8 character encodings declared via ``content_type`` or ``<meta charset>``.
    Idempotent: running twice on the same document yields identical bytes.
    Returns ``html_body`` untouched when no inline ``style`` attributes exist.
    """
    hoisted, _forced_utf8 = _hoist_inline_styles_with_encoding(
        html_body, content_type=content_type
    )
    return hoisted


def _resolve_body_ref(blueprint_root: Path, ref: str | None) -> bytes:
    """Resolve a content-addressed or relative body reference inside ``blueprint_root``."""
    if not ref:
        return b""
    root_resolved = blueprint_root.resolve()
    raw = ref.strip()
    if not raw:
        return b""

    if raw.startswith("sha256:"):
        digest = raw.removeprefix("sha256:").strip().lower()
    else:
        digest = raw.lower()

    candidates: list[Path] = []
    if _SHA256_HEX_RE.fullmatch(digest):
        candidates.extend(
            [
                blueprint_root / "bodies" / digest[:2] / digest,
                blueprint_root / "bodies" / digest,
                blueprint_root / "blobs" / digest[:2] / digest,
                blueprint_root / "blobs" / digest,
                blueprint_root / digest,
            ]
        )
    else:
        rel_path = Path(raw)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ReleaseError(
                "blueprint_body_invalid",
                f"body reference escapes blueprint_root: {ref!r}",
            )
        candidates.append(blueprint_root / rel_path)

    for candidate in candidates:
        if candidate.is_symlink():
            raise ReleaseError(
                "blueprint_body_invalid",
                f"body reference must not be a symlink: {ref!r}",
            )
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ReleaseError(
                "blueprint_body_invalid",
                f"body reference escapes blueprint_root: {ref!r}",
            ) from exc
        if resolved.is_file():
            return resolved.read_bytes()

    raise ReleaseError(
        "blueprint_body_missing",
        f"referenced body file not found under {blueprint_root}: {ref!r}",
    )


def _effective_content_type(exchange: Exchange) -> str:
    for key, val in exchange.resp_headers.items():
        if key.lower() == "content-type" and val:
            return str(val)
    return exchange.mime or ""


def _effective_mime(exchange: Exchange) -> str:
    if exchange.mime.strip():
        return exchange.mime.split(";", 1)[0].strip().lower()
    for key, val in exchange.resp_headers.items():
        if key.lower() == "content-type":
            return val.split(";", 1)[0].strip().lower()
    return ""


def _update_content_type_charset_utf8(headers: Mapping[str, str]) -> dict[str, str]:
    updated = dict(headers)
    found = False
    for key, val in list(updated.items()):
        if key.lower() == "content-type":
            found = True
            if _HEADER_CHARSET_RE.search(val):
                updated[key] = _HEADER_CHARSET_RE.sub("charset=utf-8", val, count=1)
            else:
                updated[key] = f"{val.rstrip('; ')}; charset=utf-8" if val else "text/html; charset=utf-8"
    if not found:
        updated["content-type"] = "text/html; charset=utf-8"
    return updated


def _is_html_mime(mime: str) -> bool:
    return mime.startswith("text/html") or mime.startswith("application/xhtml")


def _origin_host(origin: str) -> str:
    text = origin.strip().lower()
    if "://" in text:
        return (urlsplit(text).hostname or "").strip().lower().rstrip(".")
    if ":" in text and not text.endswith("]"):
        text = text.rsplit(":", 1)[0]
    return text.strip("[]").rstrip(".")


def _assert_no_symlinks(root: Path) -> None:
    """Reject any symlink anywhere under ``root`` before sealing or writing provenance."""
    root_path = Path(root)
    if root_path.is_symlink():
        raise ReleaseError(
            "url_gym_bundle_symlink",
            f"compiled world root must not be a symlink: {root_path}",
        )
    if not root_path.exists():
        raise ReleaseError(
            "url_gym_bundle_missing",
            f"compiled world root does not exist: {root_path}",
        )
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        base = Path(dirpath)
        for name in sorted(dirnames) + sorted(filenames):
            item = base / name
            if item.is_symlink():
                rel = item.relative_to(root_path).as_posix()
                raise ReleaseError(
                    "url_gym_bundle_symlink",
                    f"symlink forbidden in compiled world: {rel}",
                )


def build_url_gym_provenance(
    bp: SiteBlueprint,
    decision: TrackDecision,
    *,
    canonical_host: str,
    origins: Sequence[str] | None = None,
    exchanges: int | None = None,
    archive_digest: str | None = None,
    requested_mode: str | None = None,
    structural_score: float | None = None,
    structural_scores: Mapping[str, float] | None = None,
    critic_iterations: int = 0,
) -> dict[str, Any]:
    """Build the single canonical ``url-gym-provenance.json`` payload shared by compiler & pipeline."""
    if origins is None:
        origin_list = [
            _origin_host(origin.host)
            for origin in bp.origins
            if _origin_host(origin.host)
        ]
    else:
        origin_list = [str(item) for item in origins if str(item)]

    eff_structural_score = structural_score
    if eff_structural_score is None and bp.self_check is not None and bp.self_check.states_checked > 0:
        eff_structural_score = round(
            max(0.0, 1.0 - min(64, int(bp.self_check.max_dhash_delta)) / 64.0),
            4,
        )

    eff_scores: dict[str, float] = (
        {str(k): float(v) for k, v in structural_scores.items()}
        if isinstance(structural_scores, Mapping)
        else {}
    )
    exchanges_count = int(exchanges) if exchanges is not None else len(bp.exchanges)
    safe_target_url = _strip_url_secrets(bp.target_url)

    payload: dict[str, Any] = {
        "schema_version": URL_GYM_PROVENANCE_SCHEMA_VERSION,
        "track": decision.track.value,
        "reasons": list(decision.reasons),
        "target_url": safe_target_url,
        "canonical_slug": bp.canonical_slug,
        "canonical_host": canonical_host,
        "capture_epoch_ms": int(bp.capture_epoch_ms),
        "origins": origin_list,
        "origins_count": len(origin_list),
        "states": len(bp.states),
        "exchanges": exchanges_count,
        "miss_rate": float(decision.api_miss_rate),
        "csp_violations": int(decision.csp_violations),
        "mutation_endpoints": list(decision.mutation_endpoints),
        "overlay_reads": list(decision.overlay_reads),
        "critic_iterations": int(critic_iterations),
        "structural_score": eff_structural_score,
        "structural_scores": eff_scores,
        "archive_digest": archive_digest,
    }
    if requested_mode is not None:
        payload["requested_mode"] = str(requested_mode)
    return payload


def _synthesize_cookies_seed(exchanges: Sequence[Exchange]) -> list[dict[str, Any]]:
    """Synthesize deterministic ``cookies_seed`` entries from recorded ``Set-Cookie`` headers."""
    cookies_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for exchange in exchanges:
        domain = _origin_host(exchange.origin)
        if not domain:
            continue
        for header_name, header_val in exchange.resp_headers.items():
            if header_name.lower() != "set-cookie":
                continue
            for line in str(header_val).splitlines():
                parts = [part.strip() for part in line.split(";") if part.strip()]
                if not parts or "=" not in parts[0]:
                    continue
                cookie_name, cookie_value = parts[0].split("=", 1)
                cookie_name = cookie_name.strip()
                cookie_value = cookie_value.strip()
                if not cookie_name:
                    continue
                cookie_path = "/"
                http_only = False
                secure = False
                same_site = ""
                for attr in parts[1:]:
                    lower_attr = attr.lower()
                    if lower_attr == "httponly":
                        http_only = True
                    elif lower_attr == "secure":
                        secure = True
                    elif "=" in attr:
                        ak, av = attr.split("=", 1)
                        ak_lower = ak.strip().lower()
                        av_clean = av.strip()
                        if ak_lower == "path" and av_clean:
                            cookie_path = av_clean
                        elif ak_lower == "samesite" and av_clean:
                            same_site = av_clean
                entry: dict[str, Any] = {
                    "name": cookie_name,
                    "value": cookie_value,
                    "domain": domain,
                    "path": cookie_path,
                    "httpOnly": http_only,
                    "secure": secure,
                }
                if same_site:
                    entry["sameSite"] = same_site
                cookies_by_key[(domain, cookie_path, cookie_name)] = entry

    return [cookies_by_key[key] for key in sorted(cookies_by_key)]


def _build_replay_rules(bp: SiteBlueprint) -> ReplayRules:
    vol = bp.volatile_params
    return ReplayRules(
        volatile_params=frozenset(vol.volatile_params),
        volatile_json_paths=tuple(vol.volatile_json_paths),
        token_sort_params=frozenset(vol.token_sort_params),
    )


def _site_display_name(bp: SiteBlueprint) -> str:
    slug_title = " ".join(
        part.capitalize() for part in re.split(r"[-_]+", bp.canonical_slug) if part
    )
    return f"{slug_title or bp.canonical_slug} (replay)"


def _site_pages(bp: SiteBlueprint) -> list[str]:
    pages: set[str] = {"/"}
    for state in bp.states:
        route = state.path_template.strip()
        if route.startswith("/"):
            pages.add(route)
    return sorted(pages)


def _copy_safe_tree(src_dir: Path, dst_dir: Path) -> int:
    """Copy regular files from ``src_dir`` into ``dst_dir`` without following symlinks."""
    if not src_dir.exists() or src_dir.is_symlink() or not src_dir.is_dir():
        return 0
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        base = Path(dirpath)
        rel_dir = base.relative_to(src_dir)
        # Skip symlinked directories cleanly.
        dirnames[:] = [d for d in sorted(dirnames) if not (base / d).is_symlink()]
        for filename in sorted(filenames):
            src_file = base / filename
            if src_file.is_symlink():
                continue
            st = src_file.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            target_dir = dst_dir / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, target_dir / filename)
            copied += 1
    return copied


def _copy_reference_screenshots(blueprint_root: Path, output_world_root: Path) -> int:
    """Copy ``blueprint_root/reference`` into ``output_world_root/blueprint/reference``."""
    return _copy_safe_tree(
        blueprint_root / "reference",
        output_world_root / "blueprint" / "reference",
    )


def _copy_blueprint_artifacts(
    bp: SiteBlueprint,
    blueprint_root: Path,
    output_world_root: Path,
) -> int:
    """Copy ``blueprint.json``, ``reference/``, ``ax/``, ``ax_trees/``, and state refs safely."""
    dst_bp = output_world_root / "blueprint"
    dst_bp.mkdir(parents=True, exist_ok=True)
    copied = 0

    copied += _copy_reference_screenshots(blueprint_root, output_world_root)
    copied += _copy_safe_tree(blueprint_root / "ax", dst_bp / "ax")
    copied += _copy_safe_tree(blueprint_root / "ax_trees", dst_bp / "ax_trees")

    # Copy any state-referenced screenshot/AX files stored at relative paths inside blueprint_root.
    if blueprint_root.is_dir() and not blueprint_root.is_symlink():
        bp_root_resolved = blueprint_root.resolve()
        for state in bp.states:
            for rel_raw in (state.screenshot_ref, state.ax_tree_ref):
                rel_str = str(rel_raw or "").strip()
                if not rel_str:
                    continue
                rel_path = Path(rel_str)
                if rel_path.is_absolute() or ".." in rel_path.parts:
                    continue
                src_file = blueprint_root / rel_path
                dst_file = dst_bp / rel_path
                if dst_file.exists():
                    continue
                if src_file.is_symlink() or not src_file.exists():
                    continue
                try:
                    resolved = src_file.resolve()
                    resolved.relative_to(bp_root_resolved)
                    st = src_file.lstat()
                except (OSError, ValueError):
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                copied += 1

    # Always materialize blueprint.json alongside reference screenshots & AX trees.
    src_bp_json = blueprint_root / "blueprint.json"
    dst_bp_json = dst_bp / "blueprint.json"
    copied_bp_json = False
    if src_bp_json.exists() and not src_bp_json.is_symlink():
        try:
            st = src_bp_json.lstat()
        except OSError:
            st = None
        if st is not None and stat.S_ISREG(st.st_mode):
            shutil.copy2(src_bp_json, dst_bp_json)
            copied_bp_json = True
            copied += 1
    if not copied_bp_json:
        write_json_atomic(dst_bp_json, bp.model_dump(mode="json"))
        copied += 1

    return copied


def compile_replay_world(
    bp: SiteBlueprint,
    blueprint_root: Path,
    output_world_root: Path,
    *,
    decision: TrackDecision | None = None,
    secret_values: tuple[str, ...] | Sequence[str] = (),
    requested_mode: str | None = None,
    write_overlay: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile a scrubbed ``SiteBlueprint`` into a sealed-ready offline replay world.

    Writes:
    - ``replay/{manifest.json,index.sqlite,blobs.pack}`` (with inline ``style="..."``
      attributes hoisted into ``data-alk-s="N"`` + CSP-hashed ``<style>`` blocks)
    - ``site.json`` (``kind == "Replay"``) and minimal ``site/index.html`` placeholder
    - ``blueprint/reference/*`` (if present under ``blueprint_root/reference``)
    - ``url-gym-provenance.json`` (``alk.url-gym-provenance.v1``), written ONLY AFTER
      ``releases._check_replay``, symlink hygiene, and ``scrub.assert_sealed_artifact_clean``
      all succeed.
    """
    bp_root = Path(blueprint_root)
    out_root = Path(output_world_root)
    out_root.mkdir(parents=True, exist_ok=True)

    # Remove any pre-existing provenance file so a validation or scrub failure never leaves
    # a stale provenance document behind.
    provenance_path = out_root / URL_GYM_PROVENANCE_FILENAME
    provenance_path.unlink(missing_ok=True)

    canonical_host = validate_site_host(f"{bp.canonical_slug}.test")
    eff_decision = (
        decision
        if decision is not None
        else classify_track(bp, blueprint_root=bp_root)
    )

    # Validate determinism parameters early so malformed epoch/seed fail loud.
    validate_determinism_params(
        capture_epoch_ms=int(bp.capture_epoch_ms),
        seed=int(bp.prng_seed),
        timezone=DEFAULT_TIMEZONE,
        locale=DEFAULT_LOCALE,
    )
    browser_determinism: dict[str, Any] = {
        "capture_epoch_ms": int(bp.capture_epoch_ms),
        "seed": int(bp.prng_seed),
        "timezone": DEFAULT_TIMEZONE,
        "locale": DEFAULT_LOCALE,
    }

    rules = _build_replay_rules(bp)
    cookies_seed = _synthesize_cookies_seed(bp.exchanges)

    origin_scheme_port: dict[str, tuple[str, int]] = {}
    observed_hosts: set[str] = set()
    for origin in bp.origins:
        host = _origin_host(origin.host)
        if host:
            observed_hosts.add(host)
            origin_scheme_port[host] = (origin.scheme, origin.port)

    for exchange in bp.exchanges:
        host = _origin_host(exchange.origin)
        if host:
            observed_hosts.add(host)

    raw_aliases: dict[str, str] = {
        host: canonical_host for host in sorted(observed_hosts) if host != canonical_host
    }
    aliases = validate_replay_aliases(
        raw_aliases,
        canonical_host,
        manifest_origins=observed_hosts,
    )

    replay_dir = out_root / REPLAY
    html_tokens: dict[tuple[str, str], int] = {}
    not_found_origins: set[str] = set()

    with ArchiveWriter(replay_dir, rules=rules) as writer:
        for origin in bp.origins:
            writer.add_origin(origin.host, scheme=origin.scheme, port=origin.port)

        for exchange in bp.exchanges:
            req_body = _resolve_body_ref(bp_root, exchange.req_body_ref)
            resp_body = _resolve_body_ref(bp_root, exchange.resp_body_ref)
            eff_mime = _effective_mime(exchange)
            resp_headers: Mapping[str, str] = exchange.resp_headers
            if resp_body and _is_html_mime(eff_mime):
                raw_ct = _effective_content_type(exchange)
                resp_body, forced_utf8 = _hoist_inline_styles_with_encoding(
                    resp_body, content_type=raw_ct
                )
                if forced_utf8:
                    resp_headers = _update_content_type_charset_utf8(exchange.resp_headers)

            ex_host = _origin_host(exchange.origin)
            scheme_port = origin_scheme_port.get(ex_host)
            token = writer.add_exchange(
                method=exchange.method,
                origin=exchange.origin,
                path=exchange.path,
                query=exchange.query,
                req_body=req_body,
                req_headers=exchange.req_headers,
                status=exchange.status,
                resp_headers=resp_headers,
                resp_body=resp_body,
                mime=eff_mime,
                seq=exchange.seq,
                scheme=scheme_port[0] if scheme_port else None,
                port=scheme_port[1] if scheme_port else None,
            )

            norm_org = normalize_origin(exchange.origin)
            norm_p = normalize_path(exchange.path)
            if (
                exchange.method.strip().upper() == "GET"
                and exchange.status == 200
                and _is_html_mime(eff_mime)
                and (norm_org, norm_p) not in html_tokens
            ):
                html_tokens[(norm_org, norm_p)] = token
            elif (
                exchange.status == 404
                and _is_html_mime(eff_mime)
                and resp_body
                and norm_org not in not_found_origins
            ):
                writer.add_not_found_page(exchange.origin, resp_body)
                not_found_origins.add(norm_org)

        # Register SPA shell fallback rows for every configured prefix.
        if bp.spa_fallback_prefixes:
            html_origins = sorted({org for org, _path in html_tokens})
            for raw_prefix in bp.spa_fallback_prefixes:
                prefix = normalize_path(raw_prefix)
                for org in html_origins:
                    shell_token = html_tokens.get((org, prefix))
                    if shell_token is None:
                        shell_token = html_tokens.get((org, "/"))
                    if shell_token is not None:
                        writer.add_spa_shell(org, prefix, shell_token)

        manifest = writer.finalize(
            capture_epoch_ms=int(bp.capture_epoch_ms),
            prng_seed=int(bp.prng_seed),
            start_url=bp.target_url,
            canonical_host=canonical_host,
            site_host_aliases=aliases,
            spa_fallback_prefixes=bp.spa_fallback_prefixes,
            cookies_seed=cookies_seed,
            write_overlay=write_overlay,
            rules=rules,
        )

    site_name = _site_display_name(bp)
    site_manifest_payload = {
        "host": canonical_host,
        "name": site_name,
        "kind": "Replay",
        "version": "1.0",
        "pages": _site_pages(bp),
        "seed_label": "replay",
        "reset_method": "template_db",
    }
    (out_root / SITE_MANIFEST).write_text(
        json.dumps(site_manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    site_dir = out_root / SITE
    site_dir.mkdir(parents=True, exist_ok=True)
    placeholder_html = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        f"<head><meta charset=\"utf-8\"><title>{html.escape(site_name)}</title></head>\n"
        "<body><p>Offline replay shell.</p></body>\n"
        "</html>\n"
    )
    (site_dir / "index.html").write_text(placeholder_html, encoding="utf-8")

    _copy_blueprint_artifacts(bp, bp_root, out_root)

    # Validate the compiled replay world and scan for symlinks + secret leaks BEFORE writing
    # provenance so a check or scrub failure never leaves a stale provenance file behind.
    _check_replay(out_root)
    _assert_no_symlinks(out_root)
    secret_tuple = tuple(str(s) for s in secret_values if s)
    assert_sealed_artifact_clean(out_root, secret_tuple)

    manifest_digest = (
        "sha256:"
        + hashlib.sha256((replay_dir / "manifest.json").read_bytes()).hexdigest()
    )
    manifest_origins = [
        str(item["host"])
        for item in manifest.get("origins", ())
        if isinstance(item, Mapping) and item.get("host")
    ]
    provenance = build_url_gym_provenance(
        bp,
        eff_decision,
        canonical_host=canonical_host,
        origins=manifest_origins,
        exchanges=int(manifest.get("stats", {}).get("exchanges", 0)),
        archive_digest=manifest_digest,
        requested_mode=requested_mode,
    )
    write_json_atomic(provenance_path, provenance)
    if secret_tuple:
        try:
            assert_sealed_artifact_clean(provenance_path, secret_tuple)
        except Exception:
            provenance_path.unlink(missing_ok=True)
            raise

    return {
        "manifest": manifest,
        "canonical_host": canonical_host,
        "site_host_aliases": aliases,
        "browser_determinism": browser_determinism,
        "simulated_sites": [
            {
                "host": canonical_host,
                "name": site_name,
                "capability": "site",
            }
        ],
        "url_gym": provenance,
    }


__all__ = [
    "build_url_gym_provenance",
    "compile_replay_world",
    "hoist_inline_styles",
]
