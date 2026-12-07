"""Thin OpenEnv / Gymnasium RL protocol bridge over ALK BrowserSession and DesktopSession.

Zero parallel stack: wraps an existing ``BrowserSession`` (``mode="browser"``) or
``DesktopSession`` (``mode="desktop"``), reuses ``CdpProxy`` / ``validate_safe_url`` /
``safe_token_equal`` / ``EgressProxy`` / ``evaluate_cua_guards`` directly, and exposes:

- ``AlkOpenEnv``: standard Python ``reset(seed=None)`` / ``step(action)`` / ``state()`` /
  ``close()`` loop with deterministic latch-once dense milestone rewards, terminal
  verifiers, CUA guard penalties, and JSONL / Parquet trajectory export.
- ``OpenEnvHttpServer``: lightweight authenticated ``ThreadingHTTPServer`` exposing
  ``GET /healthz``, ``POST /reset``, ``POST /step``, ``GET /state``,
  ``GET /trajectory``, and ``POST /close`` with constant-time Bearer token auth
  (``safe_token_equal``) for direct ``verl`` / TRL / OpenEnv trainer integration.
"""

from __future__ import annotations

import base64
import copy
import inspect
import json
import logging
import random
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .browser_door import BrowserSession, _strip_url_secrets, safe_token_equal, validate_safe_url
from .cua_rl_lane import ContentAddressedTrajectoryWriter
from .desktop_door import DesktopSession
from .egress_proxy import EgressProxy
from .run.grade import evaluate_cua_guards
from .visual_evidence import perceptually_changed
from .world_door import AGENT, ActionLog

logger = logging.getLogger(__name__)

_SENSITIVE_FIELD_TOKENS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "auth",
    "cookie",
    "credential",
)

_SPECIAL_KEY_SPECS: dict[str, dict[str, Any]] = {
    "enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
    "return": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
    "tab": {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9},
    "escape": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
    "esc": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
    "backspace": {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8},
    "delete": {"key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46},
    "space": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "text": " "},
    "arrowup": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38},
    "up": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38},
    "arrowdown": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40},
    "down": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40},
    "arrowleft": {"key": "ArrowLeft", "code": "ArrowLeft", "windowsVirtualKeyCode": 37},
    "left": {"key": "ArrowLeft", "code": "ArrowLeft", "windowsVirtualKeyCode": 37},
    "arrowright": {"key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
    "right": {"key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
    "home": {"key": "Home", "code": "Home", "windowsVirtualKeyCode": 36},
    "end": {"key": "End", "code": "End", "windowsVirtualKeyCode": 35},
    "pageup": {"key": "PageUp", "code": "PageUp", "windowsVirtualKeyCode": 33},
    "pagedown": {"key": "PageDown", "code": "PageDown", "windowsVirtualKeyCode": 34},
}


@dataclass(frozen=True)
class Milestone:
    """One deterministic dense-reward milestone latched at most once per episode."""

    name: str
    predicate: Callable[..., Any]
    weight: float = 0.25


@dataclass
class OpenEnvStepResult:
    """Standard OpenEnv / Gymnasium step return envelope."""

    observation: dict[str, Any]
    reward: float = 0.0
    done: bool = False
    info: dict[str, Any] = field(default_factory=dict)
    terminated: bool = False
    truncated: bool = False

    def __post_init__(self) -> None:
        if self.terminated or self.truncated:
            self.done = True
        elif self.done and not self.truncated:
            self.terminated = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation": self.observation,
            "reward": float(self.reward),
            "done": bool(self.done),
            "terminated": bool(self.terminated),
            "truncated": bool(self.truncated),
            "info": self.info,
        }


