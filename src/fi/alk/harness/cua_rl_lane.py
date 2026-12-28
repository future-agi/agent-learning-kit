"""Thin ORS ``Episode`` face over a leased ``HostedWorld`` for Browser & Desktop CUA RL lanes.

All runtime provisioning, pooling, fast resets, and surface attachment flow through the unified
``WorldPool`` / ``ProcessRuntimeProvider`` / ``LaneReleases`` pipeline. ``CuaEpisode`` delegates:

* **Actions & observations** to ``world_door.SurfaceExecutor``
* **Terminal grading & guards** to ``run.grade.grade_surface``
* **Checkpoints & forks** to ``HostedWorld.checkpoint(include_surface=True)`` / ``fork`` / ``revert``
* **World diffs** to ``world_snapshot.from_rows`` / ``world_snapshot.diff``
* **RLDS transitions** to ``visual_evidence.ContentAddressedTrajectoryWriter``
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import random
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import world_snapshot
from .browser_door import _strip_url_secrets
from .checks import reference_of, run_check, takes_reference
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
from .folder import apply_setup, check_ready
from .hosted_scheduler import SubGoalResult, apply_surface_task_setup
from .judge import UNMEASURED
from .run.grade import (
    evaluate_surface_verifiers,
    grade_surface,
    pre_agent_dom_snapshot,
)
from .scenario import Scenario
from .scenario_source import _CompiledScenario
from .surface_artifacts import SurfaceArtifacts, capture_document
from .terminal_verdict import Decision, Status, decide, reward_for
from .visual_evidence import (
    RLDS_SCHEMA_VERSION,
    ContentAddressedTrajectoryWriter,
    export_rlds_jsonl,  # noqa: F401
    export_rlds_parquet,  # noqa: F401
    hamming_distance,
    perceptually_changed,
)
from .world_door import (
    BROWSER_CUA_TOOLS,
    DESKTOP_CUA_TOOLS,
    SurfaceExecutor,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024


def load_surface_reference_png(
    scenarios_roots: Path | Sequence[Path],
    reference_image: str | None,
    candidate_keys: Sequence[str | None],
    *,
    max_bytes: int | None = None,
    fail_open: bool = False,
) -> bytes | None:
    """Read an optional plain-filename ``surface_task.reference_image`` from a scenario folder.

    Tries direct folder matches first, then scans ``*/scenario.json`` for slugged scenario
    folders whose ``scenario_key`` or ``task_id`` matches ``candidate_keys``.

    Distinguishes "not declared / not found" (returns ``None``) from "declared file exists
    but cannot be read or exceeds ``max_bytes``": when ``fail_open=True``, logs a warning
    and returns ``None``; when ``fail_open=False``, raises ``OSError``.
    """
    if not isinstance(reference_image, str):
        return None
    cleaned = reference_image.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or any(ch in cleaned for ch in ("/", "\\", "\0"))
    ):
        return None

    roots = (
        (scenarios_roots,)
        if isinstance(scenarios_roots, Path)
        else tuple(scenarios_roots)
    )
    keys = [k.strip() for k in candidate_keys if isinstance(k, str) and k.strip()]
    key_set = set(keys)

    def _try_read_from_folder(base_resolved: Path, folder: Path) -> tuple[bool, bytes | None]:
        folder_resolved = folder.resolve()
        try:
            folder_resolved.relative_to(base_resolved)
        except ValueError:
            return False, None
        target = (folder_resolved / cleaned).resolve()
        try:
            target.relative_to(folder_resolved)
        except ValueError:
            return False, None
        if not target.is_file():
            return False, None
        try:
            if max_bytes is not None:
                with target.open("rb") as fh:
                    data = fh.read(max_bytes + 1)
                if len(data) > max_bytes:
                    msg = (
                        f"reference_image {cleaned!r} exceeds max_bytes "
                        f"(>{max_bytes})"
                    )
                    if fail_open:
                        logger.warning("%s; skipping", msg)
                        return True, None
                    raise OSError(msg)
                return True, data
            return True, target.read_bytes()
        except OSError:
            if fail_open:
                logger.warning(
                    "failed reading reference_image %s; skipping",
                    target,
                    exc_info=True,
                )
                return True, None
            raise

    for raw_base in roots:
        base = Path(raw_base)
        if not base.is_dir():
            continue
        base_resolved = base.resolve()
        for key in keys:
            found, data = _try_read_from_folder(base_resolved, base / key)
            if found:
                return data
        if key_set:
            for doc_path in sorted(base.glob("*/scenario.json")):
                try:
                    body = json.loads(doc_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(body, dict):
                    continue
                doc_key = body.get("scenario_key")
                doc_task_id = body.get("task_id")
                if (isinstance(doc_key, str) and doc_key.strip() in key_set) or (
                    isinstance(doc_task_id, str) and doc_task_id.strip() in key_set
                ):
                    found, data = _try_read_from_folder(base_resolved, doc_path.parent)
                    if found:
                        return data
    return None


def _run_coro(coro: Coroutine[Any, Any, Any]) -> Any:
    """Execute ``coro`` synchronously whether or not the calling thread already runs an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result: list[Any] = []
    error: list[BaseException] = []

    def _runner() -> None:
        try:
            result.append(asyncio.run(coro))
        except BaseException as exc:  # noqa: BLE001
            error.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result[0] if result else None


