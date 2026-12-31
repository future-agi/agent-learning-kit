"""URL-to-Gym ``clone_integrity`` pre-check for ``cua_certification.certify_surface``.

Verifies sealed offline bundle integrity across ``replay``, ``hybrid``, and
``clone`` tracks before the 4 standard CUA certification checks execute:

1. Zero console errors, page errors, and CSP violations on reference routes.
2. ``zero_egress``: zero ``egress_blocked`` rows across renders and rollouts.
3. API miss rate ``< 2%`` (``replay`` and ``hybrid`` tracks only), excluding
   static assets and telemetry/beacon stubs.
4. Route aliases / write overlay validation against ``tools.json`` (``hybrid``
   and ``clone`` tracks only), optional response-shape conformance, and on
   ``hybrid`` a write route when capture saw write endpoints and
   browser-action-only solutions.
5. Structural fidelity: AX-landmark recall ``>= 0.7`` and dHash Hamming
   distance ``<= 18`` on ``>= 80%`` of reference routes (when reference data
   is present).
6. Secret leak scan via ``scrub.assert_sealed_artifact_clean``: any
   ``ReleaseError("url_gym_secret_leak", ...)`` fails immediately.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..certification import CheckStatus
from ..cua_certification import CertificationCheckResult, URL_GYM_PRE_CHECK_NAMES
from ..releases import ReleaseError
from ..visual_evidence import compute_dhash, hamming_distance
from . import scrub
from .blueprint import SiteBlueprint, UrlGymTrack
from .classify import _collect_mutation_endpoints
from .replay_matcher import STATIC_ASSET_EXTENSIONS
from .route_aliases import (
    RouteAlias,
    RouteAliasError,
    missing_write_route_error,
    parse_route_aliases,
)

MAX_API_MISS_RATE = 0.02
MIN_AX_LANDMARK_RECALL = 0.7
MAX_DHASH_HAMMING_DISTANCE = 18
MIN_STRUCTURAL_PASS_RATIO = 0.8

_VALID_TRACKS = frozenset(t.value for t in UrlGymTrack)
_EXCLUDED_MISS_KINDS = frozenset({"telemetry", "beacon", "static", "static_miss"})
_CSP_VIOLATION_MARKERS = (
    "content security policy",
    "content-security-policy",
    "refused to load",
    "refused to execute",
    "refused to apply inline style",
    "refused to connect",
    "refused to frame",
    "refused to evaluate a string as javascript",
    "violates the following content security policy",
)
_IGNORED_AX_ROLES = frozenset(
    {
        "",
        "none",
        "generic",
        "ignored",
        "inlinestyletextbox",
        "statictext",
        "linebreak",
        "rootwebarea",
        "webarea",
    }
)


@dataclass(frozen=True)
class CloneIntegrityContext:
    """Inputs supplied to ``check_clone_integrity``."""

    bundle_root: Path
    track: str
    world: Any = None
    executor: Any = None
    scenarios: Sequence[Any] = ()
    blueprint_root: Path | None = None
    secret_values: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    reference_renders: Sequence[Mapping[str, Any]] = ()
    replay_misses: Sequence[Mapping[str, Any]] | None = None
    total_api_requests: int | None = None
    egress_blocked_rows: Sequence[Mapping[str, Any]] | None = None
    overlay_responses: Sequence[Mapping[str, Any]] = ()


def _coerce_context(ctx: CloneIntegrityContext | Mapping[str, Any] | Any) -> CloneIntegrityContext:
    if isinstance(ctx, CloneIntegrityContext):
        return ctx

    def _get(key: str, default: Any = None) -> Any:
        if isinstance(ctx, Mapping):
            return ctx.get(key, default)
        return getattr(ctx, key, default)

    raw_bundle = _get("bundle_root")
    if raw_bundle is None:
        raise ValueError("CloneIntegrityContext requires 'bundle_root'")
    raw_track = _get("track", "")
    if isinstance(raw_track, UrlGymTrack):
        track = raw_track.value
    else:
        track = str(raw_track or "").strip().lower()

    raw_bp = _get("blueprint_root")
    blueprint_root = Path(raw_bp) if raw_bp is not None else None

    raw_secrets = _get("secret_values", ()) or ()
    if isinstance(raw_secrets, str):
        secret_values = (raw_secrets,) if raw_secrets else ()
    else:
        secret_values = tuple(str(s) for s in raw_secrets if s)

    raw_meta = _get("metadata")
    metadata: Mapping[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

    raw_renders = _get("reference_renders")
    raw_misses = _get("replay_misses")
    raw_total_api = _get("total_api_requests")
    raw_egress = _get("egress_blocked_rows")
    raw_overlay_resps = _get("overlay_responses")

    return CloneIntegrityContext(
        bundle_root=Path(raw_bundle),
        track=track,
        world=_get("world"),
        executor=_get("executor"),
        scenarios=tuple(_get("scenarios", ()) or ()),
        blueprint_root=blueprint_root,
        secret_values=secret_values,
        metadata=metadata,
        reference_renders=tuple(raw_renders or ()),
        replay_misses=tuple(raw_misses) if raw_misses is not None else None,
        total_api_requests=int(raw_total_api) if raw_total_api is not None else None,
        egress_blocked_rows=tuple(raw_egress) if raw_egress is not None else None,
        overlay_responses=tuple(raw_overlay_resps or ()),
    )


def _run_secret_leak_scan(
    bundle_root: Path,
    secret_values: tuple[str, ...],
    *,
    blueprint_root: Path | None = None,
) -> dict[str, Any]:
    """Invoke ``url_gym.scrub.assert_sealed_artifact_clean`` over bundle and blueprint roots."""
    roots_to_scan: list[Path] = [bundle_root]
    if blueprint_root is not None and blueprint_root.exists():
        try:
            blueprint_root.resolve().relative_to(bundle_root.resolve())
        except ValueError:
            roots_to_scan.append(blueprint_root)

    for target_root in roots_to_scan:
        scrub.assert_sealed_artifact_clean(target_root, secret_values)

    return {
        "passed": True,
        "secrets_checked": len(secret_values),
        "roots_scanned": len(roots_to_scan),
        "scanner": "url_gym.scrub",
    }


def _count_field(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return len(value)
    return 0


def _load_json_file(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None


def _message_text(entry: Any) -> str:
    if isinstance(entry, Mapping):
        return str(entry.get("text") or entry.get("message") or "")
    return str(entry or "")


def _is_csp_violation_entry(entry: Any) -> bool:
    if isinstance(entry, Mapping):
        src = str(entry.get("source") or "").strip().lower()
        if "csp" in src:
            return True
    text = _message_text(entry).lower()
    return any(marker in text for marker in _CSP_VIOLATION_MARKERS)


def _resolve_blueprint_dir(ctx: CloneIntegrityContext) -> Path | None:
    """Resolve blueprint directory across explicit root and all canonical bundle layouts."""
    candidates: list[Path] = []
    if ctx.blueprint_root is not None:
        candidates.append(ctx.blueprint_root)
    candidates.extend(
        [
            ctx.bundle_root / "generated" / "tool-server" / "blueprint",
            ctx.bundle_root / "tool-server" / "blueprint",
            ctx.bundle_root / "blueprint",
            ctx.bundle_root.parent / "blueprint",
            ctx.bundle_root.parent / "url-gym-capture",
        ]
    )
    first_dir: Path | None = None
    first_with_ref: Path | None = None
    first_with_bp: Path | None = None
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if first_dir is None:
            first_dir = candidate
        has_bp = (candidate / "blueprint.json").is_file()
        has_ref = (candidate / "reference").is_dir()
        if has_bp and has_ref:
            return candidate
        if has_bp and first_with_bp is None:
            first_with_bp = candidate
        if has_ref and first_with_ref is None:
            first_with_ref = candidate
    return first_with_bp or first_with_ref or first_dir


def _replay_manifest_candidates(bundle_root: Path) -> tuple[Path, ...]:
    return (
        bundle_root / "replay" / "manifest.json",
        bundle_root / "tool-server" / "replay" / "manifest.json",
        bundle_root / "generated" / "tool-server" / "replay" / "manifest.json",
    )


def _site_manifest_candidates(bundle_root: Path) -> tuple[Path, ...]:
    return (
        bundle_root / "site.json",
        bundle_root / "tool-server" / "site.json",
        bundle_root / "generated" / "tool-server" / "site.json",
    )


def _clone_site_index_candidates(bundle_root: Path) -> tuple[Path, ...]:
    return (
        bundle_root / "site" / "index.html",
        bundle_root / "tool-server" / "site" / "index.html",
        bundle_root / "generated" / "tool-server" / "site" / "index.html",
    )


def _tools_json_candidates(bundle_root: Path) -> tuple[Path, ...]:
    return (
        bundle_root / "tools.json",
        bundle_root / "tool-server" / "tools.json",
        bundle_root / "generated" / "tool-server" / "tools.json",
    )


def _site_routes_candidates(bundle_root: Path) -> tuple[Path, ...]:
    return (
        bundle_root / "site_routes.json",
        bundle_root / "tool-server" / "site_routes.json",
        bundle_root / "generated" / "tool-server" / "site_routes.json",
    )


def _resolve_replay_dir(bundle_root: Path) -> Path | None:
    for manifest_path in _replay_manifest_candidates(bundle_root):
        if manifest_path.is_file():
            return manifest_path.parent
    return None


def _resolve_site_dir(bundle_root: Path) -> Path | None:
    for idx_path in _clone_site_index_candidates(bundle_root):
        if idx_path.is_file():
            return idx_path.parent
    return None


def _check_bundle_structure(ctx: CloneIntegrityContext) -> dict[str, Any]:
    """Fail closed when required sealed bundle artifacts are missing or empty."""
    if not ctx.bundle_root.is_dir():
        return {
            "passed": False,
            "track": ctx.track,
            "error": f"bundle_root does not exist: {ctx.bundle_root}",
        }

    if ctx.track in (UrlGymTrack.REPLAY.value, UrlGymTrack.HYBRID.value):
        found_path: Path | None = None
        for candidate in _replay_manifest_candidates(ctx.bundle_root):
            if candidate.is_file():
                found_path = candidate
                break
        if found_path is None:
            return {
                "passed": False,
                "track": ctx.track,
                "error": "missing replay/manifest.json",
            }
        try:
            doc = json.loads(found_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {
                "passed": False,
                "track": ctx.track,
                "manifest_path": str(found_path.relative_to(ctx.bundle_root)),
                "error": f"invalid replay/manifest.json: {type(exc).__name__}: {exc}",
            }
        if not isinstance(doc, Mapping):
            return {
                "passed": False,
                "track": ctx.track,
                "manifest_path": str(found_path.relative_to(ctx.bundle_root)),
                "error": "replay/manifest.json must be a JSON object",
            }
        exchange_count = 0
        stats = doc.get("stats")
        if isinstance(stats, Mapping):
            raw_ex = stats.get("exchanges")
            if isinstance(raw_ex, int) and not isinstance(raw_ex, bool):
                exchange_count = raw_ex
        if exchange_count == 0:
            raw_ex_top = doc.get("exchanges")
            if isinstance(raw_ex_top, int) and not isinstance(raw_ex_top, bool):
                exchange_count = raw_ex_top
            elif isinstance(raw_ex_top, Sequence) and not isinstance(
                raw_ex_top, (str, bytes)
            ):
                exchange_count = len(raw_ex_top)
        if exchange_count < 1:
            return {
                "passed": False,
                "track": ctx.track,
                "manifest_path": str(found_path.relative_to(ctx.bundle_root)),
                "exchanges": exchange_count,
                "error": "replay/manifest.json must contain >= 1 exchange",
            }
        return {
            "passed": True,
            "track": ctx.track,
            "manifest_path": str(found_path.relative_to(ctx.bundle_root)),
            "exchanges": exchange_count,
        }

    # Clone track requires site/index.html
    for idx_path in _clone_site_index_candidates(ctx.bundle_root):
        if idx_path.is_file():
            return {
                "passed": True,
                "track": ctx.track,
                "site_index": str(idx_path.relative_to(ctx.bundle_root)),
            }
    return {
        "passed": False,
        "track": ctx.track,
        "error": "missing site/index.html for clone track",
    }


def _has_reference_routes(ctx: CloneIntegrityContext) -> bool:
    """Whether any reference route exists in metadata, blueprint, replay manifest, site manifest, or scenarios."""
    meta_routes = ctx.metadata.get("reference_routes")
    if isinstance(meta_routes, Sequence) and not isinstance(meta_routes, (str, bytes)):
        if any(
            (isinstance(item, str) and item.strip())
            or (isinstance(item, Mapping) and item.get("url"))
            for item in meta_routes
        ):
            return True

    bp_dir = _resolve_blueprint_dir(ctx)
    if bp_dir is not None:
        bp_doc = _load_json_file(bp_dir / "blueprint.json")
        if isinstance(bp_doc, Mapping):
            states = bp_doc.get("states")
            if isinstance(states, Sequence) and len(states) > 0:
                return True
            if isinstance(bp_doc.get("target_url"), str) and bp_doc["target_url"].strip():
                return True

    for manifest_path in _replay_manifest_candidates(ctx.bundle_root):
        doc = _load_json_file(manifest_path)
        if isinstance(doc, Mapping):
            if isinstance(doc.get("start_url"), str) and doc["start_url"].strip():
                return True
            origins = doc.get("origins")
            if isinstance(origins, Sequence) and len(origins) > 0:
                return True
            stats = doc.get("stats")
            if isinstance(stats, Mapping):
                ex = stats.get("exchanges")
                if isinstance(ex, int) and not isinstance(ex, bool) and ex > 0:
                    return True

    for site_path in _site_manifest_candidates(ctx.bundle_root):
        doc = _load_json_file(site_path)
        if isinstance(doc, Mapping):
            pages = doc.get("pages")
            if isinstance(pages, Sequence) and len(pages) > 0:
                return True
            if isinstance(doc.get("host"), str) and doc["host"].strip():
                return True

    for idx_path in _clone_site_index_candidates(ctx.bundle_root):
        if idx_path.is_file():
            return True

    for sc in ctx.scenarios:
        st = getattr(sc, "surface_task", None)
        if st is None and isinstance(sc, Mapping):
            st = sc.get("surface_task")
        url = (
            st.get("start_url")
            if isinstance(st, Mapping)
            else getattr(st, "start_url", None)
        )
        if isinstance(url, str) and url.strip():
            return True

    return False


def _has_blueprint_reference_data(ctx: CloneIntegrityContext) -> bool:
    """Whether blueprint_root holds reference screenshots or blueprint.json captured states."""
    bp_dir = _resolve_blueprint_dir(ctx)
    if bp_dir is None:
        return False
    ref_dir = bp_dir / "reference"
    if ref_dir.is_dir():
        if any(ref_dir.glob("state_*.png")) or any(ref_dir.glob("*.png")):
            return True
    bp_doc = _load_json_file(bp_dir / "blueprint.json")
    if isinstance(bp_doc, Mapping):
        states = bp_doc.get("states")
        if isinstance(states, Sequence) and not isinstance(states, (str, bytes)):
            if len(states) > 0:
                return True
    return False


def _count_network_event_api_requests(events: Any) -> int:
    """Count runtime non-static API requests from ``BrowserSession.snapshot()['network_events']``."""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        return 0
    count = 0
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        if ev.get("phase") == "request":
            continue
        url = str(ev.get("url") or "").strip().lower().split("?", 1)[0]
        if any(url.endswith(ext) for ext in STATIC_ASSET_EXTENSIONS):
            continue
        res_type = str(ev.get("resource_type") or "").strip().lower()
        if res_type in {"xhr", "fetch"}:
            count += 1
    return count


def _discover_reference_renders(
    ctx: CloneIntegrityContext,
) -> list[dict[str, Any]]:
    """Collect explicit programmatic renders, or render discovered reference routes via live executor."""
    if ctx.reference_renders:
        return [dict(r) for r in ctx.reference_renders if isinstance(r, Mapping)]

    bp_dir = _resolve_blueprint_dir(ctx)
    blueprint_doc = (
        _load_json_file(bp_dir / "blueprint.json")
        if bp_dir is not None
        else None
    )

    browser = None
    if ctx.executor is not None:
        resolver = getattr(ctx.executor, "_resolve_browser", None)
        browser = resolver() if callable(resolver) else getattr(ctx.executor, "browser", None)
    if browser is None and ctx.world is not None:
        browser = getattr(ctx.world, "browser_session", None)

    routes: list[dict[str, Any]] = []
    meta_routes = ctx.metadata.get("reference_routes")
    if isinstance(meta_routes, Sequence) and not isinstance(meta_routes, (str, bytes)):
        for item in meta_routes:
            if isinstance(item, str) and item.strip():
                routes.append({"url": item.strip()})
            elif isinstance(item, Mapping) and item.get("url"):
                routes.append(dict(item))
    if not routes and isinstance(blueprint_doc, Mapping):
        for st in blueprint_doc.get("states") or ():
            if isinstance(st, Mapping) and st.get("url"):
                routes.append(dict(st))
    if not routes:
        seen_urls: set[str] = set()
        for sc in ctx.scenarios:
            st = getattr(sc, "surface_task", None)
            if st is None and isinstance(sc, Mapping):
                st = sc.get("surface_task")
            url = (
                st.get("start_url")
                if isinstance(st, Mapping)
                else getattr(st, "start_url", None)
            )
            if isinstance(url, str) and url.strip() and url.strip() not in seen_urls:
                seen_urls.add(url.strip())
                routes.append({"url": url.strip()})
    if not routes:
        for manifest_path in _replay_manifest_candidates(ctx.bundle_root):
            doc = _load_json_file(manifest_path)
            if isinstance(doc, Mapping):
                start_url = str(doc.get("start_url") or "").strip()
                if start_url:
                    routes.append({"url": start_url})
                    break
    if not routes:
        for site_path in _site_manifest_candidates(ctx.bundle_root):
            doc = _load_json_file(site_path)
            if isinstance(doc, Mapping):
                host = str(doc.get("host") or "").strip()
                pages = doc.get("pages")
                if host and isinstance(pages, Sequence) and not isinstance(pages, (str, bytes)):
                    for page in pages:
                        if isinstance(page, str) and page.strip():
                            p = page.strip()
                            if not p.startswith("/"):
                                p = "/" + p
                            routes.append({"url": f"http://{host}{p}"})
                elif host:
                    routes.append({"url": f"http://{host}/"})
                if routes:
                    break

    if browser is not None and hasattr(browser, "navigate") and routes:
        live_renders: list[dict[str, Any]] = []
        for route_idx, route in enumerate(routes):
            url = str(route.get("url") or "").strip()
            if not url:
                continue
            try:
                browser.navigate(url)
                snap = browser.snapshot() if hasattr(browser, "snapshot") else {}
                if not isinstance(snap, Mapping):
                    snap = {}
            except Exception as exc:  # noqa: BLE001
                live_renders.append(
                    {
                        "url": url,
                        "page_errors": [f"{type(exc).__name__}: {exc}"],
                        "console_errors": [],
                        "csp_violations": [],
                    }
                )
                continue

            console_errs = list(snap.get("console_errors") or ())
            page_errs = list(snap.get("page_errors") or ())
            csp_viols = list(snap.get("csp_violations") or ())
            seen_csp_texts = {_message_text(v) for v in csp_viols}
            for entry in console_errs:
                if _is_csp_violation_entry(entry):
                    msg = _message_text(entry)
                    if msg not in seen_csp_texts:
                        csp_viols.append(entry)
                        seen_csp_texts.add(msg)
            for entry in snap.get("log_entries") or ():
                if _is_csp_violation_entry(entry):
                    msg = _message_text(entry)
                    if msg not in seen_csp_texts:
                        csp_viols.append(entry)
                        seen_csp_texts.add(msg)

            render_rec: dict[str, Any] = {
                "url": url,
                "console_errors": console_errs,
                "page_errors": page_errs,
                "csp_violations": csp_viols,
            }
            # Prefer full CDP Accessibility.getFullAXTree (matching Explorer's reference capture)
            # so large pages don't suffer false recall drops against BrowserSession.snapshot()'s
            # node-capped a11y_tree; fall back to snapshot's a11y_tree / ax_tree when unavailable.
            actual_ax = None
            cdp_call_fn = getattr(browser, "cdp_call", None)
            if callable(cdp_call_fn):
                try:
                    full_ax = cdp_call_fn(
                        "Accessibility.getFullAXTree", {}, internal=True, timeout=5.0
                    )
                    if isinstance(full_ax, Mapping) and isinstance(
                        full_ax.get("nodes"), Sequence
                    ):
                        actual_ax = full_ax
                except Exception:  # noqa: BLE001
                    actual_ax = None
            if actual_ax is None:
                actual_ax = snap.get("a11y_tree")
            if actual_ax is None:
                actual_ax = snap.get("ax_tree")
            if actual_ax is not None:
                render_rec["a11y_tree"] = actual_ax
                render_rec["actual_ax_tree"] = actual_ax

            raw_snap_shot = snap.get("screenshot")
            if isinstance(raw_snap_shot, (bytes, bytearray)) and raw_snap_shot:
                render_rec["actual_screenshot"] = bytes(raw_snap_shot)
            elif isinstance(raw_snap_shot, (str, Path)) and str(raw_snap_shot).strip():
                render_rec["actual_screenshot_path"] = Path(raw_snap_shot)
            elif isinstance(snap.get("screenshot_path"), (str, Path)) and str(
                snap["screenshot_path"]
            ).strip():
                render_rec["actual_screenshot_path"] = Path(snap["screenshot_path"])
            elif callable(getattr(browser, "screenshot", None)):
                try:
                    shot = browser.screenshot()
                    if isinstance(shot, (bytes, bytearray)) and shot:
                        render_rec["actual_screenshot"] = bytes(shot)
                    elif isinstance(shot, (str, Path)) and str(shot).strip():
                        render_rec["actual_screenshot_path"] = Path(shot)
                except Exception:  # noqa: BLE001
                    pass

            if snap.get("dhash") is not None:
                render_rec["actual_dhash"] = snap["dhash"]
            if snap.get("network_events") is not None:
                render_rec["network_events"] = list(snap.get("network_events") or ())
                net_api_count = _count_network_event_api_requests(
                    render_rec["network_events"]
                )
                if net_api_count > 0:
                    render_rec["api_requests"] = net_api_count
            refusal_counts = snap.get("refusal_counts")
            if isinstance(refusal_counts, Mapping):
                eg_count = _count_field(refusal_counts.get("egress_blocked"))
                if eg_count > 0:
                    render_rec["egress_blocked"] = eg_count
            if route.get("dhash"):
                render_rec["reference_dhash"] = route["dhash"]
            if bp_dir is not None:
                ref_shot: Path | None = None
                if route.get("screenshot_ref"):
                    cand = bp_dir / str(route["screenshot_ref"])
                    if cand.is_file():
                        ref_shot = cand
                if ref_shot is None:
                    state_id = route.get("id")
                    if state_id is not None and not isinstance(state_id, bool):
                        cand = bp_dir / "reference" / f"state_{state_id}.png"
                        if cand.is_file():
                            ref_shot = cand
                if ref_shot is None:
                    cand = bp_dir / "reference" / f"state_{route_idx}.png"
                    if cand.is_file():
                        ref_shot = cand
                if ref_shot is not None:
                    render_rec["reference_screenshot_path"] = ref_shot

                if route.get("ax_tree_ref"):
                    ax_ref_str = str(route["ax_tree_ref"])
                    ref_ax = _load_json_file(bp_dir / ax_ref_str)
                    if ref_ax is None:
                        ax_name = Path(ax_ref_str).name
                        for ax_subdir in ("ax", "ax_trees"):
                            ref_ax = _load_json_file(bp_dir / ax_subdir / ax_name)
                            if ref_ax is not None:
                                break
                    if ref_ax is not None:
                        render_rec["reference_ax_tree"] = ref_ax
            if "reference_ax_tree" not in render_rec and route.get("ax_tree") is not None:
                render_rec["reference_ax_tree"] = route["ax_tree"]
            live_renders.append(render_rec)
        return live_renders

    if isinstance(blueprint_doc, Mapping) and isinstance(
        blueprint_doc.get("self_check"), Mapping
    ):
        sc_doc = blueprint_doc["self_check"]
        per_state = sc_doc.get("per_state")
        if isinstance(per_state, Sequence) and per_state:
            return [dict(item) for item in per_state if isinstance(item, Mapping)]
        return [
            {
                "url": str(blueprint_doc.get("target_url") or ""),
                "console_errors": _count_field(sc_doc.get("console_errors")),
                "page_errors": _count_field(sc_doc.get("page_errors")),
                "csp_violations": _count_field(sc_doc.get("csp_violations")),
            }
        ]

    return []


def _check_render_errors(
    renders: Sequence[Mapping[str, Any]],
    *,
    expected_routes: bool = True,
) -> dict[str, Any]:
    if not renders:
        if expected_routes:
            return {
                "passed": False,
                "routes_checked": 0,
                "console_errors": 0,
                "page_errors": 0,
                "csp_violations": 0,
                "failing_routes": [],
                "error": "no_reference_renders_collected",
            }
        return {
            "passed": False,
            "routes_checked": 0,
            "console_errors": 0,
            "page_errors": 0,
            "csp_violations": 0,
            "failing_routes": [],
            "error": "no_renders_evaluated",
        }

    total_console = 0
    total_page = 0
    total_csp = 0
    failing_routes: list[dict[str, Any]] = []

    for idx, render in enumerate(renders):
        route_label = str(render.get("url") or render.get("route") or f"route[{idx}]")
        raw_console = render.get("console_errors")
        raw_page = render.get("page_errors")
        raw_csp = render.get("csp_violations")

        c_err = _count_field(raw_console)
        p_err = _count_field(raw_page)
        if isinstance(raw_csp, Sequence) and not isinstance(
            raw_csp, (str, bytes, bytearray)
        ):
            seen_csp = {_message_text(v) for v in raw_csp}
            extra_csp = 0
            if isinstance(raw_console, Sequence) and not isinstance(
                raw_console, (str, bytes, bytearray)
            ):
                for entry in raw_console:
                    if (
                        _is_csp_violation_entry(entry)
                        and _message_text(entry) not in seen_csp
                    ):
                        extra_csp += 1
                        seen_csp.add(_message_text(entry))
            csp_err = len(raw_csp) + extra_csp
        else:
            csp_err = _count_field(raw_csp)
            if isinstance(raw_console, Sequence) and not isinstance(
                raw_console, (str, bytes, bytearray)
            ):
                inferred_csp = sum(
                    1 for entry in raw_console if _is_csp_violation_entry(entry)
                )
                csp_err = max(csp_err, inferred_csp)

        total_console += c_err
        total_page += p_err
        total_csp += csp_err
        if c_err > 0 or p_err > 0 or csp_err > 0:
            failing_routes.append(
                {
                    "route": route_label,
                    "console_errors": c_err,
                    "page_errors": p_err,
                    "csp_violations": csp_err,
                }
            )

    passed = total_console == 0 and total_page == 0 and total_csp == 0
    return {
        "passed": passed,
        "routes_checked": len(renders),
        "console_errors": total_console,
        "page_errors": total_page,
        "csp_violations": total_csp,
        "failing_routes": failing_routes,
    }


def _check_zero_egress(
    ctx: CloneIntegrityContext,
    renders: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    samples: list[Any] = []
    explicit_count = 0

    if ctx.egress_blocked_rows is not None:
        for row in ctx.egress_blocked_rows:
            explicit_count += 1
            if len(samples) < 10:
                samples.append(dict(row) if isinstance(row, Mapping) else str(row))

    for render in renders:
        for key in ("egress_blocked_rows", "egress_blocked"):
            val = render.get(key)
            if val is None:
                continue
            if isinstance(val, int) and not isinstance(val, bool):
                explicit_count += max(0, val)
            elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                explicit_count += len(val)
                for row in val:
                    if len(samples) < 10:
                        samples.append(dict(row) if isinstance(row, Mapping) else str(row))

    world_event_count = 0
    world_ledger_count = 0
    proxy_blocked_count = 0
    read_errors: list[str] = []

    world = ctx.world
    if world is not None:
        events_fn = getattr(world, "events", None)
        if callable(events_fn):
            try:
                for row in events_fn() or ():
                    if isinstance(row, Mapping) and (
                        row.get("refusal_code") == "egress_blocked"
                        or row.get("code") == "egress_blocked"
                    ):
                        world_event_count += 1
                        if len(samples) < 10:
                            samples.append(dict(row))
            except Exception as exc:  # noqa: BLE001
                read_errors.append(f"world.events: {type(exc).__name__}: {exc}")

        bs_fn = getattr(world, "browser_state", None)
        if callable(bs_fn):
            try:
                bsnap = bs_fn() or {}
                if isinstance(bsnap, Mapping):
                    rc = bsnap.get("refusal_counts")
                    if isinstance(rc, Mapping):
                        world_ledger_count = max(
                            world_ledger_count, _count_field(rc.get("egress_blocked"))
                        )
            except Exception as exc:  # noqa: BLE001
                read_errors.append(f"world.browser_state: {type(exc).__name__}: {exc}")

        state_fn = getattr(world, "state", None)
        if callable(state_fn):
            try:
                st = state_fn() or {}
                if isinstance(st, Mapping):
                    trace_rows = st.get("_alk_tool_trace") or ()
                    trace_egress = sum(
                        1
                        for row in trace_rows
                        if isinstance(row, Mapping)
                        and row.get("refusal_code") == "egress_blocked"
                    )
                    world_event_count = max(world_event_count, trace_egress)
            except Exception as exc:  # noqa: BLE001
                read_errors.append(f"world.state: {type(exc).__name__}: {exc}")

    proxies: list[Any] = []
    if world is not None and getattr(world, "egress_proxy", None) is not None:
        proxies.append(world.egress_proxy)
    if ctx.executor is not None:
        resolver = getattr(ctx.executor, "_resolve_browser", None)
        try:
            browser = (
                resolver()
                if callable(resolver)
                else getattr(ctx.executor, "browser", None)
            )
        except Exception as exc:  # noqa: BLE001
            browser = None
            read_errors.append(
                f"executor._resolve_browser: {type(exc).__name__}: {exc}"
            )
        if browser is not None and getattr(browser, "_egress_proxy", None) is not None:
            if browser._egress_proxy not in proxies:
                proxies.append(browser._egress_proxy)
    for proxy in proxies:
        blocked_fn = getattr(proxy, "blocked_requests", None)
        if callable(blocked_fn):
            try:
                blocked = list(blocked_fn() or ())
                proxy_blocked_count += len(blocked)
                for row in blocked:
                    if len(samples) < 10:
                        samples.append(dict(row) if isinstance(row, Mapping) else str(row))
            except Exception as exc:  # noqa: BLE001
                read_errors.append(
                    f"proxy.blocked_requests: {type(exc).__name__}: {exc}"
                )

    runtime_count = max(world_event_count, world_ledger_count, proxy_blocked_count)
    total_blocked = explicit_count + runtime_count
    result: dict[str, Any] = {
        "passed": total_blocked == 0 and not read_errors,
        "egress_blocked_count": total_blocked,
        "samples": samples,
    }
    if read_errors:
        result["read_errors"] = read_errors
    return result


def _is_static_or_telemetry_miss(row: Mapping[str, Any]) -> bool:
    kind = str(row.get("kind") or "").strip().lower()
    if kind in _EXCLUDED_MISS_KINDS:
        return True
    path = str(row.get("path") or "").strip().lower().split("?", 1)[0]
    if any(path.endswith(ext) for ext in STATIC_ASSET_EXTENSIONS):
        return True
    return False


def _check_api_miss_rate(
    ctx: CloneIntegrityContext,
    renders: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if ctx.track == UrlGymTrack.CLONE.value:
        return {
            "applicable": False,
            "passed": True,
            "detail": "not_applicable_for_clone",
        }

    miss_rows: list[Mapping[str, Any]] = []
    read_errors: list[str] = []
    if ctx.replay_misses is not None:
        miss_rows.extend(r for r in ctx.replay_misses if isinstance(r, Mapping))
    else:
        world = ctx.world
        if world is not None and callable(getattr(world, "state", None)):
            try:
                st = world.state() or {}
                if isinstance(st, Mapping):
                    raw_tbl = st.get("_alk_replay_misses") or ()
                    miss_rows.extend(r for r in raw_tbl if isinstance(r, Mapping))
            except Exception as exc:  # noqa: BLE001
                read_errors.append(f"world.state: {type(exc).__name__}: {exc}")

    for render in renders:
        r_misses = render.get("replay_misses")
        if isinstance(r_misses, Sequence) and not isinstance(r_misses, (str, bytes)):
            miss_rows.extend(r for r in r_misses if isinstance(r, Mapping))

    non_static_non_telemetry = [
        row for row in miss_rows if not _is_static_or_telemetry_miss(row)
    ]

    # Denominator MUST come ONLY from explicit programmatic arguments or live runtime
    # renders — NEVER from job metadata or total captured blueprint/manifest exchanges.
    total_api_requests: int | None = ctx.total_api_requests
    if total_api_requests is None:
        render_api_sum = 0
        for render in renders:
            if render.get("api_requests") is not None:
                render_api_sum += _count_field(render.get("api_requests"))
            elif render.get("network_events") is not None:
                render_api_sum += _count_network_event_api_requests(
                    render.get("network_events")
                )
        if render_api_sum > 0:
            total_api_requests = render_api_sum

    miss_count = len(non_static_non_telemetry)
    if miss_count > 0 and (total_api_requests is None or total_api_requests <= 0):
        # Fail closed: misses observed without a positive runtime API request count.
        miss_rate = 1.0
        passed = False
    elif miss_count == 0:
        miss_rate = 0.0
        passed = not read_errors
    else:
        assert total_api_requests is not None and total_api_requests > 0
        miss_rate = miss_count / total_api_requests
        passed = (not read_errors) and (miss_rate < MAX_API_MISS_RATE)

    result: dict[str, Any] = {
        "applicable": True,
        "passed": passed,
        "api_misses": miss_count,
        "total_miss_rows": len(miss_rows),
        "excluded_static_or_telemetry": len(miss_rows) - miss_count,
        "total_api_requests": total_api_requests or 0,
        "miss_rate": round(miss_rate, 6),
        "threshold": MAX_API_MISS_RATE,
    }
    if read_errors:
        result["read_errors"] = read_errors
    return result


def _load_registered_tools(ctx: CloneIntegrityContext) -> tuple[bool, set[str]]:
    """Return ``(tools_file_found, registered_tool_names)`` from ``tools.json``."""
    names: set[str] = set()
    found_file = False
    for candidate in _tools_json_candidates(ctx.bundle_root):
        doc = _load_json_file(candidate)
        if doc is None:
            continue
        found_file = True
        entries: Any = doc
        if isinstance(doc, Mapping) and "tools" in doc:
            entries = doc["tools"]
        if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
            for item in entries:
                if isinstance(item, Mapping):
                    tname = item.get("name")
                    if isinstance(tname, str) and tname.strip():
                        names.add(tname.strip())
                elif isinstance(item, str) and item.strip():
                    names.add(item.strip())
    return found_file, names


def _check_json_shape_superset(
    captured: Any,
    actual: Any,
    path: str = "$",
    *,
    _depth: int = 0,
    _max_depth: int = 32,
) -> list[str]:
    """Recursively verify that ``actual`` is a structural JSON superset of ``captured``."""
    errors: list[str] = []
    if _depth >= _max_depth:
        return errors
    if isinstance(captured, Mapping):
        if not isinstance(actual, Mapping):
            errors.append(
                f"{path}: expected JSON object, got {type(actual).__name__}"
            )
            return errors
        missing = sorted(set(captured.keys()) - set(actual.keys()), key=str)
        for key in missing:
            errors.append(f"{path}.{key}: missing captured key")
        for key in sorted(set(captured.keys()) & set(actual.keys()), key=str):
            cap_val = captured[key]
            if cap_val is None:
                continue
            errors.extend(
                _check_json_shape_superset(
                    cap_val,
                    actual[key],
                    f"{path}.{key}",
                    _depth=_depth + 1,
                    _max_depth=_max_depth,
                )
            )
        return errors

    if isinstance(captured, list) and captured and all(
        isinstance(item, Mapping) for item in captured
    ):
        if not isinstance(actual, list):
            errors.append(
                f"{path}: expected JSON array, got {type(actual).__name__}"
            )
            return errors
        if actual:
            errors.extend(
                _check_json_shape_superset(
                    captured[0],
                    actual[0],
                    f"{path}[0]",
                    _depth=_depth + 1,
                    _max_depth=_max_depth,
                )
            )
        return errors

    return errors


def _scenario_solution_steps(scenario: Any) -> tuple[str, list[str]]:
    if isinstance(scenario, Mapping):
        key = str(scenario.get("scenario_key") or scenario.get("name") or "scenario")
        raw_steps = scenario.get("solution") or ()
    else:
        key = str(
            getattr(scenario, "scenario_key", "")
            or getattr(scenario, "name", "")
            or "scenario"
        )
        raw_steps = getattr(scenario, "solution", ()) or ()

    tools: list[str] = []
    for step in raw_steps:
        tool = (
            step.get("tool")
            if isinstance(step, Mapping)
            else getattr(step, "tool", None)
        )
        if isinstance(tool, str) and tool.strip():
            tools.append(tool.strip())
    return key, tools


def _captured_write_endpoints(ctx: CloneIntegrityContext) -> list[str] | None:
    """Write endpoints seen during capture; ``None`` when neither record of them is readable."""
    endpoints: set[str] = set()
    recorded = False
    declared = ctx.metadata.get("mutation_endpoints")
    if isinstance(declared, (list, tuple)):
        recorded = True
        endpoints.update(str(item) for item in declared)
    bp_dir = _resolve_blueprint_dir(ctx)
    if bp_dir is not None:
        try:
            blueprint = SiteBlueprint.model_validate(
                _load_json_file(bp_dir / "blueprint.json")
            )
        except ValidationError:
            # A missing or partial blueprint says nothing about writes; the metadata still may.
            pass
        else:
            recorded = True
            endpoints.update(_collect_mutation_endpoints(blueprint))
    return sorted(endpoints) if recorded else None


def _missing_write_overlay_error(
    ctx: CloneIntegrityContext, overlay: Sequence[RouteAlias]
) -> str | None:
    """``missing_write_route_error`` for a bundle, which may hold no record of the captured writes."""
    endpoints = _captured_write_endpoints(ctx)
    if endpoints is not None:
        return missing_write_route_error(endpoints, overlay)
    if any(alias.method != "GET" for alias in overlay):
        return None
    return (
        "hybrid bundle has no write_overlay write route and no record of the captured "
        "write endpoints"
    )


def _check_route_aliases_and_overlay(ctx: CloneIntegrityContext) -> dict[str, Any]:
    if ctx.track == UrlGymTrack.REPLAY.value:
        return {
            "applicable": False,
            "passed": True,
            "detail": "not_applicable_for_replay",
        }

    _found_tools, known_tools = _load_registered_tools(ctx)
    alias_errors: list[str] = []
    total_aliases = 0
    checked_sources: list[str] = []
    has_write_overlay_routes = False
    overlay_aliases: list[RouteAlias] = []

    # 1. Check site_routes.json if present
    for routes_path in _site_routes_candidates(ctx.bundle_root):
        if not routes_path.is_file():
            continue
        raw_doc = _load_json_file(routes_path)
        if raw_doc is None:
            alias_errors.append(f"malformed JSON in {routes_path.name}")
            continue
        checked_sources.append(str(routes_path.relative_to(ctx.bundle_root)))
        try:
            table = parse_route_aliases(raw_doc, known_tools=known_tools)
            total_aliases += len(table.routes)
        except RouteAliasError as exc:
            alias_errors.append(f"{routes_path.name}: {exc}")

    # 2. Check replay/manifest.json["write_overlay"] if present
    for manifest_path in _replay_manifest_candidates(ctx.bundle_root):
        if not manifest_path.is_file():
            continue
        raw_manifest = _load_json_file(manifest_path)
        if not isinstance(raw_manifest, Mapping):
            continue
        write_overlay = raw_manifest.get("write_overlay")
        if write_overlay is None:
            continue
        raw_overlay_routes = (
            write_overlay.get("routes")
            if isinstance(write_overlay, Mapping)
            else write_overlay
        )
        if (
            isinstance(raw_overlay_routes, Sequence)
            and not isinstance(raw_overlay_routes, (str, bytes))
            and len(raw_overlay_routes) > 0
        ):
            has_write_overlay_routes = True
        checked_sources.append(
            f"{manifest_path.relative_to(ctx.bundle_root)}#write_overlay"
        )
        try:
            table = parse_route_aliases(write_overlay, known_tools=known_tools)
            total_aliases += len(table.routes)
            overlay_aliases.extend(table.routes)
        except RouteAliasError as exc:
            alias_errors.append(f"write_overlay: {exc}")

    if (
        ctx.track == UrlGymTrack.HYBRID.value
        and has_write_overlay_routes
        and len(known_tools) == 0
    ):
        alias_errors.append(
            "hybrid bundle declares write_overlay routes but tools.json has 0 registered tools"
        )
    if (
        ctx.track == UrlGymTrack.HYBRID.value
        and not alias_errors
        and (missing_overlay := _missing_write_overlay_error(ctx, overlay_aliases))
    ):
        alias_errors.append(missing_overlay)

    # 3. Optional overlay response-shape conformance (actual keys >= captured keys, recursively)
    shape_errors: list[str] = []
    for idx, pair in enumerate(ctx.overlay_responses):
        if not isinstance(pair, Mapping):
            continue
        route_label = str(pair.get("route") or f"overlay[{idx}]")
        captured = pair.get("captured")
        actual = pair.get("actual")
        if isinstance(captured, Mapping):
            if not isinstance(actual, Mapping):
                shape_errors.append(
                    f"{route_label}: actual response is not a JSON object"
                )
            else:
                missing = sorted(set(captured.keys()) - set(actual.keys()), key=str)
                if missing:
                    shape_errors.append(
                        f"{route_label}: missing captured response keys {missing}"
                    )
                for key in sorted(set(captured.keys()) & set(actual.keys()), key=str):
                    cap_val = captured[key]
                    if cap_val is None:
                        continue
                    for nested_err in _check_json_shape_superset(
                        cap_val, actual[key], f"$.{key}"
                    ):
                        shape_errors.append(f"{route_label}: {nested_err}")
        elif isinstance(captured, list) and captured and all(
            isinstance(item, Mapping) for item in captured
        ):
            for nested_err in _check_json_shape_superset(captured, actual, "$"):
                shape_errors.append(f"{route_label}: {nested_err}")

    # 4. Hybrid track: scenarios must use browser_* actions only, never direct site tool calls
    direct_tool_violations: list[dict[str, Any]] = []
    if ctx.track == UrlGymTrack.HYBRID.value:
        scenarios_to_check: list[Any] = list(ctx.scenarios)
        if not scenarios_to_check:
            for sc_dir in (
                ctx.bundle_root / "scenarios",
                ctx.bundle_root / "tool-server" / "scenarios",
                ctx.bundle_root / "generated" / "scenarios",
            ):
                if not sc_dir.is_dir():
                    continue
                for sc_file in sorted(sc_dir.rglob("*.json")):
                    doc = _load_json_file(sc_file)
                    if isinstance(doc, Mapping):
                        if "solution" in doc:
                            scenarios_to_check.append(doc)
                        elif isinstance(doc.get("scenarios"), Sequence) and not isinstance(
                            doc.get("scenarios"), (str, bytes)
                        ):
                            for item in doc["scenarios"]:
                                if isinstance(item, Mapping) and "solution" in item:
                                    scenarios_to_check.append(item)
                    elif isinstance(doc, Sequence) and not isinstance(doc, (str, bytes)):
                        for item in doc:
                            if isinstance(item, Mapping) and "solution" in item:
                                scenarios_to_check.append(item)
        for sc in scenarios_to_check:
            sc_key, step_tools = _scenario_solution_steps(sc)
            non_browser = [t for t in step_tools if not t.startswith("browser_")]
            if non_browser:
                direct_tool_violations.append(
                    {
                        "scenario": sc_key,
                        "direct_tools": non_browser,
                    }
                )

    passed = not alias_errors and not shape_errors and not direct_tool_violations
    return {
        "applicable": True,
        "passed": passed,
        "alias_count": total_aliases,
        "checked_sources": checked_sources,
        "registered_tools_count": len(known_tools),
        "alias_errors": alias_errors,
        "shape_errors": shape_errors,
        "direct_tool_violations": direct_tool_violations,
    }


def _extract_ax_landmarks(raw: Any) -> set[tuple[str, str]]:
    """Extract normalized ``(role, name)`` landmarks from an AX tree or landmark list."""
    landmarks: set[tuple[str, str]] = set()
    if raw is None:
        return landmarks

    def _str_field(val: Any) -> str:
        if isinstance(val, Mapping):
            inner = val.get("value")
            return str(inner).strip().lower() if inner is not None else ""
        if isinstance(val, str):
            return val.strip().lower()
        return ""

    def _visit(node: Any) -> None:
        if isinstance(node, str):
            text = node.strip().lower()
            if text:
                landmarks.add(("landmark", text))
            return
        if (
            isinstance(node, tuple)
            and len(node) == 2
            and all(isinstance(part, str) for part in node)
        ):
            role = node[0].strip().lower()
            name = node[1].strip().lower()
            if role and role not in _IGNORED_AX_ROLES:
                landmarks.add((role, name))
            return
        if isinstance(node, Mapping):
            if "nodes" in node and isinstance(node["nodes"], Sequence):
                for child in node["nodes"]:
                    _visit(child)
                return
            if node.get("ignored") is True:
                return
            role = _str_field(node.get("role"))
            name = _str_field(node.get("name"))
            if role and role not in _IGNORED_AX_ROLES:
                landmarks.add((role, name))
            children = node.get("children")
            if isinstance(children, Sequence) and not isinstance(children, (str, bytes)):
                for child in children:
                    _visit(child)
            return
        if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
            for item in node:
                _visit(item)

    _visit(raw)
    return landmarks


def _resolve_dhash(
    render: Mapping[str, Any],
    *,
    dhash_key: str,
    bytes_key: str,
    path_key: str,
) -> str | None:
    explicit = render.get(dhash_key)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    raw_img = render.get(bytes_key)
    if isinstance(raw_img, (bytes, bytearray)):
        return compute_dhash(bytes(raw_img))
    if isinstance(raw_img, (str, Path)):
        p = Path(raw_img)
        if p.is_file():
            return compute_dhash(p.read_bytes())
    raw_path = render.get(path_key)
    if isinstance(raw_path, (str, Path)):
        p = Path(raw_path)
        if p.is_file():
            return compute_dhash(p.read_bytes())
    return None


def _check_structural_fidelity(
    renders: Sequence[Mapping[str, Any]],
    *,
    has_reference_data: bool = False,
) -> dict[str, Any]:
    per_route: list[dict[str, Any]] = []
    routes_evaluated = 0
    routes_passed = 0

    for idx, render in enumerate(renders):
        route_label = str(render.get("url") or render.get("route") or f"route[{idx}]")

        # AX-landmark recall
        ax_recall: float | None = None
        ref_ax_raw = render.get("reference_ax_tree")
        if ref_ax_raw is None:
            ref_ax_raw = render.get("reference_landmarks")
        actual_ax_raw = render.get("actual_ax_tree")
        if actual_ax_raw is None:
            actual_ax_raw = render.get("a11y_tree")
        if actual_ax_raw is None:
            actual_ax_raw = render.get("ax_tree")
        if actual_ax_raw is None:
            actual_ax_raw = render.get("actual_landmarks")

        ref_landmarks_count = 0
        actual_landmarks_count = (
            len(_extract_ax_landmarks(actual_ax_raw))
            if actual_ax_raw is not None
            else 0
        )
        if ref_ax_raw is not None:
            ref_landmarks = _extract_ax_landmarks(ref_ax_raw)
            actual_landmarks = _extract_ax_landmarks(actual_ax_raw)
            ref_landmarks_count = len(ref_landmarks)
            actual_landmarks_count = len(actual_landmarks)
            if ref_landmarks:
                ax_recall = len(ref_landmarks & actual_landmarks) / len(ref_landmarks)
            elif actual_landmarks:
                # Fail closed: reference AX tree was explicitly loaded/supplied with 0
                # landmarks (e.g. a failed getFullAXTree saved {"nodes": []}) while the
                # actual rendered page has real landmarks.
                ax_recall = 0.0
            else:
                ax_recall = 1.0
        elif render.get("ax_landmark_recall") is not None:
            ax_recall = float(render["ax_landmark_recall"])

        # dHash Hamming distance
        dhash_dist: int | None = None
        if render.get("dhash_distance") is not None:
            dhash_dist = int(render["dhash_distance"])
        else:
            ref_dhash = _resolve_dhash(
                render,
                dhash_key="reference_dhash",
                bytes_key="reference_screenshot",
                path_key="reference_screenshot_path",
            )
            actual_dhash = _resolve_dhash(
                render,
                dhash_key="actual_dhash",
                bytes_key="actual_screenshot",
                path_key="actual_screenshot_path",
            )
            ref_visual_declared = bool(
                render.get("reference_dhash")
                or render.get("reference_screenshot")
                or render.get("reference_screenshot_path")
            )
            if ref_dhash is not None or ref_visual_declared:
                dhash_dist = hamming_distance(ref_dhash, actual_dhash)
                if dhash_dist is None:
                    # Reference visual provided without a valid comparable actual visual -> fail route.
                    dhash_dist = 64

        if ax_recall is None and dhash_dist is None:
            continue

        routes_evaluated += 1
        ax_ok = ax_recall is None or ax_recall >= MIN_AX_LANDMARK_RECALL
        dhash_ok = dhash_dist is None or dhash_dist <= MAX_DHASH_HAMMING_DISTANCE
        route_ok = ax_ok and dhash_ok
        if route_ok:
            routes_passed += 1

        entry: dict[str, Any] = {
            "route": route_label,
            "passed": route_ok,
            "reference_landmarks_count": ref_landmarks_count,
            "actual_landmarks_count": actual_landmarks_count,
        }
        if ax_recall is not None:
            entry["ax_landmark_recall"] = round(ax_recall, 4)
        if dhash_dist is not None:
            entry["dhash_distance"] = dhash_dist
        per_route.append(entry)

    if routes_evaluated == 0:
        if has_reference_data:
            return {
                "passed": False,
                "routes_evaluated": 0,
                "routes_passed": 0,
                "pass_ratio": 0.0,
                "detail": "reference_data_unevaluated",
                "error": (
                    "blueprint reference screenshots or captured states exist, "
                    "but 0 routes were evaluated for structural fidelity"
                ),
                "per_route": [],
            }
        return {
            "passed": True,
            "routes_evaluated": 0,
            "routes_passed": 0,
            "pass_ratio": 1.0,
            "detail": "no_reference_data",
            "per_route": [],
        }

    pass_ratio = routes_passed / routes_evaluated
    passed = pass_ratio >= MIN_STRUCTURAL_PASS_RATIO
    return {
        "passed": passed,
        "routes_evaluated": routes_evaluated,
        "routes_passed": routes_passed,
        "pass_ratio": round(pass_ratio, 4),
        "min_ax_recall": MIN_AX_LANDMARK_RECALL,
        "max_dhash_distance": MAX_DHASH_HAMMING_DISTANCE,
        "min_pass_ratio": MIN_STRUCTURAL_PASS_RATIO,
        "per_route": per_route,
    }


def check_clone_integrity(
    ctx: CloneIntegrityContext | Mapping[str, Any],
) -> CertificationCheckResult:
    """Verify URL-to-Gym sealed bundle integrity before the 4 standard CUA checks."""
    t0 = time.monotonic()
    try:
        resolved = _coerce_context(ctx)
    except Exception as exc:  # noqa: BLE001
        return CertificationCheckResult(
            name="clone_integrity",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"invalid clone_integrity context: {exc}",
        )

    if resolved.track not in _VALID_TRACKS:
        return CertificationCheckResult(
            name="clone_integrity",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"unsupported url_gym track: {resolved.track!r}",
            evidence={"track": resolved.track},
        )

    sub_checks: dict[str, dict[str, Any]] = {}

    # Sub-check 6 (fail-immediate): Secret leak scan
    bp_dir = _resolve_blueprint_dir(resolved)
    try:
        sub_checks["secret_leak_scan"] = _run_secret_leak_scan(
            resolved.bundle_root,
            resolved.secret_values,
            blueprint_root=bp_dir or resolved.blueprint_root,
        )
    except ReleaseError as exc:
        code = getattr(exc, "code", "url_gym_secret_leak")
        sub_checks["secret_leak_scan"] = {
            "passed": False,
            "code": code,
            "error": str(exc),
        }
        return CertificationCheckResult(
            name="clone_integrity",
            status=CheckStatus.FAILED,
            duration_ms=int((time.monotonic() - t0) * 1000),
            detail=f"secret leak detected ({code}): {exc}",
            evidence={
                "track": resolved.track,
                "sub_checks": sub_checks,
                "failed_sub_checks": ["secret_leak_scan"],
            },
        )

    # Sub-check 0 (fail-closed): Required bundle structure for the declared track
    sub_checks["bundle_structure"] = _check_bundle_structure(resolved)

    # Discover or render reference routes
    renders = _discover_reference_renders(resolved)

    # Sub-check 1: Zero console/page/CSP errors (and fail-closed on 0 renders)
    sub_checks["render_errors"] = _check_render_errors(
        renders, expected_routes=_has_reference_routes(resolved)
    )

    # Sub-check 2: zero_egress
    sub_checks["zero_egress"] = _check_zero_egress(resolved, renders)

    # Sub-check 3: API miss rate < 2% (replay & hybrid only)
    sub_checks["api_miss_rate"] = _check_api_miss_rate(resolved, renders)

    # Sub-check 4: Route aliases / write overlay & hybrid browser-only solutions
    sub_checks["route_aliases_and_overlay"] = _check_route_aliases_and_overlay(resolved)

    # Sub-check 5: Structural fidelity (AX-landmark recall & dHash)
    sub_checks["structural_fidelity"] = _check_structural_fidelity(
        renders, has_reference_data=_has_blueprint_reference_data(resolved)
    )

    failed_sub_checks = [
        name for name, result in sub_checks.items() if not result.get("passed", False)
    ]
    passed = not failed_sub_checks
    duration_ms = int((time.monotonic() - t0) * 1000)

    detail = (
        f"clone_integrity passed for track={resolved.track}"
        if passed
        else f"clone_integrity failed ({resolved.track}): {', '.join(failed_sub_checks)}"
    )
    return CertificationCheckResult(
        name="clone_integrity",
        status=CheckStatus.PASSED if passed else CheckStatus.FAILED,
        duration_ms=duration_ms,
        detail=detail,
        evidence={
            "track": resolved.track,
            "sub_checks": sub_checks,
            "failed_sub_checks": failed_sub_checks,
            # Certification quotes `failures` in the reason it stores with the build. A failure
            # here does not reopen the builder: save_world refuses a missing write route.
            "failures": list(
                sub_checks["route_aliases_and_overlay"].get("alias_errors", ())
            ),
        },
    )


__all__ = [
    "CloneIntegrityContext",
    "MAX_API_MISS_RATE",
    "MAX_DHASH_HAMMING_DISTANCE",
    "MIN_AX_LANDMARK_RECALL",
    "MIN_STRUCTURAL_PASS_RATIO",
    "URL_GYM_PRE_CHECK_NAMES",
    "check_clone_integrity",
]
