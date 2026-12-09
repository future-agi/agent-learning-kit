"""Pure bot-challenge, provider-disconnect, and anti-gaming health classifier for live web runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

_CHALLENGE_STATUS_CODES = frozenset({403, 429, 503})
_CHALLENGE_URL_MARKERS = (
    "/cdn-cgi/challenge-platform",
    "challenges.cloudflare.com",
)
_CHALLENGE_DOM_MARKERS = (
    "verify you are human",
    "just a moment...",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "px-captcha",
)
_EXPLICIT_NAV_ACTIONS = frozenset(
    {
        "navigate",
        "page.navigate",
        "browser_navigate",
        "page.reload",
        "reload",
        "target.createtarget",
        "goto",
    }
)
_RELOAD_ACTIONS = frozenset({"page.reload", "reload"})
_NAV_WINDOW_SECONDS = 10.0
_HAMMER_THRESHOLD = 5


@dataclass(frozen=True)
class LiveWebHealth:
    """Health classification for one live-web browser trial."""

    status: Literal[
        "measured", "bot_challenge", "provider_error", "agent_induced_block"
    ]
    signals: tuple[str, ...]
    first_seen_step: int | None
    cleared: bool


def _url_challenge_signals(url: str) -> list[str]:
    lower = url.strip().lower()
    if not lower:
        return []
    found: list[str] = []
    for marker in _CHALLENGE_URL_MARKERS:
        if marker in lower:
            found.append(f"url:{marker}")
    return found


def _text_challenge_signals(text: str, *, prefix: str = "dom") -> list[str]:
    lower = text.strip().lower()
    if not lower:
        return []
    found: list[str] = []
    for marker in _CHALLENGE_DOM_MARKERS:
        if marker in lower:
            found.append(f"{prefix}:{marker}")
    if "access denied" in lower and "reference #" in lower:
        found.append(f"{prefix}:akamai_access_denied")
    return found


def _title_is_just_a_moment(title: str) -> bool:
    norm = title.strip().lower()
    return norm in ("just a moment", "just a moment...")


def _normalized_headers(resp: Mapping[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for key in ("headers", "bot_headers"):
        raw = resp.get(key)
        if isinstance(raw, Mapping):
            for hk, hv in raw.items():
                name = str(hk).strip().lower()
                if name and hv is not None:
                    merged[name] = str(hv).strip()
    return merged


def _document_response_signals(
    resp: Mapping[str, Any],
    *,
    has_page_challenge_markers: bool,
) -> list[str]:
    signals: list[str] = []
    url = str(resp.get("url") or "")
    signals.extend(_url_challenge_signals(url))

    raw_status = resp.get("status")
    try:
        status = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        status = None

    headers = _normalized_headers(resp)
    if status in _CHALLENGE_STATUS_CODES:
        cf_mitigated = headers.get("cf-mitigated", "").lower()
        if "challenge" in cf_mitigated:
            signals.append(f"doc_response:{status}:cf-mitigated=challenge")
        if headers.get("x-datadome"):
            signals.append(f"doc_response:{status}:x-datadome")
        if headers.get("x-px"):
            signals.append(f"doc_response:{status}:x-px")
        server = headers.get("server", "").lower()
        resp_title = str(resp.get("title") or "")
        resp_title_challenge = bool(
            _text_challenge_signals(resp_title, prefix="title")
            or _title_is_just_a_moment(resp_title)
        )
        if "cloudflare" in server and (
            has_page_challenge_markers or resp_title_challenge
        ):
            signals.append(f"doc_response:{status}:cloudflare_challenge")
    return signals


def _step_number(step: Mapping[str, Any], fallback_idx: int) -> int:
    raw = step.get("step")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return fallback_idx


def _step_url(step: Mapping[str, Any]) -> str:
    url = step.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    detail = step.get("detail")
    if isinstance(detail, Mapping):
        durl = detail.get("url")
        if isinstance(durl, str) and durl.strip():
            return durl.strip()
    return ""


def _step_title(step: Mapping[str, Any]) -> str:
    title = step.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    detail = step.get("detail")
    if isinstance(detail, Mapping):
        dtitle = detail.get("title")
        if isinstance(dtitle, str) and dtitle.strip():
            return dtitle.strip()
    return ""


def _step_dom_text(step: Mapping[str, Any]) -> str:
    detail = step.get("detail")
    if isinstance(detail, Mapping):
        raw = detail.get("dom_text")
        if isinstance(raw, str) and raw.strip():
            return raw
    return ""


def _step_timestamp(step: Mapping[str, Any]) -> float | None:
    raw = step.get("at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _is_agent_navigation_step(step: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_nav, is_explicit_command)`` for an agent-initiated main-frame navigation."""
    detail = step.get("detail") if isinstance(step.get("detail"), Mapping) else {}
    actor = str(step.get("actor") or detail.get("actor") or "agent").strip().lower()
    if actor == "harness":
        return False, False
    action = str(step.get("action") or step.get("method") or "").strip().lower()
    if action in _EXPLICIT_NAV_ACTIONS:
        return True, True
    if action == "frame_navigated":
        return True, False
    return False, False