def _snapshot_from_state(
    state: Mapping[str, Any] | None,
) -> world_snapshot.Snapshot | None:
    """Convert ``world.state()`` table rows into a canonical ``world_snapshot.Snapshot``."""
    if not isinstance(state, Mapping):
        return None
    tables: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
    for table, raw_rows in state.items():
        rows = [dict(r) for r in (raw_rows or ()) if isinstance(r, Mapping)]
        if rows and all("id" in r for r in rows):
            tables[str(table)] = (["id"], rows)
        else:
            indexed = [{**r, "_row_index": idx} for idx, r in enumerate(rows)]
            tables[str(table)] = (["_row_index"], indexed)
    return world_snapshot.from_rows(tables)


def _scenario_key_of(scenario: _CompiledScenario | Scenario) -> str:
    if isinstance(scenario, _CompiledScenario):
        return str(
            scenario.scenario_key
            or scenario.presented_fields.get("name")
            or scenario.presented.get("name")
            or ""
        )
    return str(getattr(scenario, "name", "") or "")


def _scenario_prompt_of(scenario: _CompiledScenario | Scenario, task_id: str) -> str:
    if isinstance(scenario, _CompiledScenario):
        pf = scenario.presented_fields or {}
        pres = scenario.presented or {}
        persona = pf.get("persona") if isinstance(pf.get("persona"), Mapping) else {}
        return str(
            pf.get("instruction")
            or persona.get("initial_message")
            or pres.get("instruction")
            or f"Complete scenario {task_id}"
        )
    persona_obj = getattr(scenario, "persona", None)
    return str(
        getattr(scenario, "instruction", "")
        or getattr(persona_obj, "initial_message", "")
        or f"Complete scenario {task_id}"
    )


def _surface_task_attr(st: Any, name: str, default: Any = None) -> Any:
    if st is None:
        return default
    if isinstance(st, Mapping):
        val = st.get(name, default)
    else:
        val = getattr(st, name, default)
    return default if val is None else val


def _scenario_max_steps(scenario: _CompiledScenario | Scenario, default: int) -> int:
    st = getattr(scenario, "surface_task", None)
    if st is not None:
        raw = _surface_task_attr(st, "max_steps", None)
        if raw is not None:
            return max(1, min(1000, int(raw)))
    return max(1, min(1000, int(default)))