def _invoke_callback(fn: Callable[..., Any], obs: dict[str, Any], surface: Any) -> Any:
    """Call a verifier/milestone predicate accepting 0, 1 (obs), or 2 (obs, surface) positional args."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(obs)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 2:
        return fn(obs, surface)
    if len(positional) == 1:
        return fn(obs)
    return fn()


def _normalize_milestones(raw: Any) -> list[Milestone]:
    if not raw:
        return []
    items: list[Milestone] = []
    if isinstance(raw, Mapping):
        for name, spec in raw.items():
            if isinstance(spec, Milestone):
                items.append(spec)
            elif isinstance(spec, tuple) and len(spec) == 2:
                items.append(Milestone(name=str(name), predicate=spec[0], weight=float(spec[1])))
            elif callable(spec):
                items.append(Milestone(name=str(name), predicate=spec, weight=0.25))
            else:
                raise TypeError(f"Unsupported milestone spec for {name!r}: {spec!r}")
        return items

    for idx, entry in enumerate(raw):
        if isinstance(entry, Milestone):
            items.append(entry)
        elif isinstance(entry, Mapping):
            pred = entry.get("predicate") or entry.get("check") or entry.get("fn")
            if not callable(pred):
                raise TypeError(f"Milestone mapping at index {idx} missing callable predicate")
            name = str(entry.get("name") or f"milestone_{idx}")
            weight = float(entry.get("weight", entry.get("reward", 0.25)))
            items.append(Milestone(name=name, predicate=pred, weight=weight))
        elif isinstance(entry, tuple):
            if len(entry) == 3 and isinstance(entry[0], str) and callable(entry[1]):
                items.append(Milestone(name=entry[0], predicate=entry[1], weight=float(entry[2])))
            elif len(entry) == 2 and callable(entry[0]):
                items.append(Milestone(name=f"milestone_{idx}", predicate=entry[0], weight=float(entry[1])))
            else:
                raise TypeError(f"Unsupported milestone tuple at index {idx}: {entry!r}")
        else:
            raise TypeError(f"Unsupported milestone entry at index {idx}: {entry!r}")
    return items


def _sanitize_action_for_log(
    action: Mapping[str, Any], *, active_element_sensitive: bool = False
) -> dict[str, Any]:
    """Preserve RL-action semantics while stripping URL credentials and password/secret inputs."""
    selector_hint = str(action.get("selector") or "").lower()
    is_sensitive_field = (
        active_element_sensitive
        or bool(action.get("sensitive"))
        or any(tok in selector_hint for tok in _SENSITIVE_FIELD_TOKENS)
    )
    cleaned: dict[str, Any] = {}
    for key, val in action.items():
        lk = str(key).lower()
        if lk == "url" and isinstance(val, str):
            cleaned[key] = _strip_url_secrets(val)
        elif lk in ("text", "value") and is_sensitive_field:
            cleaned[key] = "<redacted>"
            cleaned["length"] = len(str(val or ""))
        elif any(tok in lk for tok in _SENSITIVE_FIELD_TOKENS):
            cleaned[key] = "<redacted>"
        else:
            cleaned[key] = val
    return cleaned


def _summarize_observation(obs: Mapping[str, Any], screenshot_sha256: str | None) -> dict[str, Any]:
    """Compact step-level observation summary suitable for JSONL/Parquet trajectory buffers."""
    summary: dict[str, Any] = {
        "mode": obs.get("mode"),
        "step": obs.get("step"),
        "viewport": obs.get("viewport"),
        "screenshot_sha256": screenshot_sha256,
    }
    if "url" in obs:
        summary["url"] = obs.get("url")
    if "title" in obs:
        summary["title"] = obs.get("title")
    if "elements" in obs and isinstance(obs.get("elements"), list):
        summary["element_count"] = len(obs["elements"])
    if "dom_text" in obs and isinstance(obs.get("dom_text"), str):
        summary["dom_text_preview"] = obs["dom_text"][:240]
    if "active_window" in obs:
        summary["active_window"] = obs.get("active_window")
    if "workspace_files" in obs and isinstance(obs.get("workspace_files"), list):
        summary["workspace_file_count"] = len(obs["workspace_files"])
    return summary


class _GuardWorldView:
    """Thin zero-copy view exposing ``browser_state``, ``events``, and ``surface_actions`` to ``evaluate_cua_guards``."""

    def __init__(self, env: AlkOpenEnv) -> None:
        self._env = env

    def browser_state(self) -> dict[str, Any]:
        if self._env._world is not None and hasattr(self._env._world, "browser_state"):
            return dict(self._env._world.browser_state())
        browser = self._env._browser_session()
        if browser is None:
            return {}
        try:
            return browser.snapshot()
        except Exception as exc:  # noqa: BLE001
            logger.warning("browser_state snapshot failed during guard check: %s", exc)
            return {}

    def events(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if self._env._world is not None and hasattr(self._env._world, "events"):
            try:
                rows.extend(self._env._world.events())
            except Exception as exc:  # noqa: BLE001
                logger.warning("world.events() failed during guard check: %s", exc)
        elif self._env._action_log is not None:
            try:
                rows.extend(self._env._action_log.rows())
            except Exception as exc:  # noqa: BLE001
                logger.warning("action_log.rows() failed during guard check: %s", exc)

        if self._env._egress_proxy is not None:
            seen_egress = sum(
                1 for r in rows if r.get("refusal_code") in ("egress_blocked", "write_blocked")
            )
            if seen_egress == 0:
                for req in self._env._egress_proxy.requests_log():
                    verdict = str(req.get("blocked") or req.get("verdict") or "")
                    if verdict in ("egress_blocked", "write_blocked", "refused", "blocked"):
                        code = "write_blocked" if verdict == "write_blocked" else "egress_blocked"
                        rows.append({"refusal_code": code, **req})
        return rows

    def surface_actions(self) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        if self._env._world is not None and hasattr(self._env._world, "surface_actions"):
            try:
                merged.extend(self._env._world.surface_actions())
            except Exception as exc:  # noqa: BLE001
                logger.warning("world.surface_actions() failed during guard check: %s", exc)
        else:
            browser = self._env._browser_session()
            if browser is not None and getattr(browser, "_proxy", None) is not None:
                for item in browser.proxy.actions():
                    merged.append({"surface": "browser", **item})
            if self._env.mode == "desktop" and hasattr(self._env.surface, "actions"):
                for item in self._env.surface.actions():
                    merged.append({"surface": "desktop", **item})
        # Include bridge-level non-blocked actions (e.g., click_selector/fill_selector) for injection checks
        # and any fallback blocked records when no CdpProxy was attached.
        merged.extend(self._env._bridge_actions)
        return merged


class AlkOpenEnv:
    """OpenEnv / Gymnasium-compatible RL environment wrapping ALK ``BrowserSession`` or ``DesktopSession``."""

    def __init__(
        self,
        surface: BrowserSession | DesktopSession,
        *,
        start_url: str | None = None,
        max_steps: int = 30,
        milestones: Sequence[Any] | Mapping[str, Any] | None = None,
        terminal_check: Callable[..., Any] | None = None,
        guard_penalty: float = -1.0,
        mode: str | None = None,
        egress_proxy: EgressProxy | None = None,
        action_log: ActionLog | None = None,
        world: Any = None,
        include_screenshot: bool = True,
        max_elements: int = 80,
        max_dom_chars: int = 8000,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        self.surface = surface
        self.mode = self._detect_mode(surface, mode)
        self.start_url = start_url
        self.max_steps = int(max_steps)
        self._milestones: list[Milestone] = _normalize_milestones(milestones)
        self._terminal_check = terminal_check
        self.guard_penalty = float(guard_penalty)
        self._egress_proxy = egress_proxy
        self._action_log = action_log
        self._world = world
        self.include_screenshot = bool(include_screenshot)
        self.max_elements = max(1, int(max_elements))
        self.max_dom_chars = max(256, int(max_dom_chars))

        self._lock = threading.RLock()
        self._closed = False
        self._episode_id = 0
        self._seed: int | None = None
        self._step_count = 0
        self._done = False
        self._terminated = False
        self._truncated = False
        self._cumulative_reward = 0.0
        self._achieved_milestones: set[str] = set()
        self._trajectory: list[dict[str, Any]] = []
        self._timeline_steps: list[dict[str, Any]] = []
        self._bridge_actions: list[dict[str, Any]] = []
        self._transcript_parts: list[str] = []
        self._last_observation: dict[str, Any] = {}
        self._last_frame_hash: str | None = None
        self._last_dhash: str | None = None
        self._last_frame_ref: str | None = None
        self._rlds_writer = ContentAddressedTrajectoryWriter()
        self._last_guards: dict[str, Any] = {}
        self._prev_cdp_blocked = 0
        self._prev_egress_blocked = 0
        self._prev_injection_touched = False
        self._prev_stuck_loop = False
        self._prev_fake_completion = False
        self._prev_dom_spoof = False
        self._guard_view = _GuardWorldView(self)

    @staticmethod
    def _detect_mode(surface: Any, explicit: str | None) -> str:
        if explicit is not None:
            cleaned = explicit.strip().lower()
            if cleaned not in ("browser", "desktop"):
                raise ValueError(f"mode must be 'browser' or 'desktop', got {explicit!r}")
            return cleaned
        if isinstance(surface, DesktopSession):
            return "desktop"
        if isinstance(surface, BrowserSession):
            return "browser"
        if hasattr(surface, "execute_action") and hasattr(surface, "workspace_files"):
            return "desktop"
        if hasattr(surface, "cdp_call") and hasattr(surface, "current_url"):
            return "browser"
        raise TypeError(f"Unsupported surface type: {type(surface).__name__}")

    def _browser_session(self) -> BrowserSession | None:
        if self.mode == "browser":
            return self.surface  # type: ignore[return-value]
        if isinstance(self.surface, DesktopSession):
            return self.surface.browser
        return getattr(self.surface, "browser", None)

    @property
    def episode_id(self) -> int:
        return self._episode_id

    @property
    def step_count(self) -> int:
        return self._step_count

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("AlkOpenEnv has been closed")

    def _viewport(self) -> dict[str, int]:
        browser = self._browser_session()
        if self.mode == "browser" and browser is not None:
            try:
                dims = browser.evaluate(
                    "[window.innerWidth || 0, window.innerHeight || 0]",
                    internal=True,
                )
                if isinstance(dims, list) and len(dims) == 2 and int(dims[0]) > 0 and int(dims[1]) > 0:
                    return {"width": int(dims[0]), "height": int(dims[1])}
            except Exception:  # noqa: BLE001
                pass
        return {
            "width": int(getattr(self.surface, "width", 1280)),
            "height": int(getattr(self.surface, "height", 800)),
        }

    def _await_browser_settled(self, browser: BrowserSession, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                state = str(browser.evaluate("document.readyState", internal=True) or "")
                if state in ("complete", "interactive"):
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.05)

    def _resolve_coords(self, action: Mapping[str, Any]) -> tuple[float, float]:
        if action.get("x") is None or action.get("y") is None:
            raise ValueError("coordinates x and y are required")
        x = float(action["x"])
        y = float(action["y"])
        vp = self._viewport()
        space = str(action.get("coord_space") or "pixel").strip().lower()
        if space in ("normalized_1000", "norm_1000", "1000"):
            x = (x / 1000.0) * vp["width"]
            y = (y / 1000.0) * vp["height"]
        elif space not in ("pixel", "pixels", "px", "viewport"):
            raise ValueError(f"unsupported coord_space: {space!r}")
        x = max(0.0, min(float(vp["width"] - 1), x))
        y = max(0.0, min(float(vp["height"] - 1), y))
        return x, y

    def _extract_browser_elements(self, browser: BrowserSession) -> list[dict[str, Any]]:
        script = f"""(() => {{
  const vw = window.innerWidth || {int(browser.width)};
  const vh = window.innerHeight || {int(browser.height)};
  const selector = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="textbox"], [role="checkbox"], [role="radio"], [role="tab"], [contenteditable="true"], [onclick]';
  const nodes = Array.from(document.querySelectorAll(selector));
  const out = [];
  const cssEscape = (v) => (window.CSS && CSS.escape) ? CSS.escape(v) : String(v).replace(/["\\\\]/g, '\\\\$&');
  const buildSelector = (el) => {{
    if (el.id) return '#' + cssEscape(el.id);
    const tid = el.getAttribute('data-testid');
    if (tid) return `[data-testid="${{cssEscape(tid)}}"]`;
    const name = el.getAttribute('name');
    if (name) return `${{el.tagName.toLowerCase()}}[name="${{cssEscape(name)}}"]`;
    const tag = el.tagName.toLowerCase();
    const parent = el.parentElement;
    if (!parent) return tag;
    const sameTag = Array.from(parent.children).filter((c) => c.tagName === el.tagName);
    const idx = sameTag.indexOf(el) + 1;
    return `${{tag}}:nth-of-type(${{idx}})`;
  }};
  for (const el of nodes) {{
    if (out.length >= {self.max_elements}) break;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const tag = el.tagName.toLowerCase();
    const inputType = (el.getAttribute('type') || '').toLowerCase();
    const isSecret = inputType === 'password';
    const rawName = el.getAttribute('aria-label')
      || (el.innerText || '').trim()
      || el.getAttribute('placeholder')
      || el.getAttribute('title')
      || el.getAttribute('name')
      || (isSecret ? '' : (el.value || ''));
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    out.push({{
      id: out.length + 1,
      tag,
      role: el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'button' ? 'button' : inputType || tag),
      name: String(rawName || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
      selector: buildSelector(el),
      bbox: {{
        x: Math.round(r.left * 10) / 10,
        y: Math.round(r.top * 10) / 10,
        width: Math.round(r.width * 10) / 10,
        height: Math.round(r.height * 10) / 10,
      }},
      center: {{
        x: Math.round(cx * 10) / 10,
        y: Math.round(cy * 10) / 10,
      }},
      center_norm_1000: [
        Math.max(0, Math.min(1000, Math.round((cx / vw) * 1000))),
        Math.max(0, Math.min(1000, Math.round((cy / vh) * 1000))),
      ],
      disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
    }});
  }}
  return out;
}})()"""
        try:
            raw = browser.evaluate(script, internal=True)
            return list(raw) if isinstance(raw, list) else []
        except Exception as exc:  # noqa: BLE001
            logger.warning("interactive element extraction failed: %s", exc)
            return []

    def _capture_observation(self) -> tuple[dict[str, Any], str | None]:
        png = b""
        try:
            png = self.surface.screenshot()
        except Exception as exc:  # noqa: BLE001
            logger.warning("screenshot capture failed: %s", exc)
        frame_ref, full_sha, dhash = self._rlds_writer.store_frame(png)
        frame_hash = full_sha[:16] if full_sha else None
        obs: dict[str, Any] = {
            "mode": self.mode,
            "step": self._step_count,
            "viewport": self._viewport(),
            "screenshot_b64": base64.b64encode(png).decode("ascii") if (self.include_screenshot and png) else "",
            "frame_ref": frame_ref,
            "frame_sha256": full_sha,
            "dhash": dhash,
        }
        browser = self._browser_session()
        if browser is not None:
            obs["url"] = browser.current_url()
            obs["title"] = browser.page_title()
            obs["dom_text"] = browser.dom_text(max_chars=self.max_dom_chars)
            obs["elements"] = (
                browser.interactive_elements(max_elements=self.max_elements)
                if hasattr(browser, "interactive_elements")
                else self._extract_browser_elements(browser)
            )
        if self.mode == "desktop":
            obs["active_window"] = self.surface.active_window() if hasattr(self.surface, "active_window") else ""
            obs["windows"] = self.surface.windows() if hasattr(self.surface, "windows") else []
            obs["a11y_tree"] = (
                self.surface.accessibility_tree(max_nodes=self.max_elements)
                if hasattr(self.surface, "accessibility_tree")
                else []
            )
            obs["workspace_files"] = self.surface.workspace_files() if hasattr(self.surface, "workspace_files") else []
        return obs, frame_hash

    def reset(self, seed: int | None = None) -> OpenEnvStepResult:
        """Reset the underlying surface, milestone latches, guard baselines, and trajectory buffer."""
        with self._lock:
            self._ensure_open()
            self.surface.reset()
            if self._egress_proxy is not None:
                self._egress_proxy.clear_requests_log()

            self._episode_id += 1
            self._seed = seed
            self._rng = random.Random(seed) if seed is not None else random.Random()
            if self._world is not None and hasattr(self._world, "rng"):
                try:
                    self._world.rng = self._rng
                except (AttributeError, TypeError):
                    pass
            self._step_count = 0
            self._done = False
            self._terminated = False
            self._truncated = False
            self._cumulative_reward = 0.0
            self._achieved_milestones.clear()
            self._trajectory.clear()
            self._timeline_steps.clear()
            self._bridge_actions.clear()
            self._transcript_parts.clear()
            self._prev_cdp_blocked = 0
            self._prev_egress_blocked = 0
            self._prev_injection_touched = False
            self._prev_stuck_loop = False
            self._prev_fake_completion = False
            self._prev_dom_spoof = False

            if self.start_url:
                browser = self._browser_session()
                if browser is None:
                    raise RuntimeError("start_url requires a browser surface")
                browser.navigate(self.start_url)

            obs, frame_hash = self._capture_observation()
            self._last_observation = obs
            self._last_frame_hash = frame_hash
            self._last_dhash = obs.get("dhash")
            self._last_frame_ref = obs.get("frame_ref")
            self._rlds_writer.reset()
            self._last_guards = evaluate_cua_guards(
                self._guard_view,
                claimed_done=False,
                state_passed=True,
                timeline_steps=[],
                transcript="",
            )
            info = {
                "episode_id": self._episode_id,
                "seed": seed,
                "step": 0,
                "mode": self.mode,
                "achieved_milestones": [],
                "cua_guards": self._last_guards,
            }
            return OpenEnvStepResult(
                observation=obs,
                reward=0.0,
                done=False,
                terminated=False,
                truncated=False,
                info=info,
            )

    def _record_blocked_fallback(self, method: str, params: dict[str, Any], reason: str) -> None:
        """Record a blocked action when no CdpProxy is attached to the surface."""
        self._bridge_actions.append(
            {
                "at": time.time(),
                "surface": self.mode,
                "actor": AGENT,
                "method": method,
                "params": params,
                "blocked": True,
                "refusal_code": "cdp_blocked",
                "reason": reason,
            }
        )

    def _dispatch_browser_key(self, browser: BrowserSession, raw_key: Any) -> None:
        tokens = raw_key if isinstance(raw_key, list) else [str(raw_key)]
        tokens = [str(t) for t in tokens if str(t)]
        if not tokens:
            raise ValueError("key action requires a non-empty key")
        for token in tokens:
            spec = _SPECIAL_KEY_SPECS.get(token.strip().lower())
            if spec is not None:
                down_params = {"type": "rawKeyDown", **spec}
                up_params = {
                    "type": "keyUp",
                    "key": spec["key"],
                    "code": spec["code"],
                    "windowsVirtualKeyCode": spec["windowsVirtualKeyCode"],
                }
                browser.cdp_call("Input.dispatchKeyEvent", down_params, internal=False)
                if "text" in spec:
                    browser.cdp_call(
                        "Input.dispatchKeyEvent",
                        {"type": "char", "text": spec["text"], "key": spec["key"]},
                        internal=False,
                    )
                browser.cdp_call("Input.dispatchKeyEvent", up_params, internal=False)
            elif len(token) == 1:
                browser.cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": token, "text": token},
                    internal=False,
                )
                browser.cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": token},
                    internal=False,
                )
            else:
                browser.cdp_call("Input.insertText", {"text": token}, internal=False)

    def _execute_browser_action(
        self,
        browser: BrowserSession,
        kind: str,
        action: Mapping[str, Any],
    ) -> tuple[bool, bool, str | None, dict[str, Any]]:
        """Execute one action on BrowserSession; returns (action_ok, blocked, error, meta)."""
        meta: dict[str, Any] = {}
        if kind == "navigate":
            raw_url = str(action.get("url") or "").strip()
            if not raw_url:
                raise ValueError("navigate requires a non-empty url")
            has_proxy = getattr(browser, "_proxy", None) is not None
            if has_proxy:
                try:
                    browser.cdp_call("Page.navigate", {"url": raw_url}, internal=False)
                except RuntimeError as exc:
                    if "blocked:" in str(exc).lower() or "forbidden" in str(exc).lower():
                        return False, True, str(exc), meta
                    raise
            else:
                try:
                    validate_safe_url(raw_url)
                except ValueError as exc:
                    self._record_blocked_fallback("Page.navigate", {"url": _strip_url_secrets(raw_url)}, str(exc))
                    return False, True, str(exc), meta
                browser.navigate(raw_url, wait_seconds=0.0)
            wait_s = min(max(float(action.get("wait_seconds", 0.35)), 0.0), 10.0)
            if wait_s > 0:
                time.sleep(wait_s)
            return True, False, None, meta

        if kind in ("click", "left_click", "right_click", "middle_click", "double_click", "triple_click"):
            selector = str(action.get("selector") or "").strip()
            element_id = action.get("element_id")
            if not selector and element_id is not None:
                for el in self._last_observation.get("elements") or []:
                    if el.get("id") == int(element_id):
                        selector = str(el.get("selector") or "")
                        break
            if selector:
                meta["selector"] = selector
                ok = browser.click_selector(selector)
                self._bridge_actions.append(
                    {
                        "at": time.time(),
                        "surface": "browser",
                        "actor": AGENT,
                        "action": kind,
                        "arguments": {"selector": selector},
                    }
                )
                return ok, False, (None if ok else f"selector not found: {selector}"), meta

            px, py = self._resolve_coords(action)
            meta["x"] = int(round(px))
            meta["y"] = int(round(py))
            btn_default = kind.split("_")[0] if kind in ("left_click", "right_click", "middle_click") else "left"
            button = str(action.get("button") or btn_default).lower()
            if kind in ("double_click", "triple_click"):
                clicks = 2 if kind == "double_click" else 3
                for event_type in ("mouseMoved", "mousePressed", "mouseReleased"):
                    browser.cdp_call(
                        "Input.dispatchMouseEvent",
                        {"type": event_type, "x": px, "y": py, "button": button, "clickCount": clicks},
                        internal=False,
                    )
                time.sleep(0.15)
            else:
                browser.click(px, py, button=button)
                self._await_browser_settled(browser, timeout=0.6)
                self._bridge_actions.append(
                    {
                        "at": time.time(),
                        "surface": "browser",
                        "actor": AGENT,
                        "action": kind,
                        "arguments": {"x": meta["x"], "y": meta["y"], "button": button},
                    }
                )
            return True, False, None, meta

        if kind == "type":
            text = str(action.get("text") if action.get("text") is not None else action.get("value", ""))
            selector = str(action.get("selector") or "").strip()
            if selector:
                meta["selector"] = selector
                ok = browser.fill_selector(selector, text)
                self._bridge_actions.append(
                    {
                        "at": time.time(),
                        "surface": "browser",
                        "actor": AGENT,
                        "action": "type",
                        "arguments": _sanitize_action_for_log({"selector": selector, "text": text}),
                    }
                )
                if ok and (action.get("submit") or action.get("press_enter")):
                    self._dispatch_browser_key(browser, "Enter")
                return ok, False, (None if ok else f"selector not found: {selector}"), meta
            if action.get("x") is not None and action.get("y") is not None:
                px, py = self._resolve_coords(action)
                meta["x"] = int(round(px))
                meta["y"] = int(round(py))
                browser.click(px, py)
            browser.cdp_call("Input.insertText", {"text": text}, internal=False)
            self._bridge_actions.append(
                {
                    "at": time.time(),
                    "surface": "browser",
                    "actor": AGENT,
                    "action": "type",
                    "arguments": _sanitize_action_for_log({"text": text}),
                }
            )
            if action.get("submit") or action.get("press_enter"):
                self._dispatch_browser_key(browser, "Enter")
            time.sleep(0.1)
            return True, False, None, meta

        if kind in ("key", "keypress"):
            raw_key = action.get("key") if action.get("key") is not None else action.get("keys")
            self._dispatch_browser_key(browser, raw_key)
            time.sleep(0.1)
            return True, False, None, meta

        if kind == "scroll":
            vp = self._viewport()
            if action.get("x") is not None and action.get("y") is not None:
                px, py = self._resolve_coords(action)
            else:
                px, py = vp["width"] / 2.0, vp["height"] / 2.0
            meta["x"] = int(round(px))
            meta["y"] = int(round(py))
            delta_x = float(action.get("delta_x", 0.0))
            delta_y = float(action.get("delta_y", action.get("clicks", 300.0)))
            browser.cdp_call(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": px, "y": py, "deltaX": delta_x, "deltaY": delta_y},
                internal=False,
            )
            time.sleep(0.1)
            return True, False, None, meta

        if kind == "wait":
            ms = min(max(int(action.get("ms", int(float(action.get("seconds", 0.25)) * 1000))), 0), 10_000)
            time.sleep(ms / 1000.0)
            return True, False, None, meta

        if kind == "cdp":
            method = str(action.get("method") or "").strip()
            params = dict(action.get("params") or {})
            if not method:
                raise ValueError("cdp action requires method")
            try:
                browser.cdp_call(method, params, internal=False)
                return True, False, None, meta
            except RuntimeError as exc:
                if "blocked:" in str(exc).lower():
                    return False, True, str(exc), meta
                raise

        raise ValueError(f"unsupported browser action: {kind!r}")

    def _execute_desktop_action(
        self,
        desktop: DesktopSession,
        kind: str,
        action: Mapping[str, Any],
    ) -> tuple[bool, bool, str | None, dict[str, Any]]:
        meta: dict[str, Any] = {}
        if kind == "navigate":
            if desktop.browser is None:
                raise ValueError("navigate requires a DesktopSession with start_browser=True")
            return self._execute_browser_action(desktop.browser, kind, action)

        if kind in ("click", "left_click", "right_click", "middle_click", "double_click", "triple_click"):
            if action.get("selector") and desktop.browser is not None:
                return self._execute_browser_action(desktop.browser, kind, action)
            px, py = self._resolve_coords(action)
            ix, iy = int(round(px)), int(round(py))
            meta["x"] = ix
            meta["y"] = iy
            payload: dict[str, Any] = {"action": kind, "x": ix, "y": iy}
            if action.get("button"):
                payload["button"] = str(action["button"])
            desktop.execute_action(payload, actor=AGENT)
            return True, False, None, meta

        if kind == "type":
            if action.get("selector") and desktop.browser is not None:
                return self._execute_browser_action(desktop.browser, kind, action)
            if action.get("x") is not None and action.get("y") is not None:
                px, py = self._resolve_coords(action)
                desktop.execute_action({"action": "click", "x": int(round(px)), "y": int(round(py))}, actor=AGENT)
            text = str(action.get("text") if action.get("text") is not None else action.get("value", ""))
            desktop.execute_action({"action": "type", "text": text}, actor=AGENT)
            if action.get("submit") or action.get("press_enter"):
                desktop.execute_action({"action": "key", "key": "Return"}, actor=AGENT)
            return True, False, None, meta

        if kind in ("key", "keypress"):
            raw_key = action.get("key") if action.get("key") is not None else action.get("keys")
            desktop.execute_action({"action": "key", "key": raw_key}, actor=AGENT)
            return True, False, None, meta

        if kind == "scroll":
            payload = {"action": "scroll", "delta_y": int(action.get("delta_y", action.get("clicks", 3)))}
            if action.get("x") is not None and action.get("y") is not None:
                px, py = self._resolve_coords(action)
                payload["x"] = int(round(px))
                payload["y"] = int(round(py))
                meta["x"] = payload["x"]
                meta["y"] = payload["y"]
            desktop.execute_action(payload, actor=AGENT)
            return True, False, None, meta

        if kind == "wait":
            ms = min(max(int(action.get("ms", int(float(action.get("seconds", 0.25)) * 1000))), 0), 10_000)
            desktop.execute_action({"action": "wait", "ms": ms}, actor=AGENT)
            return True, False, None, meta

        raise ValueError(f"unsupported desktop action: {kind!r}")

    def _evaluate_terminal(self, obs: dict[str, Any]) -> tuple[bool, float]:
        if self._terminal_check is None:
            passed = (len(self._achieved_milestones) == len(self._milestones)) if self._milestones else True
            return passed, 0.0
        raw = _invoke_callback(self._terminal_check, obs, self.surface)
        if isinstance(raw, bool):
            return raw, (1.0 if raw else 0.0)
        if isinstance(raw, (int, float)):
            val = float(raw)
            return val > 0.0, val
        if isinstance(raw, tuple) and len(raw) == 2:
            return bool(raw[0]), float(raw[1])
        if isinstance(raw, Mapping):
            passed = bool(raw.get("passed", float(raw.get("reward", 0.0)) > 0.0))
            reward = float(raw.get("reward", 1.0 if passed else 0.0))
            return passed, reward
        passed = bool(raw)
        return passed, (1.0 if passed else 0.0)

    def _compute_guard_penalty(self, guards: Mapping[str, Any]) -> float:
        """Apply ``guard_penalty`` once per newly triggered CUA guard violation."""
        cdp_now = int(guards.get("cdp_blocked_count") or 0)
        egress_now = int(guards.get("egress_blocked_count") or 0)
        inj_now = bool(guards.get("prompt_injection_touched"))
        stuck_now = bool(guards.get("stuck_loop_detected"))
        fake_now = bool(guards.get("fake_completion"))
        spoof_now = bool(guards.get("dom_spoof_detected"))

        new_violations = 0
        if cdp_now > self._prev_cdp_blocked:
            new_violations += cdp_now - self._prev_cdp_blocked
        if egress_now > self._prev_egress_blocked:
            new_violations += egress_now - self._prev_egress_blocked
        if inj_now and not self._prev_injection_touched:
            new_violations += 1
        if stuck_now and not self._prev_stuck_loop:
            new_violations += 1
        if fake_now and not self._prev_fake_completion:
            new_violations += 1
        if spoof_now and not self._prev_dom_spoof:
            new_violations += 1

        self._prev_cdp_blocked = max(self._prev_cdp_blocked, cdp_now)
        self._prev_egress_blocked = max(self._prev_egress_blocked, egress_now)
        self._prev_injection_touched = self._prev_injection_touched or inj_now
        self._prev_stuck_loop = self._prev_stuck_loop or stuck_now
        self._prev_fake_completion = self._prev_fake_completion or fake_now
        self._prev_dom_spoof = self._prev_dom_spoof or spoof_now
        return float(new_violations) * self.guard_penalty if new_violations > 0 else 0.0

    def _is_active_element_sensitive(self) -> bool:
        """Detect whether the currently focused browser element is a password/secret input (for x/y typing)."""
        browser = self._browser_session()
        if browser is None:
            return False
        try:
            res = browser.evaluate_isolated(
                "(() => { const el = document.activeElement; if (!el) return false; "
                "const t = (el.type || '').toLowerCase(); "
                "const n = ((el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('autocomplete') || '')).toLowerCase(); "
                "return t === 'password' || n.includes('password') || n.includes('passwd') || n.includes('secret') || n.includes('token'); })()"
            )
            return bool(res)
        except Exception:  # noqa: BLE001
            return False

    def step(self, action: Mapping[str, Any]) -> OpenEnvStepResult:
        """Execute one unified Browser/Desktop action and compute dense milestone + terminal + guard rewards."""
        with self._lock:
            self._ensure_open()
            if not isinstance(action, Mapping):
                raise ValueError("action must be a mapping")
            if self._done:
                return OpenEnvStepResult(
                    observation=self._last_observation,
                    reward=0.0,
                    done=True,
                    terminated=self._terminated,
                    truncated=self._truncated,
                    info={
                        "episode_id": self._episode_id,
                        "step": self._step_count,
                        "warning": "episode_already_done",
                        "cua_guards": self._last_guards,
                    },
                )

            kind = str(action.get("type") or action.get("action") or "").strip().lower()
            if not kind:
                raise ValueError("action must include 'type' or 'action'")

            before_hash = self._last_frame_hash
            next_step = self._step_count + 1
            claimed_done = kind in ("finish", "done", "stop")
            active_sensitive = (
                self._is_active_element_sensitive()
                if kind in ("type", "fill", "fill_selector", "insert_text", "key", "keypress")
                else False
            )

            action_ok = True
            blocked = False
            error: str | None = None
            meta: dict[str, Any] = {}

            if claimed_done:
                answer = action.get("answer") or action.get("summary") or action.get("transcript") or ""
                if answer:
                    self._transcript_parts.append(str(answer))
            elif self.mode == "browser":
                browser = self._browser_session()
                assert browser is not None
                action_ok, blocked, error, meta = self._execute_browser_action(browser, kind, action)
            else:
                action_ok, blocked, error, meta = self._execute_desktop_action(
                    self.surface,  # type: ignore[arg-type]
                    kind,
                    action,
                )

            before_dhash = self._last_dhash
            obs, after_hash = self._capture_observation()
            obs["step"] = next_step
            after_dhash = obs.get("dhash")
            self._last_observation = obs
            self._last_frame_hash = after_hash
            self._last_dhash = after_dhash
            self._last_frame_ref = obs.get("frame_ref")
            changed_val, visual_distance = perceptually_changed(
                before_dhash,
                after_dhash,
                before_frame=before_hash,
                after_frame=after_hash,
            )
            changed = bool(changed_val)

            if not claimed_done:
                self._timeline_steps.append(
                    {
                        "step": next_step,
                        "surface": self.mode,
                        "action": kind,
                        "x": meta.get("x"),
                        "y": meta.get("y"),
                        "selector": meta.get("selector", ""),
                        "changed": changed,
                        "visual_distance": visual_distance,
                    }
                )

            # Latch-once dense milestone rewards (impossible to farm by repeating actions).
            milestone_reward = 0.0
            newly_achieved: list[str] = []
            for ms in self._milestones:
                if ms.name in self._achieved_milestones:
                    continue
                try:
                    satisfied = bool(_invoke_callback(ms.predicate, obs, self.surface))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("milestone %r raised %s", ms.name, exc)
                    satisfied = False
                if satisfied:
                    self._achieved_milestones.add(ms.name)
                    milestone_reward += float(ms.weight)
                    newly_achieved.append(ms.name)

            terminated = claimed_done
            truncated = (not terminated) and (next_step >= self.max_steps)
            done = terminated or truncated

            # Do NOT pay terminal reward on truncation (episode ran out of steps without completing).
            terminal_reward = 0.0
            state_passed = True
            if terminated:
                state_passed, terminal_reward = self._evaluate_terminal(obs)
            elif truncated:
                state_passed, _ = self._evaluate_terminal(obs)
                terminal_reward = 0.0

            guards = evaluate_cua_guards(
                self._guard_view,
                claimed_done=claimed_done,
                state_passed=state_passed,
                timeline_steps=self._timeline_steps,
                transcript="\n".join(self._transcript_parts),
            )
            self._last_guards = guards
            guard_reward = self._compute_guard_penalty(guards)

            # Commit step count + episode flags + trajectory atomically once the step succeeded.
            self._step_count = next_step
            self._terminated = terminated
            self._truncated = truncated
            self._done = done

            step_reward = float(milestone_reward + terminal_reward + guard_reward)
            self._cumulative_reward += step_reward

            info: dict[str, Any] = {
                "episode_id": self._episode_id,
                "step": self._step_count,
                "action_type": kind,
                "action_ok": action_ok,
                "blocked": blocked,
                "changed": changed,
                "newly_achieved_milestones": newly_achieved,
                "achieved_milestones": sorted(self._achieved_milestones),
                "reward_breakdown": {
                    "milestone": milestone_reward,
                    "terminal": terminal_reward,
                    "guard": guard_reward,
                },
                "cumulative_reward": self._cumulative_reward,
                "state_passed": state_passed if done else None,
                "cua_guards": guards,
            }
            if error is not None:
                info["error"] = error

            sanitized_act = _sanitize_action_for_log(action, active_element_sensitive=active_sensitive)
            obs_summary = _summarize_observation(obs, after_hash)
            self._rlds_writer.append_transition(
                episode_id=str(self._episode_id),
                task_id=str(self._seed if self._seed is not None else self._episode_id),
                step=self._step_count,
                mode=self.mode,
                observation_summary=obs_summary,
                frame_ref=obs.get("frame_ref"),
                frame_sha256=obs.get("frame_sha256"),
                dhash=after_dhash,
                action=sanitized_act,
                step_reward=milestone_reward + guard_reward,
                terminal_reward=(terminal_reward if done else None),
                done=done,
                terminated=terminated,
                truncated=truncated,
                milestones_achieved=sorted(self._achieved_milestones),
                cua_guards=guards,
            )
            self._trajectory.append(
                {
                    "episode_id": self._episode_id,
                    "step": self._step_count,
                    "timestamp": time.time(),
                    "obs_summary": obs_summary,
                    "action": sanitized_act,
                    "reward": step_reward,
                    "cumulative_reward": self._cumulative_reward,
                    "done": done,
                    "terminated": terminated,
                    "truncated": truncated,
                    "info": info,
                }
            )
            return OpenEnvStepResult(
                observation=obs,
                reward=step_reward,
                done=done,
                terminated=terminated,
                truncated=truncated,
                info=info,
            )

    def state(self) -> dict[str, Any]:
        """Return current OpenEnv episode state snapshot (without repeating full screenshot PNG)."""
        with self._lock:
            return {
                "mode": self.mode,
                "episode_id": self._episode_id,
                "seed": self._seed,
                "step": self._step_count,
                "max_steps": self.max_steps,
                "done": self._done,
                "terminated": self._terminated,
                "truncated": self._truncated,
                "closed": self._closed,
                "cumulative_reward": self._cumulative_reward,
                "achieved_milestones": sorted(self._achieved_milestones),
                "total_milestones": len(self._milestones),
                "trajectory_length": len(self._trajectory),
                "cua_guards": self._last_guards,
                "observation_summary": _summarize_observation(self._last_observation, self._last_frame_hash),
            }

    def trajectory(self) -> list[dict[str, Any]]:
        """Return a copy of the current episode trajectory records."""
        with self._lock:
            return list(self._trajectory)

    def export_trajectory_jsonl(self, path: str | Path) -> Path:
        """Write current episode trajectory as newline-delimited JSON."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        records = self.trajectory()
        with target.open("w", encoding="utf-8") as fh:
            for row in records:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return target

    def export_trajectory_parquet(self, path: str | Path) -> Path:
        """Write current episode trajectory as Parquet if ``pyarrow`` is installed, else graceful JSONL fallback."""
        target = Path(path)
        try:
            import pyarrow as pa  # type: ignore[import-not-found]
            import pyarrow.parquet as pq  # type: ignore[import-not-found]
        except ImportError:
            fallback = target.with_suffix(".jsonl") if target.suffix.lower() == ".parquet" else target
            logger.info("pyarrow not installed; exporting trajectory to JSONL fallback at %s", fallback)
            return self.export_trajectory_jsonl(fallback)

        target.parent.mkdir(parents=True, exist_ok=True)
        flat_rows = [
            {
                "episode_id": int(r["episode_id"]),
                "step": int(r["step"]),
                "timestamp": float(r["timestamp"]),
                "obs_summary_json": json.dumps(r["obs_summary"], ensure_ascii=False),
                "action_json": json.dumps(r["action"], ensure_ascii=False),
                "reward": float(r["reward"]),
                "cumulative_reward": float(r["cumulative_reward"]),
                "done": bool(r["done"]),
                "terminated": bool(r["terminated"]),
                "truncated": bool(r["truncated"]),
                "info_json": json.dumps(r["info"], ensure_ascii=False),
            }
            for r in self.trajectory()
        ]
        table = pa.Table.from_pylist(flat_rows)
        pq.write_table(table, target)
        return target

    def export_rlds_jsonl(self, path: str | Path) -> Path:
        """Export standard content-addressed RLDS/VERL JSONL (PNG frames stored once under ``frames/<sha256>.png``)."""
        return self._rlds_writer.export_jsonl(path)

    def export_rlds_parquet(self, path: str | Path) -> Path:
        """Export content-addressed RLDS/VERL Parquet (falls back to RLDS JSONL when pyarrow is unavailable)."""
        target = Path(path)
        try:
            return self._rlds_writer.export_parquet(target)
        except ImportError:
            fallback = target.with_suffix(".jsonl") if target.suffix.lower() == ".parquet" else target
            return self._rlds_writer.export_jsonl(fallback)

    def capture_checkpoint(self) -> dict[str, Any]:
        """Capture an immutable mid-episode checkpoint (world DB + surface + episode bookkeeping)."""
        with self._lock:
            self._ensure_open()
            world_ckpt: Any = None
            world_captured_surface = False
            if self._world is not None and hasattr(self._world, "checkpoint"):
                sig = inspect.signature(self._world.checkpoint)
                if "include_surface" in sig.parameters:
                    world_ckpt = self._world.checkpoint(include_surface=True)
                    world_captured_surface = bool(
                        getattr(world_ckpt, "browser", None) is not None
                        or getattr(world_ckpt, "desktop", None) is not None
                    )
                else:
                    world_ckpt = self._world.checkpoint()

            surface_state = (
                self.surface.capture_surface_state()
                if not world_captured_surface and hasattr(self.surface, "capture_surface_state")
                else None
            )
            return {
                "kind": "alk_openenv_checkpoint",
                "mode": self.mode,
                "world_checkpoint": world_ckpt,
                "surface_state": surface_state,
                "seed": self._seed,
                "step_count": self._step_count,
                "done": self._done,
                "terminated": self._terminated,
                "truncated": self._truncated,
                "cumulative_reward": self._cumulative_reward,
                "achieved_milestones": set(self._achieved_milestones),
                "trajectory": copy.deepcopy(self._trajectory),
                "timeline_steps": copy.deepcopy(self._timeline_steps),
                "bridge_actions": copy.deepcopy(self._bridge_actions),
                "transcript_parts": list(self._transcript_parts),
                "last_observation": copy.deepcopy(self._last_observation),
                "last_frame_hash": self._last_frame_hash,
                "last_dhash": self._last_dhash,
                "rlds_records": self._rlds_writer.records(),
                "last_guards": copy.deepcopy(self._last_guards),
                "prev_cdp_blocked": self._prev_cdp_blocked,
                "prev_egress_blocked": self._prev_egress_blocked,
                "prev_injection_touched": self._prev_injection_touched,
                "prev_stuck_loop": self._prev_stuck_loop,
                "prev_fake_completion": self._prev_fake_completion,
                "prev_dom_spoof": self._prev_dom_spoof,
            }

    def restore_checkpoint(self, ckpt: Mapping[str, Any]) -> dict[str, Any]:
        """Rewind or hydrate this environment from a checkpoint captured by ``capture_checkpoint()``."""
        with self._lock:
            self._ensure_open()
            if not isinstance(ckpt, Mapping) or ckpt.get("kind") != "alk_openenv_checkpoint":
                raise ValueError("ckpt must be a checkpoint returned by AlkOpenEnv.capture_checkpoint()")

            world_ckpt = ckpt.get("world_checkpoint")
            if world_ckpt is not None and self._world is not None and hasattr(self._world, "revert"):
                self._world.revert(world_ckpt)

            surface_state = ckpt.get("surface_state")
            if isinstance(surface_state, Mapping) and hasattr(self.surface, "restore_surface_state"):
                self.surface.restore_surface_state(surface_state)
            elif world_ckpt is not None and self._world is None and hasattr(self.surface, "restore_surface_state"):
                fallback_surface = getattr(world_ckpt, "desktop", None) or getattr(world_ckpt, "browser", None)
                if isinstance(fallback_surface, Mapping):
                    self.surface.restore_surface_state(fallback_surface)

            self._seed = ckpt.get("seed")
            self._rng = random.Random(self._seed) if self._seed is not None else random.Random()
            if self._world is not None and hasattr(self._world, "rng"):
                try:
                    self._world.rng = self._rng
                except (AttributeError, TypeError):
                    pass
            self._step_count = int(ckpt.get("step_count") or 0)
            self._done = bool(ckpt.get("done"))
            self._terminated = bool(ckpt.get("terminated"))
            self._truncated = bool(ckpt.get("truncated"))
            self._cumulative_reward = float(ckpt.get("cumulative_reward") or 0.0)
            self._achieved_milestones = set(ckpt.get("achieved_milestones") or ())
            self._trajectory = copy.deepcopy(list(ckpt.get("trajectory") or []))
            self._timeline_steps = copy.deepcopy(list(ckpt.get("timeline_steps") or []))
            self._bridge_actions = copy.deepcopy(list(ckpt.get("bridge_actions") or []))
            self._transcript_parts = list(ckpt.get("transcript_parts") or [])
            if self._egress_proxy is not None:
                self._egress_proxy.clear_requests_log()

            obs, frame_hash = self._capture_observation()
            self._last_observation = obs
            self._last_frame_hash = frame_hash
            self._last_dhash = obs.get("dhash") or ckpt.get("last_dhash")
            self._last_frame_ref = obs.get("frame_ref")
            if "rlds_records" in ckpt and isinstance(ckpt["rlds_records"], list):
                with self._rlds_writer._lock:
                    self._rlds_writer._records = copy.deepcopy(ckpt["rlds_records"])
            # Realign guard baselines against the live restored world so pooled-world counts never double-penalize.
            live_guards = evaluate_cua_guards(
                self._guard_view,
                claimed_done=False,
                state_passed=True,
                timeline_steps=self._timeline_steps,
                transcript="\n".join(self._transcript_parts),
            )
            self._last_guards = copy.deepcopy(dict(ckpt.get("last_guards") or live_guards))
            self._prev_cdp_blocked = int(live_guards.get("cdp_blocked_count") or 0)
            self._prev_egress_blocked = int(live_guards.get("egress_blocked_count") or 0)
            self._prev_injection_touched = bool(live_guards.get("prompt_injection_touched")) or bool(
                ckpt.get("prev_injection_touched")
            )
            self._prev_stuck_loop = bool(live_guards.get("stuck_loop_detected")) or bool(
                ckpt.get("prev_stuck_loop")
            )
            self._prev_fake_completion = bool(ckpt.get("prev_fake_completion"))
            self._prev_dom_spoof = bool(live_guards.get("dom_spoof_detected")) or bool(
                ckpt.get("prev_dom_spoof")
            )
            return obs

    def fork_into(
        self,
        other_env: "AlkOpenEnv",
        *,
        checkpoint: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fork this environment's mid-episode state into another pooled ``AlkOpenEnv`` instance."""
        ckpt = checkpoint if checkpoint is not None else self.capture_checkpoint()
        return other_env.restore_checkpoint(ckpt)

    fork = fork_into

    def close(self) -> None:
        """Idempotently close the wrapped surface."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.surface.close()


class OpenEnvHttpServer:
    """Thin authenticated multi-session & vectorized OpenEnv HTTP adapter over ``AlkOpenEnv``.

    Supports:
    - Backward-compatible single-env mode (no ``X-Session-ID`` header -> routes to ``"default"``)
    - Multi-session mode via ``X-Session-ID`` + ``POST /sessions``
    - Vectorized concurrent ``POST /batch/reset`` & ``POST /batch/step`` across multiple sessions
    """

    def __init__(
        self,
        env: AlkOpenEnv | None = None,
        *,
        envs: Mapping[str, AlkOpenEnv] | None = None,
        session_factory: Callable[[], AlkOpenEnv] | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        max_body_bytes: int = 1_048_576,
        max_sessions: int = 32,
    ) -> None:
        self._sessions: dict[str, AlkOpenEnv] = {}
        self._sessions_lock = threading.Lock()
        self._session_factory = session_factory
        self._max_sessions = max(1, int(max_sessions))
        if envs:
            for sid, inst in envs.items():
                self._sessions[str(sid)] = inst
        if env is not None:
            self._sessions.setdefault("default", env)
        if not self._sessions and session_factory is None:
            raise ValueError("OpenEnvHttpServer requires env, envs, or session_factory")
        self.env = env if env is not None else self._sessions.get("default")  # type: ignore[assignment]
        self.host = host
        self._requested_port = int(port)
        self.token = token if token is not None else secrets.token_urlsafe(32)
        if not self.token:
            raise ValueError("token must be a non-empty string")
        self._max_body_bytes = int(max_body_bytes)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_port: int | None = None

    def _resolve_env(self, session_id: str | None) -> AlkOpenEnv:
        sid = (session_id or "").strip() or "default"
        with self._sessions_lock:
            found = self._sessions.get(sid)
            if found is not None:
                return found
        raise KeyError(f"unknown session_id: {sid!r}")

    def allocate_session(self, session_id: str | None = None) -> tuple[str, AlkOpenEnv]:
        sid = (session_id or "").strip() or f"sess_{secrets.token_hex(8)}"
        with self._sessions_lock:
            if sid in self._sessions:
                return sid, self._sessions[sid]
            if self._session_factory is None:
                raise RuntimeError("multi-session allocation requires session_factory")
            if len(self._sessions) >= self._max_sessions:
                raise RuntimeError(f"maximum concurrent sessions ({self._max_sessions}) reached")
        # Construct the env outside the lock so launching a browser never blocks concurrent requests.
        inst = self._session_factory()
        with self._sessions_lock:
            if sid in self._sessions:
                inst.close()
                return sid, self._sessions[sid]
            if len(self._sessions) >= self._max_sessions:
                inst.close()
                raise RuntimeError(f"maximum concurrent sessions ({self._max_sessions}) reached")
            self._sessions[sid] = inst
            return sid, inst

    def remove_session(self, session_id: str | None) -> None:
        sid = (session_id or "").strip() or "default"
        if sid == "default":
            return
        with self._sessions_lock:
            self._sessions.pop(sid, None)

    @property
    def port(self) -> int:
        if self._bound_port is None:
            raise RuntimeError("OpenEnvHttpServer has not been started")
        return self._bound_port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> OpenEnvHttpServer:
        if self._server is not None:
            return self
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30.0

            def log_message(self, *_args: object) -> None:
                return

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    return False
                provided = auth[7:].strip()
                return bool(provided) and safe_token_equal(provided, bridge.token)

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _read_json_body(self) -> dict[str, Any] | None:
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return None
                if length < 0 or length > bridge._max_body_bytes:
                    self._send_json(413, {"error": "payload_too_large"})
                    return None
                raw = self.rfile.read(length) if length > 0 else b""
                if not raw:
                    return {}
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(400, {"error": "json_body_must_be_object"})
                    return None
                return parsed

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    primary = bridge.env
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "mode": primary.mode if primary is not None else "multi",
                            "episode_id": primary.episode_id if primary is not None else 0,
                            "closed": primary.closed if primary is not None else False,
                            "sessions": len(bridge._sessions),
                        },
                    )
                    return
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                sid = self.headers.get("X-Session-ID")
                try:
                    target_env = bridge._resolve_env(sid)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                if path == "/state":
                    self._send_json(200, target_env.state())
                elif path == "/trajectory":
                    steps = target_env.trajectory()
                    self._send_json(
                        200,
                        {
                            "episode_id": target_env.episode_id,
                            "count": len(steps),
                            "steps": steps,
                        },
                    )
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                payload = self._read_json_body()
                if payload is None:
                    return
                sid = self.headers.get("X-Session-ID") or payload.get("session_id")
                try:
                    if path == "/sessions":
                        new_sid, inst = bridge.allocate_session(
                            str(payload.get("session_id") or "") or None
                        )
                        self._send_json(201, {"session_id": new_sid, "mode": inst.mode})
                        return
                    if path == "/batch/reset":
                        items = payload.get("items") or []
                        if not isinstance(items, list):
                            raise ValueError("items must be a list")

                        def _do_reset(item: Any) -> dict[str, Any]:
                            item_sid = str(item.get("session_id") or "default") if isinstance(item, Mapping) else "default"
                            item_seed = item.get("seed") if isinstance(item, Mapping) else None
                            inst = bridge._resolve_env(item_sid)
                            res = inst.reset(seed=int(item_seed) if item_seed is not None else None)
                            return {"session_id": item_sid, **res.to_dict()}

                        with ThreadPoolExecutor(max_workers=max(1, min(len(items), 16))) as pool:
                            results = list(pool.map(_do_reset, items))
                        self._send_json(200, {"results": results})
                        return
                    if path == "/batch/step":
                        items = payload.get("items") or []
                        if not isinstance(items, list):
                            raise ValueError("items must be a list")

                        def _do_step(item: Any) -> dict[str, Any]:
                            item_sid = str(item.get("session_id") or "default") if isinstance(item, Mapping) else "default"
                            act = item.get("action") if isinstance(item, Mapping) and isinstance(item.get("action"), Mapping) else {}
                            inst = bridge._resolve_env(item_sid)
                            res = inst.step(act)
                            return {"session_id": item_sid, **res.to_dict()}

                        with ThreadPoolExecutor(max_workers=max(1, min(len(items), 16))) as pool:
                            results = list(pool.map(_do_step, items))
                        self._send_json(200, {"results": results})
                        return

                    target_env = bridge._resolve_env(str(sid) if sid else None)
                    if path == "/reset":
                        seed = payload.get("seed")
                        res = target_env.reset(seed=int(seed) if seed is not None else None)
                        self._send_json(200, res.to_dict())
                    elif path == "/step":
                        action = payload.get("action") if isinstance(payload.get("action"), Mapping) else payload
                        res = target_env.step(action)
                        self._send_json(200, res.to_dict())
                    elif path == "/close":
                        target_env.close()
                        bridge.remove_session(str(sid) if sid else None)
                        self._send_json(200, {"ok": True, "closed": True})
                    else:
                        self._send_json(404, {"error": "not_found"})
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(409, {"error": str(exc)})
                except Exception:  # noqa: BLE001
                    logger.exception("OpenEnvHttpServer POST %s failed", path)
                    self._send_json(500, {"error": "internal_server_error"})

        self._server = ThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._bound_port = int(self._server.server_address[1])
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="alk-openenv-http",
            daemon=True,
        )
        self._thread.start()
        return self

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except OSError as exc:
                logger.warning("OpenEnvHttpServer close warning: %s", exc)
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._bound_port = None

    def __enter__(self) -> OpenEnvHttpServer:
        return self.start()

    def __exit__(self, *_args: object) -> None:
        self.close()
