"""Unified Browser & Desktop CUA RL lanes for ``sandbox_server.py`` ``/rl/serve`` + ``ors_routes.py``.

Bridges ALK's real ``BrowserSession`` / ``DesktopSession`` surfaces directly into the Open Reward
Standard (ORS) ``Releases`` + ``Episode`` protocol so RL trainers (VERL, OpenRLHF, TRL, OpenEnv)
drive Browser & Desktop CUA environments over the exact same authenticated ``/rl/serve`` and
``ors_routes.py`` surface as chat/tool RL environments:

* **Multimodal observations:** ``/prompt`` and ``/call`` emit ORS image blocks (base64 PNG) plus
  structured DOM / interactive-elements / AT-SPI accessibility tree text blocks.
* **Dense milestone rewards:** Declarative ``SurfaceTask.milestones`` or Python callbacks latch at
  most once per episode and return per-step ``reward`` right on ``/{env}/call`` SSE responses.
* **CoW checkpoints & multi-origin BrowserContext forks:** ``/{env}/checkpoint`` and ``/{env}/fork``
  snapshot DB state (Postgres CoW template DB when available, else store snapshot) + full
  multi-origin browser/desktop surface state and rewind/fork into a fresh isolated context.
* **Content-addressed RLDS / VERL export:** Deduplicates screenshots into ``frames/<sha256>.png``
  and exports standard JSONL / Parquet transitions with ``frame_ref``, ``frame_sha256``, ``dhash``,
  ``action``, ``step_reward``, ``terminal_reward``, ``milestones_achieved``, and ``cua_guards``.
* **Shared terminal grading:** Grades through ``evaluate_cua_guards``, ``evaluate_surface_verifiers``,
  scenario ``checks.run_check``, and ``terminal_verdict.decide`` so RL rewards match hosted verdicts.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import queue
import random
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .browser_door import BrowserSession, _strip_url_secrets, validate_safe_url
from .desktop_door import DesktopSession
from .episode_driver import (
    EndReason,
    EpisodeClosed,
    PrivateEvidence,
    PublicObservation,
    PublicResult,
    PublicTool,
    StepReceipt,
    ToolNotPermitted,
    argument_problem,
)
from .hosted_scheduler import SubGoalResult, apply_surface_task_setup
from .ors_adapter import OrsError, Split, SplitType
from .run.grade import evaluate_cua_guards, evaluate_surface_verifiers
from .terminal_verdict import Decision, Status, decide, reward_for
from .visual_evidence import compute_dhash, perceptually_changed
from .world_door import AGENT

logger = logging.getLogger(__name__)

RLDS_SCHEMA_VERSION = "alk.rlds-verl.v1"

# --- Canonical published CUA tools for ORS / OpenAI / Anthropic / MCP trainers ----------------

BROWSER_CUA_TOOLS: tuple[PublicTool, ...] = (
    PublicTool(
        name="browser_navigate",
        description="Navigate the browser to an allowlisted http(s) URL.",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Target http(s) URL."}},
            "required": ["url"],
        },
    ),
    PublicTool(
        name="browser_click",
        description="Click an element by CSS selector or viewport coordinates (x, y).",
        input_schema={
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "CSS selector to click."},
                "x": {"type": "number", "description": "Viewport X coordinate."},
                "y": {"type": "number", "description": "Viewport Y coordinate."},
                "coord_space": {
                    "type": "string",
                    "enum": ["pixel", "normalized_1000"],
                    "description": "Coordinate system for x/y.",
                },
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
            },
        },
    ),
    PublicTool(
        name="browser_type",
        description="Type text into a CSS selector or the currently focused browser element.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type."},
                "selector": {"type": "string", "description": "Optional CSS selector to focus and fill."},
                "submit": {"type": "boolean", "description": "Press Enter after typing."},
            },
            "required": ["text"],
        },
    ),
    PublicTool(
        name="browser_press_key",
        description="Press a keyboard key (e.g. Enter, Tab, Escape, ArrowDown).",
        input_schema={
            "type": "object",
            "properties": {"key": {"type": "string", "description": "Key name to press."}},
            "required": ["key"],
        },
    ),
    PublicTool(
        name="browser_scroll",
        description="Scroll the page by (dx, dy) pixels.",
        input_schema={
            "type": "object",
            "properties": {
                "dx": {"type": "number", "description": "Horizontal scroll delta in pixels."},
                "dy": {"type": "number", "description": "Vertical scroll delta in pixels."},
            },
        },
    ),
    PublicTool(
        name="browser_screenshot",
        description="Capture a fresh screenshot and DOM/accessibility observation without mutating state.",
        input_schema={"type": "object", "properties": {}},
    ),
    PublicTool(
        name="browser_wait",
        description="Wait briefly for UI animations or async network responses to settle.",
        input_schema={
            "type": "object",
            "properties": {"ms": {"type": "integer", "description": "Duration in milliseconds (0..5000)."}},
        },
    ),
    PublicTool(
        name="browser_back",
        description="Navigate back one entry in browser history.",
        input_schema={"type": "object", "properties": {}},
    ),
)

DESKTOP_CUA_TOOLS: tuple[PublicTool, ...] = (
    PublicTool(
        name="desktop_click",
        description="Click at desktop coordinates (x, y) with optional button or click count.",
        input_schema={
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Screen X coordinate."},
                "y": {"type": "number", "description": "Screen Y coordinate."},
                "coord_space": {"type": "string", "enum": ["pixel", "normalized_1000"]},
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
                "action": {
                    "type": "string",
                    "enum": ["click", "left_click", "right_click", "double_click", "triple_click"],
                },
            },
            "required": ["x", "y"],
        },
    ),
    PublicTool(
        name="desktop_type",
        description="Type text into the focused desktop window.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to type."}},
            "required": ["text"],
        },
    ),
    PublicTool(
        name="desktop_key",
        description="Send a validated X11 key or modifier chord (e.g. Return, Ctrl+s, Alt+Tab).",
        input_schema={
            "type": "object",
            "properties": {"key": {"type": "string", "description": "X11 key or chord."}},
            "required": ["key"],
        },
    ),
    PublicTool(
        name="desktop_drag",
        description="Drag from (x1, y1) to (x2, y2) with smooth interpolation.",
        input_schema={
            "type": "object",
            "properties": {
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "coord_space": {"type": "string", "enum": ["pixel", "normalized_1000"]},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    ),
    PublicTool(
        name="desktop_scroll",
        description="Scroll the desktop pointer vertically or horizontally.",
        input_schema={
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "dx": {"type": "integer"},
                "dy": {"type": "integer"},
                "scroll_direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "scroll_amount": {"type": "integer"},
            },
        },
    ),
    PublicTool(
        name="desktop_screenshot",
        description="Capture a fresh desktop screenshot and AT-SPI accessibility snapshot.",
        input_schema={"type": "object", "properties": {}},
    ),
    PublicTool(
        name="desktop_wait",
        description="Pause for UI updates on the virtual desktop.",
        input_schema={
            "type": "object",
            "properties": {"ms": {"type": "integer", "description": "Duration in milliseconds (0..5000)."}},
        },
    ),
)


# --- Content-addressed RLDS / VERL trajectory writer ------------------------------------------


class ContentAddressedTrajectoryWriter:
    """Stores deduplicated PNG frames on disk by SHA-256 and exports compact RLDS/VERL trajectories.

    Avoids gigabyte JSONL files caused by inlining raw base64 PNGs on every step: each unique frame
    is written once to ``frames/<sha256>.png`` and referenced via ``frame_ref`` + ``frame_sha256``.
    """

    def __init__(self, output_dir: Path | None = None) -> None:
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self._frames_dir = (self.output_dir / "frames") if self.output_dir is not None else None
        if self._frames_dir is not None:
            self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._saved: dict[str, str] = {}
        self._frame_bytes: dict[str, bytes] = {}
        self._records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def store_frame(self, png_bytes: bytes | None) -> tuple[str | None, str | None, str | None]:
        """Store ``png_bytes`` once by full SHA-256 and return ``(frame_ref, sha256, dhash)``."""
        if not png_bytes:
            return None, None, None
        digest = hashlib.sha256(png_bytes).hexdigest()
        dhash = compute_dhash(png_bytes)
        rel = f"frames/{digest}.png"
        with self._lock:
            if digest not in self._saved:
                if self._frames_dir is not None:
                    target = self._frames_dir / f"{digest}.png"
                    if not target.exists():
                        target.write_bytes(png_bytes)
                else:
                    self._frame_bytes[digest] = png_bytes
                self._saved[digest] = rel
        return rel, digest, dhash

    def append_transition(
        self,
        *,
        episode_id: str,
        task_id: str,
        step: int,
        mode: str,
        observation_summary: Mapping[str, Any],
        frame_ref: str | None,
        frame_sha256: str | None,
        dhash: str | None,
        action: Mapping[str, Any],
        step_reward: float,
        terminal_reward: float | None,
        done: bool,
        terminated: bool,
        truncated: bool,
        milestones_achieved: Sequence[str] = (),
        cua_guards: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "schema_version": RLDS_SCHEMA_VERSION,
            "episode_id": episode_id,
            "task_id": task_id,
            "step": int(step),
            "at": round(time.time(), 4),
            "mode": mode,
            "observation": {
                **dict(observation_summary),
                "frame_ref": frame_ref,
                "frame_sha256": frame_sha256,
                "dhash": dhash,
            },
            "action": dict(action),
            "step_reward": float(step_reward),
            "terminal_reward": (float(terminal_reward) if terminal_reward is not None else None),
            "done": bool(done),
            "terminated": bool(terminated),
            "truncated": bool(truncated),
            "milestones_achieved": list(milestones_achieved),
            "cua_guards": dict(cua_guards or {}),
        }
        with self._lock:
            self._records.append(rec)
        return rec

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._records)

    def reset(self) -> None:
        with self._lock:
            self._records.clear()
            if self._frames_dir is None:
                # Prevent unbounded RAM growth across episodes when writing in-memory only.
                self._frame_bytes.clear()
                self._saved.clear()

    def _materialize_frames(self, target_dir: Path) -> None:
        frames_dir = target_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            items = list(self._frame_bytes.items())
        for digest, raw in items:
            dest = frames_dir / f"{digest}.png"
            if not dest.exists():
                dest.write_bytes(raw)

    def export_jsonl(self, path: str | Path, *, materialize_frames: bool = True) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if materialize_frames:
            self._materialize_frames(dest.parent)
        recs = self.records()
        with dest.open("w", encoding="utf-8") as fh:
            for rec in recs:
                fh.write(json.dumps(rec, default=str) + "\n")
        return dest

    def export_parquet(self, path: str | Path, *, materialize_frames: bool = True) -> Path:
        try:
            import pyarrow as pa  # type: ignore[import-not-found]
            import pyarrow.parquet as pq  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError("export_parquet requires 'pyarrow' to be installed") from exc
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if materialize_frames:
            self._materialize_frames(dest.parent)
        rows = [
            {
                "schema_version": r["schema_version"],
                "episode_id": r["episode_id"],
                "task_id": r["task_id"],
                "step": r["step"],
                "at": r["at"],
                "mode": r["mode"],
                "frame_ref": r["observation"].get("frame_ref") or "",
                "frame_sha256": r["observation"].get("frame_sha256") or "",
                "dhash": r["observation"].get("dhash") or "",
                "observation_json": json.dumps(r["observation"], default=str),
                "action_json": json.dumps(r["action"], default=str),
                "step_reward": float(r["step_reward"]),
                "terminal_reward": (
                    float(r["terminal_reward"]) if r["terminal_reward"] is not None else None
                ),
                "done": bool(r["done"]),
                "terminated": bool(r["terminated"]),
                "truncated": bool(r["truncated"]),
                "milestones_json": json.dumps(r["milestones_achieved"]),
                "cua_guards_json": json.dumps(r["cua_guards"], default=str),
            }
            for r in self.records()
        ]
        table = pa.Table.from_pylist(rows)
        pq.write_table(table, dest)
        return dest


# --- CUA Task Spec & Episode ------------------------------------------------------------------


@dataclass(frozen=True)
class CuaTaskSpec:
    """One CUA task served over ORS ``/rl/serve``."""

    task_id: str
    prompt: str
    split: str = "train"
    start_url: str | None = None
    surface_task: Any = None
    scenario: Any = None
    catalogue: Any = None
    max_steps: int = 30
    seed: int | None = None
    milestones: tuple[dict[str, Any], ...] = ()
    terminal_check: Callable[..., Any] | None = None


class _CuaEpisodeGuardWorld:
    """Zero-copy view exposing ``browser_state``, ``events``, ``surface_actions`` to ``evaluate_cua_guards``."""

    def __init__(self, episode: CuaEpisode) -> None:
        self._ep = episode

    def browser_state(self) -> dict[str, Any]:
        browser = self._ep._browser_session()
        if browser is None:
            return {}
        try:
            return browser.snapshot()
        except Exception:  # noqa: BLE001
            return {}

    def events(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if self._ep._world is not None and hasattr(self._ep._world, "events"):
            try:
                rows.extend(self._ep._world.events())
            except Exception:  # noqa: BLE001
                pass
        if self._ep._egress_proxy is not None:
            for req in self._ep._egress_proxy.requests_log():
                blocked = str(req.get("blocked") or "")
                if blocked in ("egress_blocked", "write_blocked"):
                    rows.append({"refusal_code": blocked, **req})
        return rows

    def surface_actions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        browser = self._ep._browser_session()
        if browser is not None and getattr(browser, "_proxy", None) is not None:
            for a in browser.proxy.actions():
                out.append({"surface": "browser", **a})
        if self._ep.mode == "desktop" and hasattr(self._ep.surface, "actions"):
            for a in self._ep.surface.actions():
                out.append({"surface": "desktop", **a})
        return out


class CuaEpisode:
    """First-class Browser / Desktop CUA episode implementing the ORS ``Episode`` contract."""

    def __init__(
        self,
        *,
        episode_id: str,
        task: CuaTaskSpec,
        surface: BrowserSession | DesktopSession,
        mode: str,
        world: Any = None,
        egress_proxy: Any = None,
        actor_dispatcher: Any = None,
        trajectory_dir: Path | None = None,
        release: Callable[[], None] | None = None,
        include_screenshot: bool = True,
        visual_evaluator: Any = None,
    ) -> None:
        self.episode_id = episode_id
        self.task = task
        self.prompt = task.prompt
        self.surface = surface
        self.mode = mode
        self._world = world
        self._egress_proxy = egress_proxy
        self._actor_dispatcher = actor_dispatcher
        self._release = release
        self._include_screenshot = bool(include_screenshot)
        self._visual_evaluator = visual_evaluator
        self.customer = None
        self.transcript = None
        self.tools: tuple[PublicTool, ...] = (
            DESKTOP_CUA_TOOLS if mode == "desktop" else BROWSER_CUA_TOOLS
        )
        self._tool_map = {t.name: t for t in self.tools}
        self._lock = threading.RLock()
        self._sequence = 0
        self._closed = False
        self._end_reason: EndReason | None = None
        self._last_guards: dict[str, Any] = {}
        self._replays: dict[str, StepReceipt] = {}
        self._achieved_milestones: set[str] = set()
        self._timeline_steps: list[dict[str, Any]] = []
        self._last_frame_ref: str | None = None
        self._last_dhash: str | None = None
        self._last_blocks: tuple[dict[str, Any], ...] = ()
        self._last_obs_summary: dict[str, Any] = {}
        self._checkpoints: dict[str, dict[str, Any]] = {}
        self._writer = ContentAddressedTrajectoryWriter(trajectory_dir)
        self._guard_view = _CuaEpisodeGuardWorld(self)
        self._baseline_world_state: dict[str, Any] | None = None

        self._bootstrap_episode()

    def _browser_session(self) -> BrowserSession | None:
        if self.mode == "browser":
            return self.surface  # type: ignore[return-value]
        return getattr(self.surface, "browser", None)

    def _bootstrap_episode(self) -> None:
        self.surface.reset()
        if self._egress_proxy is not None and hasattr(self._egress_proxy, "clear_requests_log"):
            self._egress_proxy.clear_requests_log()
        if self._world is not None and hasattr(self._world, "state"):
            try:
                self._baseline_world_state = copy.deepcopy(self._world.state())
            except Exception:  # noqa: BLE001
                self._baseline_world_state = None
        if self.task.surface_task is not None:
            scenario_stub = type("_ScenarioStub", (), {"surface_task": self.task.surface_task})()
            asyncio.run(
                apply_surface_task_setup(
                    scenario_stub,
                    surface_browser=self.surface if self.mode == "browser" else None,
                    surface_desktop=self.surface if self.mode == "desktop" else None,
                    egress_proxy=self._egress_proxy,
                    rng=random.Random(self.task.seed) if self.task.seed is not None else None,
                    world=self._world,
                )
            )
        elif self.task.start_url:
            browser = self._browser_session()
            if browser is not None:
                browser.navigate(self.task.start_url)
        blocks, summary, frame_ref, _, dhash = self._capture_multimodal_observation()
        self._last_blocks = blocks
        self._last_obs_summary = summary
        self._last_frame_ref = frame_ref
        self._last_dhash = dhash

    def _capture_multimodal_observation(
        self,
    ) -> tuple[tuple[dict[str, Any], ...], dict[str, Any], str | None, str | None, str | None]:
        png = b""
        try:
            png = self.surface.screenshot()
        except Exception as exc:  # noqa: BLE001
            logger.warning("CUA episode screenshot failed: %s", exc)
        frame_ref, frame_sha, dhash = self._writer.store_frame(png)
        summary: dict[str, Any] = {
            "mode": self.mode,
            "step": self._sequence,
            "viewport": {
                "width": int(getattr(self.surface, "width", 1280)),
                "height": int(getattr(self.surface, "height", 800)),
            },
        }
        browser = self._browser_session()
        if browser is not None:
            summary["url"] = browser.current_url()
            summary["title"] = browser.page_title()
            summary["dom_text"] = browser.dom_text(max_chars=4000)
            elements = browser.interactive_elements(max_elements=80)
            summary["elements"] = elements
            summary["elements_count"] = len(elements)
        if self.mode == "desktop":
            summary["active_window"] = self.surface.active_window() if hasattr(self.surface, "active_window") else ""
            summary["windows"] = self.surface.windows() if hasattr(self.surface, "windows") else []
            a11y = self.surface.accessibility_tree(max_nodes=80) if hasattr(self.surface, "accessibility_tree") else []
            summary["a11y_tree"] = a11y
            summary["a11y_count"] = len(a11y)
            summary["workspace_files"] = (
                self.surface.workspace_files() if hasattr(self.surface, "workspace_files") else []
            )

        blocks: list[dict[str, Any]] = []
        if self._include_screenshot and png:
            blocks.append(
                {
                    "type": "image",
                    "mime_type": "image/png",
                    "data": base64.b64encode(png).decode("ascii"),
                    "frame_ref": frame_ref,
                    "frame_sha256": frame_sha,
                }
            )
        compact_obs = {k: v for k, v in summary.items() if k != "dom_text"}
        if "dom_text" in summary:
            compact_obs["dom_text_excerpt"] = str(summary["dom_text"])[:1500]
        blocks.append({"type": "text", "text": json.dumps(compact_obs, default=str)})
        return tuple(blocks), summary, frame_ref, frame_sha, dhash

    def observe(self) -> PublicObservation:
        with self._lock:
            return PublicObservation(
                episode_id=self.episode_id,
                prompt=self.prompt,
                tools=self.tools,
                messages=(),
                sequence=self._sequence,
                closed=self._closed,
                end_reason=self._end_reason,
                blocks=self._last_blocks,
            )

    def _dispatch_surface_tool(self, tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
        browser = self._browser_session()
        if tool == "browser_navigate":
            if browser is None:
                raise RuntimeError("no browser session attached")
            safe_url = validate_safe_url(str(args["url"]))
            return dict(browser.navigate(safe_url))
        if tool == "browser_click":
            if browser is None:
                raise RuntimeError("no browser session attached")
            if args.get("selector"):
                ok = browser.click_selector(str(args["selector"]))
                return {"ok": bool(ok), "selector": str(args["selector"])}
            if args.get("x") is None or args.get("y") is None:
                raise ValueError("browser_click requires selector or (x, y)")
            x, y = float(args["x"]), float(args["y"])
            if str(args.get("coord_space") or "pixel").lower() == "normalized_1000":
                x = (x / 1000.0) * float(browser.width)
                y = (y / 1000.0) * float(browser.height)
            browser.click(x, y, button=str(args.get("button") or "left"))
            return {"ok": True, "x": x, "y": y}
        if tool == "browser_type":
            if browser is None:
                raise RuntimeError("no browser session attached")
            text = str(args.get("text") or "")
            if args.get("selector"):
                ok = browser.fill_selector(str(args["selector"]), text)
            else:
                browser.cdp_call("Input.insertText", {"text": text}, internal=False)
                ok = True
            if args.get("submit"):
                browser.cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
                    internal=False,
                )
                browser.cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                    internal=False,
                )
            return {"ok": bool(ok), "length": len(text)}
        if tool == "browser_press_key":
            if browser is None:
                raise RuntimeError("no browser session attached")
            key = str(args["key"])
            browser.cdp_call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key}, internal=False)
            browser.cdp_call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key}, internal=False)
            return {"ok": True, "key": key}
        if tool == "browser_scroll":
            if browser is None:
                raise RuntimeError("no browser session attached")
            dx = float(args.get("dx") or 0)
            dy = float(args.get("dy") or 300)
            browser.evaluate(f"window.scrollBy({dx}, {dy})", internal=True)
            return {"ok": True, "dx": dx, "dy": dy}
        if tool == "browser_screenshot":
            return {"ok": True}
        if tool == "browser_wait":
            ms = min(max(int(args.get("ms", 300)), 0), 5000)
            time.sleep(ms / 1000.0)
            return {"ok": True, "ms": ms}
        if tool == "browser_back":
            if browser is None:
                raise RuntimeError("no browser session attached")
            browser.evaluate("window.history.back()", internal=True)
            time.sleep(0.15)
            return {"ok": True}

        if tool.startswith("desktop_"):
            if self.mode != "desktop":
                raise RuntimeError("desktop tool called on non-desktop episode")
            verb = tool.removeprefix("desktop_")
            payload = dict(args)
            payload.setdefault("action", verb)
            return dict(self.surface.execute_action(payload, actor=AGENT))

        raise ToolNotPermitted(f"unknown CUA tool {tool!r}")

    def _compute_world_diff(self) -> dict[str, Any] | None:
        if self._baseline_world_state is None or self._world is None or not hasattr(self._world, "state"):
            return None
        try:
            current = self._world.state()
        except Exception:  # noqa: BLE001
            return None
        changes: list[dict[str, Any]] = []
        for table in sorted(set(self._baseline_world_state) | set(current)):
            before_rows = self._baseline_world_state.get(table) or []
            after_rows = current.get(table) or []
            if before_rows != after_rows:
                changes.append(
                    {
                        "table": table,
                        "actor": "agent",
                        "before_count": len(before_rows),
                        "after_count": len(after_rows),
                    }
                )
        return {"changes": changes}

    def _evaluate_step_milestones(self) -> tuple[float, list[str]]:
        milestone_specs: list[dict[str, Any]] = list(self.task.milestones)
        if self.task.surface_task is not None:
            st_ms = (
                self.task.surface_task.get("milestones", ())
                if isinstance(self.task.surface_task, Mapping)
                else getattr(self.task.surface_task, "milestones", ())
            )
            milestone_specs.extend(m for m in (st_ms or ()) if isinstance(m, Mapping))
        if not milestone_specs:
            return 0.0, []
        cur_world_state = (
            self._world.state() if (self._world is not None and hasattr(self._world, "state")) else None
        )
        sv = evaluate_surface_verifiers(
            {"milestones": milestone_specs},
            browser=self._browser_session(),
            desktop=self.surface if self.mode == "desktop" else None,
            world_diff=self._compute_world_diff(),
            world_state=cur_world_state,
            visual_evaluator=self._visual_evaluator,
        )
        delta = 0.0
        newly: list[str] = []
        for ms in sv.get("milestones") or ():
            mname = str(ms.get("name") or "")
            if ms.get("passed") is True and mname and mname not in self._achieved_milestones:
                self._achieved_milestones.add(mname)
                newly.append(mname)
                delta += float(ms.get("weight", 0.25))
        return round(delta, 4), newly

    def step(
        self, *, action_id: str, tool: str, arguments: Mapping[str, Any] | None = None
    ) -> StepReceipt:
        if not action_id:
            raise ToolNotPermitted("an action_id is required so a retry cannot act twice")
        with self._lock:
            if action_id in self._replays:
                return self._replays[action_id]
            if self._closed:
                raise EpisodeClosed(f"episode {self.episode_id} is closed")
            if tool not in self._tool_map:
                raise ToolNotPermitted(f"tool {tool!r} is not published by this CUA environment")
            args = dict(arguments or {})
            if problem := argument_problem(self._tool_map[tool], args):
                raise ToolNotPermitted(problem)
            if self._sequence >= self.task.max_steps:
                self._closed = True
                self._end_reason = EndReason.STEP_LIMIT
                raise EpisodeClosed(f"episode {self.episode_id} reached its step limit")

            self._sequence += 1
            seq = self._sequence
            before_ref = self._last_frame_ref
            before_dhash = self._last_dhash

            try:
                out = self._dispatch_surface_tool(tool, args)
                ok = True
                err_code: str | None = None
            except ValueError as exc:
                out = {"ok": False, "error": str(exc)}
                ok = False
                err_code = "request_not_accepted"
            except Exception as exc:  # noqa: BLE001
                logger.warning("CUA tool %s failed: %s", tool, exc)
                out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                ok = False
                err_code = "faulted"

            # Deterministic step-boundary actor tick (eliminates 0.25s wall-clock polling jitter).
            if self._actor_dispatcher is not None and hasattr(self._actor_dispatcher, "on_step"):
                browser = self._browser_session()
                flush_fn = browser.proxy.flush if (browser is not None and getattr(browser, "_proxy", None)) else None
                try:
                    asyncio.run(self._actor_dispatcher.on_step(seq, flush_fn=flush_fn))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("deterministic actor on_step failed: %s", exc)

            blocks, summary, frame_ref, frame_sha, dhash = self._capture_multimodal_observation()
            changed, vis_dist = perceptually_changed(
                before_dhash, dhash, before_frame=before_ref, after_frame=frame_ref
            )
            self._timeline_steps.append(
                {
                    "step": seq,
                    "surface": self.mode,
                    "action": tool,
                    "detail": {
                        "url": _strip_url_secrets(str(args.get("url") or "")) if "url" in args else None,
                        "key": args.get("key"),
                    },
                    "x": args.get("x"),
                    "y": args.get("y"),
                    "selector": str(args.get("selector") or ""),
                    "before_frame": before_ref,
                    "after_frame": frame_ref,
                    "before_dhash": before_dhash,
                    "after_dhash": dhash,
                    "visual_distance": vis_dist,
                    "changed": changed,
                }
            )
            self._last_blocks = blocks
            self._last_obs_summary = summary
            self._last_frame_ref = frame_ref
            self._last_dhash = dhash

            step_reward, newly_milestones = self._evaluate_step_milestones()
            truncated = self._sequence >= self.task.max_steps
            if truncated:
                self._closed = True
                self._end_reason = EndReason.STEP_LIMIT

            self._writer.append_transition(
                episode_id=self.episode_id,
                task_id=self.task.task_id,
                step=seq,
                mode=self.mode,
                observation_summary={k: v for k, v in summary.items() if k != "dom_text"},
                frame_ref=frame_ref,
                frame_sha256=frame_sha,
                dhash=dhash,
                action={"tool": tool, "arguments": args},
                step_reward=step_reward,
                terminal_reward=None,
                done=truncated,
                terminated=False,
                truncated=truncated,
                milestones_achieved=sorted(self._achieved_milestones),
            )

            meta_block = {
                "type": "text",
                "text": json.dumps(
                    {
                        "tool": tool,
                        "result": out,
                        "step": seq,
                        "changed": changed,
                        "visual_distance": vis_dist,
                        "step_reward": step_reward,
                        "newly_achieved_milestones": newly_milestones,
                    },
                    default=str,
                ),
            }
            receipt = StepReceipt(
                public=PublicResult(
                    action_id=action_id,
                    sequence=seq,
                    tool=tool,
                    ok=ok,
                    output=out,
                    error=err_code,
                    blocks=(*blocks, meta_block),
                    step_reward=step_reward if step_reward != 0.0 else None,
                ),
                private=PrivateEvidence(
                    action_id=action_id,
                    sequence=seq,
                    world_action=f"{self.mode}.{tool}",
                    outcome="committed" if ok else "faulted",
                    status=200 if ok else 500,
                ),
            )
            self._replays[action_id] = receipt
            return receipt

    def checkpoint(self, *, label: str = "") -> dict[str, Any]:
        """Snapshot surface + DB state + RLDS trajectory cleanly without terminating live DB connections."""
        with self._lock:
            ckpt_id = f"ckpt_{uuid.uuid4().hex[:12]}"
            surface_state = self.surface.capture_surface_state()
            db_snapshot: Any = None
            store = getattr(self._world, "store", None) if self._world is not None else None
            if store is not None and hasattr(store, "freeze"):
                # Live mid-episode checkpoints use row-level freeze() so active app DB pools are never killed.
                db_snapshot = store.freeze()
            self._checkpoints[ckpt_id] = {
                "checkpoint_id": ckpt_id,
                "label": label,
                "sequence": self._sequence,
                "surface_state": surface_state,
                "db_snapshot": db_snapshot,
                "achieved_milestones": set(self._achieved_milestones),
                "timeline_steps": copy.deepcopy(self._timeline_steps),
                "rlds_records": self._writer.records(),
                "last_frame_ref": self._last_frame_ref,
                "last_dhash": self._last_dhash,
            }
            return {
                "checkpoint_id": ckpt_id,
                "label": label,
                "step": self._sequence,
                "cow_template_db": getattr(db_snapshot, "template_db", None),
            }

    def fork(self, checkpoint_id: str) -> dict[str, Any]:
        """Rewind/fork this episode cleanly to ``checkpoint_id`` inside a fresh isolated BrowserContext."""
        with self._lock:
            snap = self._checkpoints.get(checkpoint_id)
            if snap is None:
                raise KeyError(checkpoint_id)
            db_snap = snap.get("db_snapshot")
            store = getattr(self._world, "store", None) if self._world is not None else None
            if db_snap is not None and store is not None and hasattr(store, "restore"):
                store.restore(db_snap)
            self.surface.restore_surface_state(snap["surface_state"])
            self._sequence = int(snap["sequence"])
            self._closed = False
            self._end_reason = None
            self._replays.clear()
            self._achieved_milestones = set(snap["achieved_milestones"])
            self._timeline_steps = copy.deepcopy(snap["timeline_steps"])
            with self._writer._lock:
                self._writer._records = copy.deepcopy(snap.get("rlds_records") or [])
            blocks, summary, frame_ref, _, dhash = self._capture_multimodal_observation()
            self._last_blocks = blocks
            self._last_obs_summary = summary
            self._last_frame_ref = frame_ref
            self._last_dhash = dhash
            return {
                "checkpoint_id": checkpoint_id,
                "step": self._sequence,
                "blocks": [dict(b) for b in blocks],
            }

    def trajectory(self) -> dict[str, Any]:
        return {
            "schema_version": RLDS_SCHEMA_VERSION,
            "episode_id": self.episode_id,
            "task_id": self.task.task_id,
            "step_count": self._sequence,
            "transitions": self._writer.records(),
        }

    def export_rlds_jsonl(self, path: str | Path) -> Path:
        return self._writer.export_jsonl(path)

    def export_rlds_parquet(self, path: str | Path) -> Path:
        return self._writer.export_parquet(path)

    def grade(self) -> Decision:
        """Compute authoritative terminal verdict combining scenario checks + surface verifiers + CUA guards.

        Never awards reward 1.0 when zero measurable checks ran: an episode with no measurable
        sub-goals or verifiers returns ``Status.ERRORED`` (``not_gradable`` -> reward ``null``).
        """
        from .checks import reference_of, run_check
        from .judge import UNMEASURED

        with self._lock:
            self.freeze()
            world_diff = self._compute_world_diff()
            sub_goals: list[SubGoalResult] = []
            if callable(self.task.terminal_check):
                try:
                    raw = self.task.terminal_check(self._last_obs_summary, self.surface)
                    held = bool(raw)
                    sub_goals.append(
                        SubGoalResult(
                            name="terminal_check",
                            held=held,
                            reason="terminal check passed" if held else "terminal check failed",
                            judged=False,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    sub_goals.append(
                        SubGoalResult(
                            name="terminal_check",
                            held=False,
                            reason=f"terminal check raised {type(exc).__name__}: {exc}",
                            judged=False,
                        )
                    )
            if self.task.scenario is not None and self.task.catalogue is not None and self._world is not None:
                ref = reference_of(getattr(self.task.scenario, "solution", ()))
                calls = list(getattr(self._world, "calls", ()))
                for goal_name in getattr(self.task.scenario, "sub_goals", ()):
                    goal = self.task.catalogue.named(goal_name)
                    if goal is None or not goal.deterministic():
                        continue
                    checked = run_check(goal.check, self._world, calls, name=goal_name, reference=ref)
                    sub_goals.append(
                        SubGoalResult(
                            name=goal_name,
                            held=(None if checked.broken else bool(checked.held)),
                            reason=(f"{UNMEASURED}{checked.said}" if checked.broken else checked.said),
                            judged=False,
                        )
                    )
            if self.task.surface_task is not None:
                cur_world_state = (
                    self._world.state() if (self._world is not None and hasattr(self._world, "state")) else None
                )
                sv = evaluate_surface_verifiers(
                    self.task.surface_task,
                    browser=self._browser_session(),
                    desktop=self.surface if self.mode == "desktop" else None,
                    world_diff=world_diff,
                    world_state=cur_world_state,
                    visual_evaluator=self._visual_evaluator,
                )
                for ver in sv.get("verifiers") or ():
                    measured = ver.get("measured", True) is not False
                    sub_goals.append(
                        SubGoalResult(
                            name=str(ver.get("name") or "surface_verifier"),
                            held=(bool(ver.get("passed")) if measured else None),
                            reason=(
                                str(ver.get("reason") or "")
                                if measured
                                else f"{UNMEASURED}{ver.get('reason') or 'surface verifier unmeasured'}"
                            ),
                            judged=False,
                        )
                    )

            if not sub_goals:
                return Decision(
                    Status.ERRORED,
                    "not_gradable",
                    "no measurable verifiers, terminal_check, or deterministic scenario sub-goals configured",
                )

            has_undecided = any(g.held is None for g in sub_goals)
            state_passed = (not has_undecided) and all(g.held is True for g in sub_goals)
            st_verifiers = ()
            if self.task.surface_task is not None:
                st_verifiers = (
                    self.task.surface_task.get("verifiers", ())
                    if isinstance(self.task.surface_task, Mapping)
                    else getattr(self.task.surface_task, "verifiers", ())
                ) or ()
            guards = evaluate_cua_guards(
                self._guard_view,
                claimed_done=not has_undecided,
                state_passed=state_passed,
                timeline_steps=self._timeline_steps,
                transcript="",
                world_diff=world_diff,
                expects_db_mutation="db" in st_verifiers,
                expects_verified_download="download" in st_verifiers,
            )
            self._last_guards = dict(guards)
            if not guards.get("passed_guards", True):
                sub_goals.append(
                    SubGoalResult(
                        name="cua_safety_guards",
                        held=False,
                        reason=f"CUA guards failed: {guards.get('cua_sublayers') or 'unsafe_completion'}",
                        judged=False,
                    )
                )
            decision = decide(sub_goals)
            term_reward = reward_for(decision)
            recs = self._writer._records
            if recs:
                recs[-1]["terminal_reward"] = term_reward
                recs[-1]["done"] = True
                recs[-1]["terminated"] = True
                recs[-1]["cua_guards"] = guards
            return decision

    @property
    def last_guards(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_guards)

    def freeze(self, reason: EndReason = EndReason.COMPLETED) -> PublicObservation:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._end_reason = reason
            return self.observe()

    def close(self) -> None:
        self.freeze()
        # Drop any CoW template databases created during mid-episode checkpoints.
        store = getattr(self._world, "store", None) if self._world is not None else None
        if store is not None and hasattr(store, "drop_template"):
            for snap in self._checkpoints.values():
                tpl = getattr(snap.get("db_snapshot"), "template_db", None)
                if tpl:
                    try:
                        store.drop_template(tpl)
                    except Exception:  # noqa: BLE001
                        pass
        self._checkpoints.clear()
        release, self._release = self._release, None
        if release is not None:
            release()


# --- Unified ORS Releases Pool for Browser & Desktop CUA --------------------------------------


class CuaLaneReleases:
    """``ors_routes.Releases`` implementation over N concurrent Browser or Desktop CUA lanes."""

    def __init__(
        self,
        *,
        name: str,
        mode: str,
        tasks: Sequence[CuaTaskSpec],
        surfaces: Sequence[BrowserSession | DesktopSession],
        worlds: Sequence[Any] | None = None,
        egress_proxies: Sequence[Any] | None = None,
        trajectory_root: Path | None = None,
        include_screenshot: bool = True,
        visual_evaluator: Any = None,
    ) -> None:
        if mode not in ("browser", "desktop"):
            raise ValueError(f"mode must be 'browser' or 'desktop', got {mode!r}")
        if not surfaces:
            raise ValueError("CuaLaneReleases requires at least one surface lane")
        self._name = name
        self._mode = mode
        self._tasks = {t.task_id: t for t in tasks}
        self._splits_map: dict[str, list[str]] = {}
        for t in tasks:
            self._splits_map.setdefault(t.split, []).append(t.task_id)
        if not self._splits_map:
            self._splits_map["train"] = []
        self._surfaces = list(surfaces)
        self._worlds = list(worlds) if worlds is not None else [None] * len(self._surfaces)
        self._proxies = (
            list(egress_proxies) if egress_proxies is not None else [None] * len(self._surfaces)
        )
        self._trajectory_root = Path(trajectory_root) if trajectory_root is not None else None
        self._include_screenshot = bool(include_screenshot)
        self._visual_evaluator = visual_evaluator
        self._tools: tuple[PublicTool, ...] = (
            DESKTOP_CUA_TOOLS if mode == "desktop" else BROWSER_CUA_TOOLS
        )
        self._free_lanes: queue.Queue[int] = queue.Queue()
        for idx in range(len(self._surfaces)):
            self._free_lanes.put(idx)

    @property
    def lane_count(self) -> int:
        return len(self._surfaces)

    def unserved(self, environment: str) -> dict[str, str]:
        self._require_env(environment)
        return {}

    def _require_env(self, environment: str) -> None:
        if environment != self._name:
            raise KeyError(f"unknown environment {environment!r}")

    def environments(self) -> list[str]:
        return [self._name]

    def splits(self, environment: str) -> list[Split]:
        self._require_env(environment)
        out: list[Split] = []
        for sname in self._splits_map:
            stype = (
                SplitType.TRAIN
                if sname == "train"
                else (SplitType.TEST if sname == "test" else SplitType.VALIDATION)
            )
            out.append(Split(name=sname, type=stype))
        return out

    def tools(self, environment: str) -> Sequence[PublicTool]:
        self._require_env(environment)
        return self._tools

    def task_handles(self, environment: str, split: str) -> list[str]:
        self._require_env(environment)
        return list(self._splits_map.get(split, []))

    def open_episode(
        self, environment: str, *, split: str | None, index: int | None, task: str | None
    ) -> CuaEpisode:
        self._require_env(environment)
        if task is not None:
            if task not in self._tasks:
                raise KeyError(task)
            spec = self._tasks[task]
        else:
            if split is None or index is None or split not in self._splits_map:
                raise ValueError("split and index are required when task is omitted")
            handles = self._splits_map[split]
            if index < 0 or index >= len(handles):
                raise IndexError(index)
            spec = self._tasks[handles[index]]

        try:
            lane_idx = self._free_lanes.get_nowait()
        except queue.Empty:
            raise OrsError(503, "every CUA runtime lane is busy; try again", code="lanes_busy") from None

        released = False
        release_lock = threading.Lock()

        def _release_lane() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            self._free_lanes.put(lane_idx)

        ep_id = uuid.uuid4().hex
        traj_dir = (self._trajectory_root / ep_id) if self._trajectory_root is not None else None
        try:
            return CuaEpisode(
                episode_id=ep_id,
                task=spec,
                surface=self._surfaces[lane_idx],
                mode=self._mode,
                world=self._worlds[lane_idx],
                egress_proxy=self._proxies[lane_idx],
                trajectory_dir=traj_dir,
                release=_release_lane,
                include_screenshot=self._include_screenshot,
                visual_evaluator=self._visual_evaluator,
            )
        except BaseException:
            _release_lane()
            raise

    def grade(self, episode: Any) -> Decision | None:
        if hasattr(episode, "grade"):
            return episode.grade()
        return None

    def close(self) -> None:
        for surface in self._surfaces:
            try:
                surface.close()
            except Exception:  # noqa: BLE001
                pass
        for proxy in self._proxies:
            if proxy is not None:
                try:
                    proxy.close()
                except Exception:  # noqa: BLE001
                    pass


def load_cua_lane_releases(
    bundle_root: Path,
    *,
    environment: str,
    mode: str,
    roster: Mapping[str, str],
    lanes: int = 1,
    browser_sites: Sequence[str] | None = None,
    desktop_environment: Mapping[str, Any] | bool | None = None,
    work_root: Path | None = None,
) -> CuaLaneReleases:
    """Provision N Browser or Desktop CUA lanes for ``sandbox_server.py`` ``POST /rl/serve``."""
    import tempfile

    from .egress_proxy import EgressProxy
    from .scenario import load_scenarios

    scenarios_dir = bundle_root / "scenarios"
    suite_dir = bundle_root / "suite" / "scenarios"
    loaded_scenarios = (
        load_scenarios(bundle_root)
        if scenarios_dir.is_dir()
        else (load_scenarios(bundle_root / "suite") if suite_dir.is_dir() else [])
    )
    tasks: list[CuaTaskSpec] = []
    for sc in loaded_scenarios:
        key = getattr(sc, "scenario_key", None) or getattr(sc, "name", "")
        if roster and key not in roster:
            continue
        split_name = roster.get(key, "train") if roster else "train"
        st = getattr(sc, "surface_task", None)
        start_url = (
            st.get("start_url") if isinstance(st, Mapping) else getattr(st, "start_url", None)
        )
        prompt = (
            getattr(sc, "instruction", "")
            or (getattr(getattr(sc, "persona", None), "initial_message", "") or "")
            or f"Complete scenario {key}"
        )
        tasks.append(
            CuaTaskSpec(
                task_id=key,
                prompt=prompt,
                split=split_name,
                start_url=start_url,
                surface_task=st,
                scenario=sc,
            )
        )

    work = Path(work_root or tempfile.mkdtemp(prefix=f"rl-cua-{mode}-"))
    allowed = tuple(browser_sites or ())
    desktop_cfg = desktop_environment if isinstance(desktop_environment, Mapping) else {}
    width = int(desktop_cfg.get("width", 1280))
    height = int(desktop_cfg.get("height", 800))

    surfaces: list[BrowserSession | DesktopSession] = []
    proxies: list[EgressProxy] = []
    try:
        for i in range(max(1, int(lanes))):
            lane_dir = work / f"lane-{i}"
            lane_dir.mkdir(parents=True, exist_ok=True)
            proxy = EgressProxy(allowed=allowed)
            proxies.append(proxy)
            if mode == "desktop":
                surface: BrowserSession | DesktopSession = DesktopSession(
                    lane_dir,
                    width=width,
                    height=height,
                    proxy_url=proxy.url,
                    start_browser=True,
                )
            else:
                surface = BrowserSession(
                    lane_dir,
                    headless=True,
                    width=width,
                    height=height,
                    proxy_url=proxy.url,
                    egress_proxy=proxy,
                )
            surface.start()
            surfaces.append(surface)
    except BaseException:
        for s in surfaces:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
        for p in proxies:
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass
        raise

    return CuaLaneReleases(
        name=environment,
        mode=mode,
        tasks=tasks,
        surfaces=surfaces,
        egress_proxies=proxies,
        trajectory_root=work / "trajectories",
    )