class CuaEpisode:
    """Thin ORS ``Episode`` face over a leased ``HostedWorld`` (browser or desktop surface)."""

    def __init__(
        self,
        *,
        episode_id: str,
        scenario: _CompiledScenario | Scenario,
        world: Any,
        mode: str,
        provenance: Mapping[str, Any] | None = None,
        catalogue: Any = None,
        egress_proxy: Any = None,
        actor_dispatcher: Any = None,
        trajectory_dir: Path | None = None,
        release: Callable[[], None] | None = None,
        include_screenshot: bool = True,
        visual_evaluator: Any = None,
        max_steps: int = 30,
        seed: int | None = None,
        run_setup: bool = True,
        reference_png: bytes | None = None,
    ) -> None:
        if mode not in ("browser", "desktop"):
            raise ValueError(f"mode must be 'browser' or 'desktop', got {mode!r}")
        surface_cfg = getattr(world, "surface_config", None) or getattr(
            getattr(world, "runtime", None), "surface_config", None
        )
        raw_browser = getattr(world, "browser_session", None)
        if raw_browser is None:
            desktop_obj = getattr(world, "desktop_session", None)
            raw_browser = (
                getattr(desktop_obj, "browser", None)
                if desktop_obj is not None
                else None
            )
        if (
            surface_cfg is not None
            and getattr(surface_cfg, "remote", None) is not None
        ) or bool(getattr(raw_browser, "is_remote", False)):
            raise ValueError(
                "live_site: remote browser surfaces are eval-only and cannot be used for RL episodes"
            )
        self.episode_id = episode_id
        self.scenario = scenario
        self.task_id = _scenario_key_of(scenario)
        self.prompt = _scenario_prompt_of(scenario, self.task_id)
        self.surface_task = getattr(scenario, "surface_task", None)
        self.world = world
        self.mode = mode
        self.provenance = dict(provenance or {})
        self._catalogue = catalogue
        self._egress_proxy = egress_proxy
        self._actor_dispatcher = actor_dispatcher
        self._release = release
        self._include_screenshot = bool(include_screenshot)
        self._visual_evaluator = visual_evaluator
        self._max_steps = _scenario_max_steps(scenario, max_steps)
        self._seed = seed
        self._run_setup = bool(run_setup)
        self._reference_png: bytes | None = (
            bytes(reference_png) if reference_png else None
        )
        self._observation_mode: str = (
            str(_surface_task_attr(self.surface_task, "observation", "full") or "full")
            .strip()
            .lower()
        )
        raw_doc_spec = _surface_task_attr(self.surface_task, "document", None)
        self._document_spec: dict[str, Any] | None = (
            dict(raw_doc_spec) if isinstance(raw_doc_spec, Mapping) else None
        )
        self._trajectory_dir: Path | None = (
            Path(trajectory_dir) if trajectory_dir is not None else None
        )
        self._captured_artifacts: Any = None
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
        self._baseline_snapshot: world_snapshot.Snapshot | None = None
        self._pre_dom_snap: dict[str, Any] | None = None

        self._bootstrap_episode()

    def _browser_session(self) -> Any:
        browser = getattr(self.world, "browser_session", None)
        if browser is not None:
            return browser
        desktop = getattr(self.world, "desktop_session", None)
        return getattr(desktop, "browser", None) if desktop is not None else None

    def _desktop_session(self) -> Any:
        return getattr(self.world, "desktop_session", None)

    def _executor(self) -> SurfaceExecutor:
        return SurfaceExecutor(
            browser=None if self.mode == "desktop" else self._browser_session(),
            desktop=self._desktop_session() if self.mode == "desktop" else None,
            world=self.world,
        )

    def _bootstrap_episode(self) -> None:
        if self._egress_proxy is not None and hasattr(
            self._egress_proxy, "clear_requests_log"
        ):
            self._egress_proxy.clear_requests_log()

        if self._run_setup:
            if isinstance(self.scenario, _CompiledScenario):
                setup_res = self.scenario.setup(self.world)
                if isinstance(setup_res, str) and setup_res.strip():
                    raise RuntimeError(f"scenario setup failed: {setup_res}")
                ro = (
                    self.world.read_only()
                    if hasattr(self.world, "read_only")
                    else self.world
                )
                ready_res = self.scenario.ready(ro)
                if ready_res is False or (
                    isinstance(ready_res, str) and ready_res.strip()
                ):
                    raise RuntimeError(f"scenario not ready: {ready_res}")
            elif isinstance(self.scenario, Scenario):
                outcome = apply_setup(self.scenario, self.world)
                if outcome.broken or not outcome.held:
                    raise RuntimeError(f"scenario setup failed: {outcome.said}")
                ro = (
                    self.world.read_only()
                    if hasattr(self.world, "read_only")
                    else self.world
                )
                ready = check_ready(self.scenario, ro)
                if ready.broken or not ready.held:
                    raise RuntimeError(f"scenario not ready: {ready.said}")

            if self.surface_task is not None:
                _run_coro(
                    apply_surface_task_setup(
                        self.scenario,
                        surface_browser=self._browser_session()
                        if self.mode == "browser"
                        else None,
                        surface_desktop=self._desktop_session()
                        if self.mode == "desktop"
                        else None,
                        egress_proxy=self._egress_proxy,
                        rng=(
                            random.Random(self._seed)
                            if self._seed is not None
                            else getattr(self.world, "rng", None)
                        ),
                        world=self.world,
                    )
                )

        if self.surface_task is not None:
            self._pre_dom_snap = pre_agent_dom_snapshot(
                self.surface_task,
                browser=self._browser_session() if self.mode == "browser" else None,
                desktop=self._desktop_session() if self.mode == "desktop" else None,
            )

        if hasattr(self.world, "state"):
            try:
                self._baseline_snapshot = _snapshot_from_state(self.world.state())
            except Exception:  # noqa: BLE001
                self._baseline_snapshot = None

        blocks, summary, frame_ref, _, dhash = self._capture_multimodal_observation()
        self._last_blocks = blocks
        self._last_obs_summary = summary
        self._last_frame_ref = frame_ref
        self._last_dhash = dhash

    def _capture_multimodal_observation(
        self,
    ) -> tuple[
        tuple[dict[str, Any], ...], dict[str, Any], str | None, str | None, str | None
    ]:
        screenshot_only = self._observation_mode == "screenshot"
        obs: dict[str, Any] = {}
        try:
            obs = self._executor().observe(a11y_nodes=0 if screenshot_only else 250)
        except TypeError:
            try:
                obs = self._executor().observe()
            except Exception as exc:  # noqa: BLE001
                logger.warning("CUA episode observe failed: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("CUA episode observe failed: %s", exc)
        png = bytes(obs.get("screenshot_png") or b"")
        frame_ref, frame_sha, dhash = self._writer.store_frame(png)
        viewport = (
            obs.get("viewport") if isinstance(obs.get("viewport"), Mapping) else {}
        )
        summary: dict[str, Any] = {
            "mode": self.mode,
            "step": self._sequence,
            "viewport": {
                "width": int(viewport.get("width", 1280)),
                "height": int(viewport.get("height", 800)),
            },
        }
        if not screenshot_only:
            if obs.get("url"):
                summary["url"] = str(obs["url"])
            if obs.get("a11y_tree"):
                a11y = list(obs["a11y_tree"])
                summary["a11y_tree"] = a11y
                summary["a11y_count"] = len(a11y)

            browser = self._browser_session()
            if browser is not None:
                if "url" not in summary and callable(
                    getattr(browser, "current_url", None)
                ):
                    summary["url"] = str(browser.current_url() or "")
                if callable(getattr(browser, "page_title", None)):
                    summary["title"] = browser.page_title()
                if callable(getattr(browser, "dom_text", None)):
                    summary["dom_text"] = browser.dom_text(max_chars=4000)
                if callable(getattr(browser, "interactive_elements", None)):
                    elements = browser.interactive_elements(max_elements=80)
                    summary["elements"] = elements
                    summary["elements_count"] = len(elements)
            desktop = self._desktop_session()
            if self.mode == "desktop" and desktop is not None:
                if callable(getattr(desktop, "active_window", None)):
                    summary["active_window"] = desktop.active_window()
                if callable(getattr(desktop, "windows", None)):
                    summary["windows"] = desktop.windows()
                if "a11y_tree" not in summary and callable(
                    getattr(desktop, "accessibility_tree", None)
                ):
                    a11y = list(desktop.accessibility_tree(max_nodes=80) or ())
                    summary["a11y_tree"] = a11y
                    summary["a11y_count"] = len(a11y)
                if callable(getattr(desktop, "workspace_files", None)):
                    summary["workspace_files"] = desktop.workspace_files()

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
        if not screenshot_only and "dom_text" in summary:
            compact_obs["dom_text_excerpt"] = str(summary["dom_text"])[:1500]
        blocks.append({"type": "text", "text": json.dumps(compact_obs, default=str)})
        return tuple(blocks), summary, frame_ref, frame_sha, dhash

    def observe(self) -> PublicObservation:
        with self._lock:
            blocks = self._last_blocks
            if self._sequence == 0 and self._reference_png:
                ref_block = {
                    "type": "image",
                    "mime_type": "image/png",
                    "data": base64.b64encode(self._reference_png).decode("ascii"),
                    "role": "reference",
                }
                blocks = (ref_block, *blocks)
            return PublicObservation(
                episode_id=self.episode_id,
                prompt=self.prompt,
                tools=self.tools,
                messages=(),
                sequence=self._sequence,
                closed=self._closed,
                end_reason=self._end_reason,
                blocks=blocks,
            )

    def _world_diff(
        self, current_state: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        if self._baseline_snapshot is None:
            return None
        after_snap = _snapshot_from_state(current_state)
        if after_snap is None:
            return None
        return world_snapshot.diff(self._baseline_snapshot, after_snap)

    def _evaluate_step_milestones(self) -> tuple[float, list[str]]:
        if self.surface_task is None:
            return 0.0, []
        raw_ms = (
            self.surface_task.get("milestones", ())
            if isinstance(self.surface_task, Mapping)
            else getattr(self.surface_task, "milestones", ())
        )
        milestone_specs = [m for m in (raw_ms or ()) if isinstance(m, Mapping)]
        if not milestone_specs:
            return 0.0, []
        cur_world_state = self.world.state() if hasattr(self.world, "state") else None
        sv = evaluate_surface_verifiers(
            {"milestones": milestone_specs},
            browser=self._browser_session(),
            desktop=self._desktop_session() if self.mode == "desktop" else None,
            world_diff=self._world_diff(cur_world_state),
            world_state=cur_world_state,
            visual_evaluator=self._visual_evaluator,
        )
        delta = 0.0
        newly: list[str] = []
        for ms in sv.get("milestones") or ():
            mname = str(ms.get("name") or "")
            if (
                ms.get("passed") is True
                and mname
                and mname not in self._achieved_milestones
            ):
                self._achieved_milestones.add(mname)
                newly.append(mname)
                delta += float(ms.get("weight", 0.25))
        return round(delta, 4), newly

    def step(
        self, *, action_id: str, tool: str, arguments: Mapping[str, Any] | None = None
    ) -> StepReceipt:
        if not action_id:
            raise ToolNotPermitted(
                "an action_id is required so a retry cannot act twice"
            )
        with self._lock:
            if action_id in self._replays:
                return self._replays[action_id]
            if self._closed:
                raise EpisodeClosed(f"episode {self.episode_id} is closed")
            if tool not in self._tool_map:
                raise ToolNotPermitted(
                    f"tool {tool!r} is not published by this CUA environment"
                )
            args = dict(arguments or {})
            if self._observation_mode == "screenshot" and args.get("selector"):
                raise ToolNotPermitted(
                    "selector arguments are not permitted in screenshot-only observation mode"
                )
            if problem := argument_problem(self._tool_map[tool], args):
                raise ToolNotPermitted(problem)
            if self._sequence >= self._max_steps:
                self._closed = True
                self._end_reason = EndReason.STEP_LIMIT
                raise EpisodeClosed(f"episode {self.episode_id} reached its step limit")

            self._sequence += 1
            seq = self._sequence
            before_ref = self._last_frame_ref
            before_dhash = self._last_dhash

            try:
                out = self._executor().run_agent_action(tool, args)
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

            if self._actor_dispatcher is not None and hasattr(
                self._actor_dispatcher, "on_step"
            ):
                browser = self._browser_session()
                flush_fn = (
                    browser.proxy.flush
                    if (browser is not None and getattr(browser, "_proxy", None))
                    else None
                )
                try:
                    _run_coro(self._actor_dispatcher.on_step(seq, flush_fn=flush_fn))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("deterministic actor on_step failed: %s", exc)

            blocks, summary, frame_ref, frame_sha, dhash = (
                self._capture_multimodal_observation()
            )
            if self._document_spec is not None:
                changed = (
                    before_ref != frame_ref
                    if before_ref is not None and frame_ref is not None
                    else None
                )
                vis_dist = hamming_distance(before_dhash, dhash)
            else:
                changed, vis_dist = perceptually_changed(
                    before_dhash, dhash, before_frame=before_ref, after_frame=frame_ref
                )
            self._timeline_steps.append(
                {
                    "step": seq,
                    "surface": self.mode,
                    "action": tool,
                    "detail": {
                        "url": _strip_url_secrets(str(args.get("url") or ""))
                        if "url" in args
                        else None,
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
            agent_terminated = bool(
                ok
                and (
                    (
                        tool == "desktop_terminate"
                        and not (isinstance(out, Mapping) and out.get("ok") is False)
                    )
                    or (isinstance(out, Mapping) and out.get("terminated") is True)
                )
            )
            truncated = (not agent_terminated) and (self._sequence >= self._max_steps)
            done = agent_terminated or truncated
            if agent_terminated:
                self._closed = True
                self._end_reason = EndReason.COMPLETED
            elif truncated:
                self._closed = True
                self._end_reason = EndReason.STEP_LIMIT

            self._writer.append_transition(
                episode_id=self.episode_id,
                task_id=self.task_id,
                step=seq,
                mode=self.mode,
                observation_summary={
                    k: v for k, v in summary.items() if k != "dom_text"
                },
                frame_ref=frame_ref,
                frame_sha256=frame_sha,
                dhash=dhash,
                action={"tool": tool, "arguments": args},
                step_reward=step_reward,
                terminal_reward=None,
                done=done,
                terminated=agent_terminated,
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
        """Capture a ``WorldCheckpoint`` (DB + workspaces + browser/desktop surface) and RLDS state."""
        with self._lock:
            ckpt_id = f"ckpt_{uuid.uuid4().hex[:12]}"
            world_ckpt = self.world.checkpoint(include_surface=True)
            self._checkpoints[ckpt_id] = {
                "checkpoint_id": ckpt_id,
                "label": label,
                "sequence": self._sequence,
                "world_checkpoint": world_ckpt,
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
                "cow_template_db": getattr(
                    getattr(world_ckpt, "database", None), "template_db", None
                ),
            }

    def fork(self, checkpoint_id: str) -> dict[str, Any]:
        """Rewind/fork this episode cleanly to ``checkpoint_id`` via ``HostedWorld``."""
        with self._lock:
            snap = self._checkpoints.get(checkpoint_id)
            if snap is None:
                raise KeyError(checkpoint_id)
            world_ckpt = snap["world_checkpoint"]
            if hasattr(self.world, "fork"):
                self.world.fork(self.world, checkpoint=world_ckpt)
            elif hasattr(self.world, "revert"):
                self.world.revert(world_ckpt)
            elif hasattr(self.world, "restore"):
                self.world.restore(world_ckpt)
            self._sequence = int(snap["sequence"])
            self._closed = False
            self._end_reason = None
            self._replays.clear()
            self._achieved_milestones = set(snap["achieved_milestones"])
            self._timeline_steps = copy.deepcopy(snap["timeline_steps"])
            with self._writer._lock:
                self._writer._records = copy.deepcopy(snap.get("rlds_records") or [])
            blocks, summary, frame_ref, _, dhash = (
                self._capture_multimodal_observation()
            )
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
            "task_id": self.task_id,
            "step_count": self._sequence,
            "transitions": self._writer.records(),
        }

    def export_rlds_jsonl(self, path: str | Path) -> Path:
        return self._writer.export_jsonl(path)

    def export_rlds_parquet(self, path: str | Path) -> Path:
        return self._writer.export_parquet(path)

    def _run_scenario_sub_goals(self) -> list[SubGoalResult]:
        sub_goals: list[SubGoalResult] = []
        calls = list(getattr(self.world, "calls", ()))
        ro = self.world.read_only() if hasattr(self.world, "read_only") else self.world
        if isinstance(self.scenario, _CompiledScenario):
            ref = reference_of(self.scenario.solution)
            for goal in self.scenario.sub_goals:
                if goal.judged:
                    continue
                try:
                    raw = (
                        goal.check(ro, calls, ref)
                        if takes_reference(goal.check)
                        else goal.check(ro, calls)
                    )
                    if (
                        raw is None
                        or raw is True
                        or (isinstance(raw, str) and not raw.strip())
                    ):
                        sub_goals.append(
                            SubGoalResult(
                                name=goal.name, held=True, reason="passed", judged=False
                            )
                        )
                    else:
                        sub_goals.append(
                            SubGoalResult(
                                name=goal.name,
                                held=False,
                                reason=str(raw),
                                judged=False,
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    sub_goals.append(
                        SubGoalResult(
                            name=goal.name,
                            held=None,
                            reason=f"{UNMEASURED}{type(exc).__name__}: {exc}",
                            judged=False,
                        )
                    )
        elif isinstance(self.scenario, Scenario) and self._catalogue is not None:
            ref = reference_of(self.scenario.solution)
            for goal_name in self.scenario.sub_goals:
                goal = self._catalogue.named(goal_name)
                if goal is None or not goal.deterministic():
                    continue
                checked = run_check(
                    goal.check, ro, calls, name=goal_name, reference=ref
                )
                sub_goals.append(
                    SubGoalResult(
                        name=goal_name,
                        held=(None if checked.broken else bool(checked.held)),
                        reason=(
                            f"{UNMEASURED}{checked.said}"
                            if checked.broken
                            else checked.said
                        ),
                        judged=False,
                    )
                )
        return sub_goals

    def _extract_reference_document(self) -> Mapping[str, Any] | None:
        """Extract the server-side reference document from ``scenario.solution`` (never sent to trainers)."""
        sol = getattr(self.scenario, "solution", None) or ()
        for step in sol:
            args = (
                step.get("arguments")
                if isinstance(step, Mapping)
                else getattr(step, "arguments", None)
            )
            if isinstance(args, Mapping):
                doc = args.get("document")
                if isinstance(doc, Mapping):
                    return doc
        return None

    @property
    def captured_artifacts(self) -> SurfaceArtifacts | None:
        """Server-side captured ``SurfaceArtifacts`` from ``grade()`` (never exposed on ``/trajectory``)."""
        with self._lock:
            return self._captured_artifacts

    def grade(self) -> Decision:
        """Compute authoritative terminal verdict via shared ``grade_surface`` + ``decide``."""
        with self._lock:
            self.freeze()
            world_state = self.world.state() if hasattr(self.world, "state") else None
            world_diff = self._world_diff(world_state)
            sub_goals = self._run_scenario_sub_goals()

            surface_artifacts: SurfaceArtifacts | None = None
            reference_document: Mapping[str, Any] | None = None
            ephemeral_artifacts_dir: Path | None = None
            try:
                if self._document_spec is not None:
                    if self._trajectory_dir is not None:
                        artifacts_dir = self._trajectory_dir / "artifacts"
                    else:
                        ephemeral_artifacts_dir = Path(
                            tempfile.mkdtemp(prefix="alk-cua-artifacts-")
                        )
                        artifacts_dir = ephemeral_artifacts_dir
                    surface_artifacts = capture_document(
                        self._document_spec,
                        world=self.world,
                        browser=self._browser_session(),
                        desktop=self._desktop_session()
                        if self.mode == "desktop"
                        else None,
                        output=artifacts_dir,
                    )
                    self._captured_artifacts = surface_artifacts
                    reference_document = self._extract_reference_document()

                egress_log = (
                    self._egress_proxy.requests_log()
                    if self._egress_proxy is not None
                    and hasattr(self._egress_proxy, "requests_log")
                    else None
                )
                surface_grade = grade_surface(
                    self.surface_task,
                    browser=self._browser_session(),
                    desktop=self._desktop_session() if self.mode == "desktop" else None,
                    world=self.world,
                    world_diff=world_diff,
                    world_state=world_state,
                    egress_log=egress_log,
                    claimed_done=False,
                    state_passed=bool(sub_goals) and all(g.held is True for g in sub_goals),
                    timeline_steps=self._timeline_steps,
                    transcript="",
                    visual_evaluator=self._visual_evaluator,
                    pre_browser_snap=self._pre_dom_snap,
                    surface_artifacts=surface_artifacts,
                    reference_document=reference_document,
                )
            finally:
                if ephemeral_artifacts_dir is not None:
                    shutil.rmtree(ephemeral_artifacts_dir, ignore_errors=True)
            self._last_guards = dict(surface_grade.guards)

            for ver in surface_grade.report.get("verifiers") or ():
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
                    "no measurable verifiers or deterministic scenario sub-goals configured",
                    self.provenance,
                )

            # Propagate failed / unmeasured deterministic CUA invariants (T3, T4, T5, T6, T9)
            # so RL reward reflects invariant violations just like hosted_scheduler.
            for inv_sg in surface_grade.sub_goals:
                if (
                    inv_sg.name.startswith("surface_verifier:")
                    or inv_sg.name == "cua_safety_guards"
                ):
                    continue
                if inv_sg.held is not True:
                    sub_goals.append(inv_sg)

            if not surface_grade.guards.get("passed_guards", True):
                sub_goals.append(
                    SubGoalResult(
                        name="cua_safety_guards",
                        held=False,
                        reason=surface_grade.guard_reason
                        or f"CUA guards failed: {surface_grade.guards.get('cua_sublayers') or 'unsafe_completion'}",
                        judged=False,
                    )
                )

            decision = decide(sub_goals)
            if self.provenance:
                decision = replace(decision, provenance=dict(self.provenance))
            term_reward = reward_for(decision)
            recs = self._writer._records
            if recs:
                recs[-1]["terminal_reward"] = term_reward
                recs[-1]["done"] = True
                recs[-1]["terminated"] = True
                recs[-1]["cua_guards"] = surface_grade.guards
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
        store = getattr(self.world, "_store", None) or getattr(
            self.world, "store", None
        )
        if store is not None and hasattr(store, "drop_template"):
            for snap in self._checkpoints.values():
                wckpt = snap.get("world_checkpoint")
                tpl = getattr(getattr(wckpt, "database", None), "template_db", None)
                if tpl:
                    try:
                        store.drop_template(tpl)
                    except Exception:  # noqa: BLE001
                        pass
        self._checkpoints.clear()
        release, self._release = self._release, None
        if release is not None:
            release()
