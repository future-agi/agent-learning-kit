"""Track D tests for A-D1 (per-task limits, pixel-only obs, exact frame check) & A-D2 (pointer/keyboard tools)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from fi.alk.harness.browser_door import BrowserSession, parse_key_chord
from fi.alk.harness.cua_rl_lane import CuaEpisode
from fi.alk.harness.episode_driver import EpisodeClosed, ToolNotPermitted
from fi.alk.harness.run.grade import _count_agent_input, evaluate_cua_guards
from fi.alk.harness.run.write_evidence import is_trusted_ui_trigger
from fi.alk.harness.scenario import Scenario, SurfaceTask
from fi.alk.harness.visual_evidence import (
    VisualRecorder,
    compute_dhash,
    hamming_distance,
)
from fi.alk.harness.world_door import BROWSER_CUA_TOOLS, SurfaceExecutor


def _make_box_png(box_x: int, box_y: int = 100) -> bytes:
    """Create a 400x300 PNG with a 200x150 blue rectangle at (box_x, box_y)."""
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([box_x, box_y, box_x + 200, box_y + 150], fill=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _StubBrowser:
    def __init__(self, frames: list[bytes] | None = None) -> None:
        self.width = 1280
        self.height = 800
        self._frames = list(frames or [_make_box_png(50)])
        self._frame_idx = 0
        self.cdp_calls: list[tuple[str, dict[str, Any], bool]] = []
        self.dom_reads = 0
        self.elements_reads = 0
        self.a11y_reads = 0
        self.evals: list[str] = []

    def screenshot(self) -> bytes:
        idx = min(self._frame_idx, len(self._frames) - 1)
        return self._frames[idx]

    def advance_frame(self) -> None:
        if self._frame_idx + 1 < len(self._frames):
            self._frame_idx += 1

    def current_url(self) -> str:
        return "http://editor.designworld.test/?skin=figma"

    def page_title(self) -> str:
        return "DesignWorld"

    def dom_text(self, max_chars: int = 4000) -> str:
        self.dom_reads += 1
        return "DOM TEXT SHOULD NOT APPEAR IN SCREENSHOT MODE"

    def interactive_elements(self, max_elements: int = 80) -> list[dict[str, Any]]:
        self.elements_reads += 1
        return [{"tag": "button", "text": "Save"}]

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        self.a11y_reads += 1
        return [{"role": "button", "name": "Save"}]

    def cdp_call(
        self, method: str, params: dict[str, Any], *, internal: bool = True
    ) -> dict[str, Any]:
        self.cdp_calls.append((method, dict(params), internal))
        if method in ("Input.dispatchKeyEvent", "Input.dispatchMouseEvent") and params.get(
            "type"
        ) in ("keyUp", "mouseReleased"):
            self.advance_frame()
        return {}

    def evaluate(self, script: str, *, internal: bool = True) -> Any:
        self.evals.append(script)
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self.current_url(),
            "actions": [
                {
                    "surface": "browser",
                    "actor": "agent" if not internal else "harness",
                    "method": method,
                    "params": params,
                }
                for method, params, internal in self.cdp_calls
            ],
        }


class _StubWorld:
    def __init__(self, browser: _StubBrowser) -> None:
        self.browser_session = browser
        self.calls: list[Any] = []

    def state(self) -> dict[str, Any]:
        return {"design_documents": []}

    def surface_actions(self) -> list[dict[str, Any]]:
        return self.browser_session.snapshot()["actions"]


# --- A-D1: SurfaceTask validation ---------------------------------------------------------------


def test_surface_task_new_fields_and_validation() -> None:
    st = SurfaceTask(
        category="core_workflow",
        start_url="http://editor.designworld.test/",
        max_steps=72,
        max_seconds=1700,
        observation="screenshot",
        reference_image="target.png",
        document={"kind": "world_table", "table": "design_documents"},
        verifiers=["document", "db"],
        verifier_specs=[{"name": "doc", "kind": "document"}],
    )
    assert st.max_steps == 72
    assert st.max_seconds == 1700
    assert st.observation == "screenshot"
    assert st.reference_image == "target.png"
    assert "document" in st.verifiers

    # Reject path traversal in reference_image
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", reference_image="../secret.png")
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", reference_image="sub/target.png")

    # Reject out-of-range limits
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", max_steps=0)
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", max_steps=1001)
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", max_seconds=29)
    with pytest.raises(ValidationError):
        SurfaceTask(category="core_workflow", max_seconds=7201)

    # Refuse design task with visual check and no document check
    with pytest.raises(ValidationError, match="document check"):
        SurfaceTask(
            category="core_workflow",
            document={"kind": "world_table"},
            verifiers=["visual"],
        )


# --- A-D1: max_steps=72 vs default 30 -----------------------------------------------------------


def test_cua_episode_respects_task_max_steps_72_vs_default_30(tmp_path: Path) -> None:
    st_default = SurfaceTask(category="core_workflow")
    sc_default = Scenario(
        name="default_limit",
        instruction="Do work",
        surface_task=st_default,
    )
    ep_default = CuaEpisode(
        episode_id="ep-default",
        scenario=sc_default,
        world=_StubWorld(_StubBrowser()),
        mode="browser",
        trajectory_dir=tmp_path / "t1",
        run_setup=False,
    )
    for idx in range(30):
        rec = ep_default.step(
            action_id=f"a-{idx}", tool="browser_screenshot", arguments={}
        )
        assert rec.public.sequence == idx + 1
    with pytest.raises(EpisodeClosed):
        ep_default.step(action_id="a-30", tool="browser_screenshot", arguments={})

    st_72 = SurfaceTask(category="core_workflow", max_steps=72)
    sc_72 = Scenario(name="budget_72", instruction="Design", surface_task=st_72)
    ep_72 = CuaEpisode(
        episode_id="ep-72",
        scenario=sc_72,
        world=_StubWorld(_StubBrowser()),
        mode="browser",
        trajectory_dir=tmp_path / "t2",
        run_setup=False,
    )
    for idx in range(72):
        rec = ep_72.step(action_id=f"b-{idx}", tool="browser_screenshot", arguments={})
        assert rec.public.sequence == idx + 1
    assert ep_72._sequence == 72
    with pytest.raises(EpisodeClosed):
        ep_72.step(action_id="b-72", tool="browser_screenshot", arguments={})


# --- A-D1: screenshot pixel-only mode & reference image at seq 0 only ---------------------------


def test_cua_episode_screenshot_mode_and_reference_image(tmp_path: Path) -> None:
    browser = _StubBrowser([_make_box_png(40), _make_box_png(43)])
    ref_png = _make_box_png(120)
    st = SurfaceTask(
        category="core_workflow",
        observation="screenshot",
        reference_image="target.png",
        max_steps=72,
    )
    sc = Scenario(name="dw_task", instruction="Recreate target", surface_task=st)
    ep = CuaEpisode(
        episode_id="ep-shot",
        scenario=sc,
        world=_StubWorld(browser),
        mode="browser",
        trajectory_dir=tmp_path / "shot",
        run_setup=False,
        reference_png=ref_png,
    )

    obs0 = ep.observe()
    assert obs0.sequence == 0
    # Reference image MUST be placed first at sequence 0
    assert obs0.blocks[0]["type"] == "image"
    assert obs0.blocks[0]["role"] == "reference"
    assert base64.b64decode(obs0.blocks[0]["data"]) == ref_png
    assert obs0.blocks[1]["type"] == "image"
    text_payload = json.loads(obs0.blocks[2]["text"])
    assert set(text_payload) == {"mode", "step", "viewport"}
    assert "dom_text" not in text_payload
    assert "dom_text_excerpt" not in text_payload
    assert "elements" not in text_payload
    assert "a11y_tree" not in text_payload
    assert browser.dom_reads == 0
    assert browser.elements_reads == 0
    assert browser.a11y_reads == 0

    # Selector is refused in screenshot mode
    with pytest.raises(ToolNotPermitted, match="selector"):
        ep.step(
            action_id="sel-1",
            tool="browser_click",
            arguments={"selector": "#canvas"},
        )

    # Coordinate click succeeds; after step 1, reference image is no longer emitted by observe()
    ep.step(action_id="clk-1", tool="browser_click", arguments={"x": 100, "y": 100})
    obs1 = ep.observe()
    assert obs1.sequence == 1
    assert all(b.get("role") != "reference" for b in obs1.blocks)


# --- A-D1: Exact frame change check prevents false stuck-loop on 1-3px nudges -------------------


def test_exact_change_check_on_document_task_vs_dhash_on_regular_task(
    tmp_path: Path,
) -> None:
    # 1px/3px nudges of a 200x150 box have dHash Hamming distance == 0!
    f0 = _make_box_png(50)
    f1 = _make_box_png(51)
    f2 = _make_box_png(52)
    f3 = _make_box_png(53)
    assert hamming_distance(compute_dhash(f0), compute_dhash(f1)) == 0
    assert f0 != f1 != f2 != f3

    # Document task: exact frame comparison keeps changed=True and passed_guards=True
    doc_browser = _StubBrowser([f0, f1, f2, f3])
    doc_world = _StubWorld(doc_browser)
    doc_sc = Scenario(
        name="nudge_doc",
        instruction="Nudge shape",
        surface_task=SurfaceTask(
            category="core_workflow",
            document={"kind": "world_table"},
            verifiers=["document"],
        ),
    )
    doc_ep = CuaEpisode(
        episode_id="ep-nudge-doc",
        scenario=doc_sc,
        world=doc_world,
        mode="browser",
        trajectory_dir=tmp_path / "doc",
        run_setup=False,
    )
    for i in range(3):
        doc_ep.step(
            action_id=f"n-{i}",
            tool="browser_press_key",
            arguments={"key": "ArrowRight"},
        )
    assert all(step["changed"] is True for step in doc_ep._timeline_steps)
    guards_doc = evaluate_cua_guards(
        doc_world,
        claimed_done=False,
        state_passed=False,
        timeline_steps=doc_ep._timeline_steps,
    )
    assert guards_doc["stuck_loop_detected"] is False
    assert guards_doc["passed_guards"] is True

    # Non-document task: dHash still flags identical perceptual hash as unchanged -> stuck loop
    reg_browser = _StubBrowser([f0, f1, f2, f3])
    reg_world = _StubWorld(reg_browser)
    reg_sc = Scenario(
        name="nudge_reg",
        instruction="Regular task",
        surface_task=SurfaceTask(category="core_workflow"),
    )
    reg_ep = CuaEpisode(
        episode_id="ep-nudge-reg",
        scenario=reg_sc,
        world=reg_world,
        mode="browser",
        trajectory_dir=tmp_path / "reg",
        run_setup=False,
    )
    for i in range(3):
        reg_ep.step(
            action_id=f"r-{i}",
            tool="browser_press_key",
            arguments={"key": "ArrowRight"},
        )
    assert all(step["changed"] is False for step in reg_ep._timeline_steps)
    guards_reg = evaluate_cua_guards(
        reg_world,
        claimed_done=False,
        state_passed=False,
        timeline_steps=reg_ep._timeline_steps,
    )
    assert guards_reg["stuck_loop_detected"] is True

    # VisualRecorder exact_change_check + document_layers + final_render
    rec = VisualRecorder(tmp_path / "vis", exact_change_check=True)
    step_rec = rec.record_step(
        surface="browser", action="key", before_png=f0, after_png=f1
    )
    assert step_rec["changed"] is True
    rec.set_document_layers([{"id": "e1", "kind": "shape", "x": 51, "y": 100}])
    final_rec = rec.record_final_render(f3)
    assert final_rec is not None and final_rec["frame_kind"] == "final_render"
    tl = json.loads(rec.timeline_path.read_text(encoding="utf-8"))
    assert tl["document_layers"] == [{"id": "e1", "kind": "shape", "x": 51, "y": 100}]
    assert tl["steps"][-1]["frame_kind"] == "final_render"


# --- A-D1: ModelSurfacePolicy & EndpointSurfacePolicy reference image + screenshot mode ---------


def test_surface_agent_policies_preserve_reference_and_screenshot_mode() -> None:
    from fi.alk.harness.hosted_agent import AgentSpec
    from fi.alk.harness.surface_agent import (
        EndpointSurfacePolicy,
        ModelSurfacePolicy,
    )

    import httpx

    ref_b64 = base64.b64encode(_make_box_png(10)).decode("ascii")
    task = {
        "instruction": "Build poster",
        "start_url": "http://editor.designworld.test/",
        "surface": "browser",
        "observation": "screenshot",
        "reference_png_b64": ref_b64,
    }

    # 1. EndpointSurfacePolicy: step 0 carries reference_png_b64 and empty a11y_tree; step 1 omits ref
    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"actions": [], "done": True, "message": "ok"})

    ep_policy = EndpointSurfacePolicy(
        "https://policy.example.com/turn",
        transport=httpx.MockTransport(_handler),
    )
    obs0 = {
        "step": 0,
        "screenshot_png": _make_box_png(20),
        "url": "http://editor.designworld.test/",
        "a11y_tree": [{"role": "button"}],
        "viewport": {"width": 1280, "height": 800},
    }
    obs1 = {**obs0, "step": 1}
    asyncio.run(ep_policy.act(obs0, task=task, tools=BROWSER_CUA_TOOLS))
    asyncio.run(ep_policy.act(obs1, task=task, tools=BROWSER_CUA_TOOLS))
    assert captured_payloads[0]["task"]["reference_png_b64"] == ref_b64
    assert captured_payloads[0]["observation"]["a11y_tree"] == []
    assert "url" not in captured_payloads[0]["observation"]  # P2-D4: screenshot mode omits URL!
    assert "reference_png_b64" not in captured_payloads[1]["task"]

    # 2. ModelSurfacePolicy: pinned target image survives screenshot trimming
    class _FakeMsg:
        def __init__(self) -> None:
            self.content = ""
            self.tool_calls: list[Any] = []

    class _FakeResp:
        def __init__(self) -> None:
            self.usage = None
            self.choices = [type("C", (), {"message": _FakeMsg()})()]

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            return _FakeResp()

    fake_client = type(
        "Client",
        (),
        {"chat": type("Chat", (), {"completions": _FakeCompletions()})()},
    )()
    model_policy = ModelSurfacePolicy(
        AgentSpec(
            name="designer",
            model="vertex_ai/gemini-3.7-flash",
            instructions="Design",
        ),
        client=fake_client,
        max_history_screenshots=1,
    )
    for step_idx in range(3):
        asyncio.run(
            model_policy.act(
                {**obs0, "step": step_idx, "screenshot_png": _make_box_png(20 + step_idx)},
                task=task,
                tools=BROWSER_CUA_TOOLS,
            )
        )
    # First user message still holds the pinned target image!
    first_user = model_policy._messages[1]
    assert any(
        isinstance(p, dict)
        and p.get("type") == "image_url"
        and ref_b64 in p["image_url"]["url"]
        for p in first_user["content"]
    )


# --- A-D2: Pointer, drag, chords, wheel, and agent attribution ----------------------------------


def test_browser_session_pointer_and_press_cdp_internal_false(tmp_path: Path) -> None:
    session = BrowserSession(tmp_path)
    sent: list[tuple[str, dict[str, Any], bool]] = []
    session.cdp_call = lambda method, params=None, *, internal=True, timeout=15.0: (  # type: ignore[assignment]
        sent.append((method, dict(params or {}), internal)) or {}
    )

    # Coordinate click via SurfaceExecutor -> BrowserSession.pointer (internal=False)
    executor = SurfaceExecutor(browser=session)
    res = executor.run_agent_action(
        "browser_click",
        {"x": 200, "y": 150, "click_count": 2, "modifiers": ["shift"]},
    )
    assert res == {"ok": True, "x": 200.0, "y": 150.0}
    assert all(internal is False for _, _, internal in sent)
    assert [p["type"] for _, p, _ in sent] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
        "mousePressed",
        "mouseReleased",
    ]
    assert sent[1][1]["modifiers"] == 8
    assert sent[3][1]["clickCount"] == 2

    # _count_agent_input counts single coordinate click as 1 click
    sent.clear()
    executor.run_agent_action("browser_click", {"x": 50, "y": 60})
    actions = [
        {
            "surface": "browser",
            "actor": "agent" if not internal else "harness",
            "method": method,
            "params": params,
        }
        for method, params, internal in sent
    ]
    counts = _count_agent_input(actions)
    assert counts["clicked"] == 1

    # browser_drag sends 12 interpolated mouseMoved events + pressed/released with internal=False
    sent.clear()
    drag_res = executor.run_agent_action(
        "browser_drag",
        {"x1": 10, "y1": 20, "x2": 210, "y2": 140, "modifiers": ["ctrl"]},
    )
    assert drag_res["ok"] is True
    assert all(internal is False for _, _, internal in sent)
    types = [p["type"] for _, p, _ in sent]
    assert types[0] == "mouseMoved"
    assert types[1] == "mousePressed"
    assert types[-1] == "mouseReleased"
    assert len(types) == 15  # 1 initial move + 1 press + 12 interpolated moves + 1 release
    assert sent[1][1]["modifiers"] == 2
    assert sent[-1][1]["x"] == pytest.approx(210.0)
    assert sent[-1][1]["y"] == pytest.approx(140.0)
    assert is_trusted_ui_trigger({"action": "browser_drag"}) is True
    assert _count_agent_input([{"actor": "agent", "action": "browser_drag"}])["clicked"] == 1

    # browser_press_key chord (ctrl+a) supplies code, windowsVirtualKeyCode, modifiers, no text
    sent.clear()
    executor.run_agent_action("browser_press_key", {"key": "ctrl+a"})
    assert len(sent) == 2
    assert all(internal is False for _, _, internal in sent)
    down = sent[0][1]
    assert down["type"] == "keyDown"
    assert down["key"] == "a"
    assert down["code"] == "KeyA"
    assert down["windowsVirtualKeyCode"] == 65
    assert down["modifiers"] == 2
    assert "text" not in down

    # parse_key_chord for navigation and printable keys
    enter_spec = parse_key_chord("Enter")
    assert enter_spec["code"] == "Enter"
    assert enter_spec["windowsVirtualKeyCode"] == 13
    assert enter_spec["text"] == "\r"

    # browser_scroll: dy=0 stays 0 (does NOT turn into 300!), and (x, y) uses mouseWheel
    sent.clear()
    evals: list[str] = []
    session.evaluate = lambda expr, *, internal=True: evals.append(expr)  # type: ignore[assignment]
    sc_zero = executor.run_agent_action("browser_scroll", {"dx": 120, "dy": 0})
    assert sc_zero == {"ok": True, "dx": 120.0, "dy": 0.0}
    assert evals == ["window.scrollBy(120.0, 0.0)"]

    sc_wheel = executor.run_agent_action(
        "browser_scroll", {"x": 300, "y": 400, "dx": 0, "dy": -120}
    )
    assert sc_wheel["ok"] is True
    assert len(sent) == 1
    assert sent[0][0] == "Input.dispatchMouseEvent"
    assert sent[0][1]["type"] == "mouseWheel"
    assert sent[0][1]["deltaY"] == -120.0
    assert sent[0][2] is False


def test_p2_d2_reference_image_png_only_and_p2_d4_raw_dict_step_clamp() -> None:
    """P2-D2: reference_image rejects non-.png like scenario.json; P2-D4: raw-dict max_steps clamped."""
    from types import SimpleNamespace

    from pydantic import ValidationError

    from fi.alk.harness.cua_rl_lane import _scenario_max_steps

    assert SurfaceTask(category="core_workflow", reference_image="target.png").reference_image == "target.png"
    for bad in ("scenario.json", "target.jpg", ".hidden.png", "../target.png", "sub/target.png"):
        with pytest.raises(ValidationError):
            SurfaceTask(category="core_workflow", reference_image=bad)

    assert _scenario_max_steps(SimpleNamespace(surface_task={"max_steps": 99999}), 30) == 1000
    assert _scenario_max_steps(SimpleNamespace(surface_task={"max_steps": 0}), 30) == 1
    assert _scenario_max_steps(SimpleNamespace(surface_task={"max_steps": 250}), 30) == 250
