"""Offline replay world compiler for URL-to-Gym ``SiteBlueprint`` artifacts."""

from __future__ import annotations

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

from fi.alk.harness.releases import (
    REPLAY,
    SITE,
    SITE_MANIFEST,
    ReleaseError,
    _check_replay,
    validate_site_host,
)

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

_TAG_NAME_RE = re.compile(r"^<\s*([^\s/>]+)")
_HOISTED_CLASS_RE = re.compile(r"^alk-s(\d+)$")
_CLOSE_STYLE_RE = re.compile(r"</\s*style", re.IGNORECASE)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_RAW_PASSTHROUGH_TAGS = frozenset({"script", "style", "textarea", "title"})


def _safe_css_declaration(raw_style: str) -> str:
    """Normalize an inline CSS declaration and neutralize any ``</style`` sequence."""
    cleaned = raw_style.strip()
    if not cleaned:
        return ""
    # Prevent breaking out of the hoisted <style> element.
    return _CLOSE_STYLE_RE.sub(lambda m: "<\\2f " + m.group(0)[2:].lstrip(), cleaned)


class _ExistingHoistedClassScanner(HTMLParser):
    """Find any pre-existing ``alk-s<N>`` classes so generated class names never collide."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.max_index = -1

    def _scan_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name.lower() == "class" and value:
                for token in value.split():
                    match = _HOISTED_CLASS_RE.fullmatch(token)
                    if match:
                        self.max_index = max(self.max_index, int(match.group(1)))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._scan_attrs(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._scan_attrs(attrs)


class _InlineStyleHoister(HTMLParser):
    """Rewrite inline ``style="..."`` attributes into generated ``alk-sN`` CSS classes.

    Preserves ``<script>``, ``<style>``, ``<textarea>``, ``<title>``, HTML comments,
    entities, and non-styled start tags verbatim.
    """

    def __init__(self, *, start_index: int = 0) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._rule_to_class: dict[str, str] = {}
        self._rules: list[tuple[str, str]] = []
        self._next_index = start_index
        self._head_close_idx: int | None = None
        self._body_close_idx: int | None = None
        self._raw_tag_depth: int = 0
        self._raw_tag_name: str | None = None
        self.modified: bool = False

    def _class_for_declaration(self, decl: str) -> str:
        existing = self._rule_to_class.get(decl)
        if existing is not None:
            return existing
        cls_name = f"alk-s{self._next_index}"
        self._next_index += 1
        self._rule_to_class[decl] = cls_name
        self._rules.append((cls_name, decl))
        return cls_name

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

        hoisted_class: str | None = None
        if style_parts:
            combined = _safe_css_declaration("; ".join(style_parts))
            if combined:
                hoisted_class = self._class_for_declaration(combined)

        name_match = _TAG_NAME_RE.match(raw_tag)
        tag_name = name_match.group(1) if name_match else tag

        rebuilt_attrs: list[tuple[str, str | None]] = []
        class_merged = False
        for idx, (attr_name, attr_val) in enumerate(attrs):
            if idx in style_indices:
                continue
            if attr_name.lower() == "class" and hoisted_class is not None:
                tokens = (attr_val or "").split()
                if hoisted_class not in tokens:
                    tokens.append(hoisted_class)
                rebuilt_attrs.append((attr_name, " ".join(tokens)))
                class_merged = True
            else:
                rebuilt_attrs.append((attr_name, attr_val))

        if hoisted_class is not None and not class_merged:
            rebuilt_attrs.append(("class", hoisted_class))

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
        css_lines = "\n".join(f".{cls}{{{decl}}}" for cls, decl in self._rules)
        style_block = f'<style data-alk-hoisted="1">\n{css_lines}\n</style>'
        chunks = list(self._chunks)
        if self._head_close_idx is not None:
            chunks.insert(self._head_close_idx, style_block)
        elif self._body_close_idx is not None:
            chunks.insert(self._body_close_idx, style_block)
        else:
            chunks.insert(0, style_block)
        return "".join(chunks)


def hoist_inline_styles(html_body: bytes) -> bytes:
    """Hoist inline ``style="..."`` attributes in HTML into a hashable ``<style>`` block.

    Idempotent: running twice on the same document yields identical bytes.
    Returns ``html_body`` untouched when no inline ``style`` attributes exist.
    """
    if not html_body or b"style" not in html_body.lower():
        return html_body
    text = html_body.decode("utf-8", errors="replace")

    scanner = _ExistingHoistedClassScanner()
    scanner.feed(text)
    scanner.close()

    hoister = _InlineStyleHoister(start_index=scanner.max_index + 1)
    hoister.feed(text)
    hoister.close()

    if not hoister.modified:
        return html_body
    return hoister.render().encode("utf-8")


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


def _effective_mime(exchange: Exchange) -> str:
    if exchange.mime.strip():
        return exchange.mime.split(";", 1)[0].strip().lower()
    for key, val in exchange.resp_headers.items():
        if key.lower() == "content-type":
            return val.split(";", 1)[0].strip().lower()
    return ""


def _is_html_mime(mime: str) -> bool:
    return mime.startswith("text/html") or mime.startswith("application/xhtml")


def _origin_host(origin: str) -> str:
    text = origin.strip().lower()
    if "://" in text:
        return (urlsplit(text).hostname or "").strip().lower().rstrip(".")
    if ":" in text and not text.endswith("]"):
        text = text.rsplit(":", 1)[0]
    return text.strip("[]").rstrip(".")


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


def _copy_reference_screenshots(blueprint_root: Path, output_world_root: Path) -> int:
    """Copy ``blueprint_root/reference`` into ``output_world_root/blueprint/reference``."""
    src_ref = blueprint_root / "reference"
    if not src_ref.exists() or src_ref.is_symlink() or not src_ref.is_dir():
        return 0
    dst_ref = output_world_root / "blueprint" / "reference"
    if dst_ref.exists():
        shutil.rmtree(dst_ref)
    dst_ref.mkdir(parents=True, exist_ok=True)
    copied = 0
    for dirpath, dirnames, filenames in os.walk(src_ref, followlinks=False):
        base = Path(dirpath)
        rel_dir = base.relative_to(src_ref)
        # Skip symlinked directories cleanly.
        dirnames[:] = [d for d in sorted(dirnames) if not (base / d).is_symlink()]
        for filename in sorted(filenames):
            src_file = base / filename
            if src_file.is_symlink():
                continue
            st = src_file.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            target_dir = dst_ref / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, target_dir / filename)
            copied += 1
    return copied


def compile_replay_world(
    bp: SiteBlueprint,
    blueprint_root: Path,
    output_world_root: Path,
    *,
    decision: TrackDecision | None = None,
    secret_values: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Compile a scrubbed ``SiteBlueprint`` into a sealed-ready offline replay world.

    Writes:
    - ``replay/{manifest.json,index.sqlite,blobs.pack}`` (with inline ``style="..."``
      attributes hoisted into CSP-hashed ``<style>`` blocks)
    - ``site.json`` (``kind == "Replay"``) and minimal ``site/index.html`` placeholder
    - ``blueprint/reference/*`` (if present under ``blueprint_root/reference``)
    - ``url-gym-provenance.json`` (``alk.url-gym-provenance.v1``)

    Validates via ``releases._check_replay`` (and ``scrub.assert_sealed_artifact_clean``
    when ``secret_values`` is non-empty) before returning.
    """
    bp_root = Path(blueprint_root)
    out_root = Path(output_world_root)
    out_root.mkdir(parents=True, exist_ok=True)

    canonical_host = validate_site_host(f"{bp.canonical_slug}.test")
    eff_decision = decision if decision is not None else classify_track(bp)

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
            if resp_body and _is_html_mime(eff_mime):
                resp_body = hoist_inline_styles(resp_body)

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
                resp_headers=exchange.resp_headers,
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

    _copy_reference_screenshots(bp_root, out_root)

    manifest_digest = (
        "sha256:"
        + hashlib.sha256((replay_dir / "manifest.json").read_bytes()).hexdigest()
    )
    provenance: dict[str, Any] = {
        "schema_version": URL_GYM_PROVENANCE_SCHEMA_VERSION,
        "track": eff_decision.track.value,
        "reasons": list(eff_decision.reasons),
        "target_url": bp.target_url,
        "canonical_slug": bp.canonical_slug,
        "canonical_host": canonical_host,
        "capture_epoch_ms": int(bp.capture_epoch_ms),
        "origins": [
            str(item["host"])
            for item in manifest.get("origins", ())
            if isinstance(item, Mapping) and item.get("host")
        ],
        "states": len(bp.states),
        "exchanges": int(manifest.get("stats", {}).get("exchanges", 0)),
        "miss_rate": eff_decision.api_miss_rate,
        "csp_violations": eff_decision.csp_violations,
        "mutation_endpoints": list(eff_decision.mutation_endpoints),
        "overlay_reads": list(eff_decision.overlay_reads),
        "critic_iterations": 0,
        "structural_scores": [],
        "archive_digest": manifest_digest,
    }
    (out_root / URL_GYM_PROVENANCE_FILENAME).write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    # Validate the compiled replay world before returning.
    _check_replay(out_root)
    if secret_values:
        from fi.alk.harness.url_gym.scrub import assert_sealed_artifact_clean

        assert_sealed_artifact_clean(out_root, secret_values)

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


__all__ = ["compile_replay_world", "hoist_inline_styles"]