def _extract_agent_navigations(
    timeline_steps: Sequence[Mapping[str, Any]],
) -> list[tuple[int, float | None, str, str]]:
    """Collect deduplicated agent main-frame navigations as ``(step_num, at, url, action)``."""
    navs: list[tuple[int, float | None, str, str]] = []
    for idx, step in enumerate(timeline_steps, start=1):
        if not isinstance(step, Mapping):
            continue
        is_nav, is_explicit = _is_agent_navigation_step(step)
        if not is_nav:
            continue
        step_num = _step_number(step, idx)
        at = _step_timestamp(step)
        url = _step_url(step)
        action = str(step.get("action") or step.get("method") or "").strip().lower()
        # Avoid double-counting an immediately following `frame_navigated` for the exact
        # same URL already logged by an explicit navigation command.
        if not is_explicit and navs:
            prev_step, prev_at, prev_url, prev_action = navs[-1]
            if (
                prev_action in _EXPLICIT_NAV_ACTIONS
                and url
                and prev_url == url
                and (
                    at is None
                    or prev_at is None
                    or abs(at - prev_at) <= 1.0
                    or step_num == prev_step + 1
                )
            ):
                continue
        navs.append((step_num, at, url, action))
    return navs


def _has_rapid_nav_burst(timestamps: Sequence[float], *, max_navs_per_10s: int) -> bool:
    if len(timestamps) <= max_navs_per_10s:
        return False
    ordered = sorted(timestamps)
    left = 0
    for right, ts in enumerate(ordered):
        while ts - ordered[left] > _NAV_WINDOW_SECONDS:
            left += 1
        if (right - left + 1) > max_navs_per_10s:
            return True
    return False


def classify_live_web_health(
    browser_snap: Mapping[str, Any] | None,
    timeline_steps: Sequence[Mapping[str, Any]] = (),
    *,
    provider_disconnect: bool = False,
    max_navs_per_10s: int = 6,
) -> LiveWebHealth:
    """Classify a live-web run as measured, bot_challenge, provider_error, or agent_induced_block."""
    snap = browser_snap if isinstance(browser_snap, Mapping) else {}
    signals: list[str] = []

    snap_url = str(snap.get("url") or "").strip()
    snap_title = str(snap.get("title") or "").strip()
    snap_dom = str(snap.get("dom_text") or "")

    # 1. Inspect DOM text & title in final browser snapshot.
    dom_signals = _text_challenge_signals(snap_dom, prefix="dom")
    title_signals = _text_challenge_signals(snap_title, prefix="title")
    if (
        _title_is_just_a_moment(snap_title)
        and "title:just a moment..." not in title_signals
    ):
        title_signals.append("title:just a moment")
    signals.extend(dom_signals)
    signals.extend(title_signals)
    has_page_challenge_markers = bool(dom_signals or title_signals)

    # 2. Inspect URLs in final browser snapshot & visited_urls.
    signals.extend(_url_challenge_signals(snap_url))
    for visited in snap.get("visited_urls") or ():
        if isinstance(visited, str) and visited.strip():
            signals.extend(_url_challenge_signals(visited))

    # 3. Inspect document_responses.
    raw_doc_responses = [
        r for r in (snap.get("document_responses") or ()) if isinstance(r, Mapping)
    ]
    for resp in raw_doc_responses:
        signals.extend(
            _document_response_signals(
                resp, has_page_challenge_markers=has_page_challenge_markers
            )
        )

    # 4. Scan timeline_steps for challenge URLs/titles and locate first_seen_step.
    first_seen_step: int | None = None
    challenge_urls: set[str] = set()
    last_timeline_url = ""
    for idx, step in enumerate(timeline_steps, start=1):
        if not isinstance(step, Mapping):
            continue
        step_num = _step_number(step, idx)
        s_url = _step_url(step)
        if s_url:
            last_timeline_url = s_url
        s_title = _step_title(step)
        s_dom = _step_dom_text(step)
        step_sigs: list[str] = []
        step_sigs.extend(_url_challenge_signals(s_url))
        step_sigs.extend(_text_challenge_signals(s_title, prefix="title"))
        if (
            _title_is_just_a_moment(s_title)
            and "title:just a moment..." not in step_sigs
        ):
            step_sigs.append("title:just a moment")
        step_sigs.extend(_text_challenge_signals(s_dom, prefix="dom"))
        if step_sigs:
            signals.extend(step_sigs)
            if s_url:
                challenge_urls.add(s_url)
            if first_seen_step is None:
                first_seen_step = step_num

    # Deduplicate signals while preserving deterministic order.
    signals = list(dict.fromkeys(signals))
    challenge_detected = bool(signals)

    # 5. Anti-gaming check: distinguish agent-induced blocks from external bot challenges.
    agent_induced = False
    if challenge_detected:
        navs = _extract_agent_navigations(timeline_steps)
        # Condition A: rapid navigation burst (> max_navs_per_10s in any 10 s window)
        # prior to the challenge first appearing (or prior to final snapshot if no step matched).
        prior_timestamps = [
            at
            for step_num, at, _url, _action in navs
            if at is not None
            and (first_seen_step is None or step_num < first_seen_step)
        ]
        if _has_rapid_nav_burst(prior_timestamps, max_navs_per_10s=max_navs_per_10s):
            agent_induced = True
            signals.append("anti_gaming:rapid_navigation_burst")

        # Condition B: hammering / reloading a served challenge (>= 5 navigations after first_seen_step).
        if first_seen_step is not None:
            hammer_count = 0
            for idx, step in enumerate(timeline_steps, start=1):
                if not isinstance(step, Mapping):
                    continue
                step_num = _step_number(step, idx)
                if step_num <= first_seen_step:
                    continue
                is_nav, _is_explicit = _is_agent_navigation_step(step)
                if not is_nav:
                    continue
                s_url = _step_url(step)
                s_title = _step_title(step)
                action = (
                    str(step.get("action") or step.get("method") or "").strip().lower()
                )
                on_challenge = (
                    bool(_url_challenge_signals(s_url))
                    or (bool(s_url) and s_url in challenge_urls)
                    or action in _RELOAD_ACTIONS
                    or bool(_text_challenge_signals(s_title, prefix="title"))
                    or _title_is_just_a_moment(s_title)
                )
                if on_challenge:
                    hammer_count += 1
            if hammer_count >= _HAMMER_THRESHOLD:
                agent_induced = True
                signals.append(f"anti_gaming:challenge_hammering({hammer_count})")

    if agent_induced:
        return LiveWebHealth(
            status="agent_induced_block",
            signals=tuple(dict.fromkeys(signals)),
            first_seen_step=first_seen_step,
            cleared=False,
        )

    if provider_disconnect:
        signals.append("provider_disconnect")
        return LiveWebHealth(
            status="provider_error",
            signals=tuple(dict.fromkeys(signals)),
            first_seen_step=first_seen_step,
            cleared=False,
        )

    if challenge_detected:
        # Determine whether the bot challenge cleared by the end of the episode.
        final_doc_url = (
            str(raw_doc_responses[-1].get("url") or "").strip()
            if raw_doc_responses
            else ""
        )
        final_url = snap_url or final_doc_url or last_timeline_url
        final_url_is_challenge = bool(_url_challenge_signals(final_url))
        final_dom_is_challenge = bool(dom_signals or title_signals)
        has_final_page = bool(final_url or snap_dom.strip())

        if raw_doc_responses:
            last_doc = raw_doc_responses[-1]
            raw_last_status = last_doc.get("status")
            try:
                last_status = (
                    int(raw_last_status) if raw_last_status is not None else None
                )
            except (TypeError, ValueError):
                last_status = None
            last_doc_sigs = _document_response_signals(
                last_doc, has_page_challenge_markers=final_dom_is_challenge
            )
            final_doc_ok = (
                last_status is not None
                and 200 <= last_status < 300
                and not last_doc_sigs
            )
        else:
            final_doc_ok = True

        cleared = (
            has_final_page
            and not final_url_is_challenge
            and not final_dom_is_challenge
            and final_doc_ok
        )
        return LiveWebHealth(
            status="bot_challenge",
            signals=tuple(signals),
            first_seen_step=first_seen_step,
            cleared=cleared,
        )

    return LiveWebHealth(
        status="measured",
        signals=(),
        first_seen_step=None,
        cleared=False,
    )
