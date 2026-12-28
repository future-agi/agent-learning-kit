"""Tests for Desktop CUA get_screen_size, terminate (no self-report), run_command rejection, and 3 reference tasks."""

from __future__ import annotations

import io
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import desktop_door
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.desktop_tasks import (
    CALC_OUTPUT_FILENAME,
    DESKTOP_CUA_PACK_ID,
    DESKTOP_CUA_TASKS,
    EXAMPLE_TEST_URL,
    TERMINAL_OUTPUT_FILENAME,
    LocalExampleTestServer,
    build_minimal_ods_bytes,
    desktop_cua_splits,
    get_desktop_cua_task,
    list_desktop_cua_tasks,
    parse_a1_cell_ref,
    read_ods_cell_value,
    verify_desktop_task,
)
from fi.alk.harness.terminal_verdict import Status


# --- DesktopSession: get_screen_size, terminate, and run_command refusal -------------


def test_desktop_get_screen_size_live_geometry_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_screen_size returns WxH from live Xvfb geometry (xdotool) or configured fallback."""
    ds = DesktopSession(tmp_path / "desk", width=1024, height=768, start_browser=False)
    try:
        # 1. Fallback to configured geometry when Xvfb / xdotool is not running
        res_fallback = ds.execute_action({"action": "get_screen_size"})
        assert res_fallback["ok"] is True
        assert res_fallback["action"] == "get_screen_size"
        assert res_fallback["size"] == "1024x768"
        assert res_fallback["width"] == 1024
        assert res_fallback["height"] == 768

        # 2. Live display geometry returned by xdotool getdisplaygeometry
        ds._display_num = 195
        monkeypatch.setattr(
            desktop_door.shutil, "which", lambda name: f"/usr/bin/{name}"
        )
        monkeypatch.setattr(
            desktop_door.subprocess,
            "run",
            lambda cmd, **kw: SimpleNamespace(
                returncode=0, stdout="1280 720\n", stderr=""
            ),
        )
        res_live = ds.execute_action({"action": "get_screen_size"})
        assert res_live["ok"] is True
        assert res_live["size"] == "1280x720"
        assert res_live["width"] == 1280
        assert res_live["height"] == 720
    finally:
        ds.close()


def test_desktop_terminate_records_status_without_awarding_reward_and_rejects_run_command(
    tmp_path: Path,
) -> None:
    """terminate sets state without returning/awarding reward; invalid status and run_command are refused."""
    ds = DesktopSession(tmp_path / "desk", width=1024, height=768, start_browser=False)
    try:
        assert ds.terminated is False
        assert ds.terminate_status is None

        # run_command and open_app MUST stay strictly rejected
        for forbidden in ("run_command", "open_app", "shell", "exec"):
            with pytest.raises(ValueError, match="unsupported desktop action"):
                ds.execute_action({"action": forbidden, "command": "id"})

        # Invalid terminate statuses are rejected
        for bad_status in (None, "", "passed", "ok", 1, "done"):
            with pytest.raises(ValueError, match="terminate"):
                ds.execute_action({"action": "terminate", "status": bad_status})
        assert ds.terminated is False
        assert ds.terminate_status is None

        # Valid terminate(status="success") sets state ONLY, NEVER returns a reward
        res_ok = ds.execute_action({"action": "terminate", "status": "success"})
        assert res_ok["ok"] is True
        assert res_ok["action"] == "terminate"
        assert res_ok["terminated"] is True
        assert res_ok["status"] == "success"
        assert "reward" not in res_ok
        assert "score" not in res_ok
        assert ds.terminated is True
        assert ds.terminate_status == "success"

        # Snapshot surfaces termination state cleanly (stub display for headless unit test)
        ds._display_num = 196
        ds.windows = lambda: []  # type: ignore[method-assign]
        ds.active_window = lambda: ""  # type: ignore[method-assign]
        ds.accessibility_tree = lambda max_nodes=120: []  # type: ignore[method-assign]
        snap = ds.snapshot()
        assert snap["terminated"] is True
        assert snap["terminate_status"] == "success"
        ds._display_num = None

        # Subsequent desktop actions after terminate are cleanly blocked!
        with pytest.raises(ValueError, match="terminated"):
            ds.execute_action({"action": "get_screen_size"})
        with pytest.raises(ValueError, match="terminated"):
            ds.execute_action({"action": "terminate", "status": "failure"})

        # reset() clears termination state, allowing a fresh episode (including failure status)
        ds.reset()
        assert ds.terminated is False
        assert ds.terminate_status is None

        res_fail = ds.execute_action({"action": "terminate", "status": "failure"})
        assert res_fail["status"] == "failure"
        assert "reward" not in res_fail
        assert ds.terminated is True
        assert ds.terminate_status == "failure"

        # reset() clears termination state again
        ds.reset()
        assert ds.terminated is False
        assert ds.terminate_status is None
    finally:
        ds.close()


# --- Desktop CUA 3 reference tasks pack metadata & local fixture ---------------------


def test_desktop_cua_pack_metadata_and_local_example_server() -> None:
    """desktop_cua pack exposes 0 train / 3 eval tasks and zero-egress local example.test HTML."""
    assert desktop_cua_splits() == {"train": 0, "eval": 3}
    assert len(list_desktop_cua_tasks(split="train")) == 0
    eval_tasks = list_desktop_cua_tasks(split="eval")
    assert len(eval_tasks) == 3
    assert [t.task_id for t in DESKTOP_CUA_TASKS] == [
        "desktop-firefox-1",
        "desktop-terminal-2",
        "desktop-calc-3",
    ]

    firefox = get_desktop_cua_task("desktop-firefox-1")
    terminal = get_desktop_cua_task("desktop-terminal-2")
    calc = get_desktop_cua_task("desktop-calc-3")
    assert (firefox.app, firefox.settle_ms, firefox.expected_output) == (
        "firefox",
        5000,
        "Example Domain",
    )
    assert (terminal.app, terminal.settle_ms, terminal.expected_output) == (
        "xfce4-terminal",
        2000,
        "hello-rl",
    )
    assert (calc.app, calc.settle_ms, calc.expected_output) == (
        "libreoffice-calc",
        5000,
        "68",
    )
    for task in eval_tasks:
        assert task.pack_id == DESKTOP_CUA_PACK_ID
        agent_view = task.to_agent_dict()
        assert "expected_output" not in agent_view
        assert "verifier_config" not in agent_view

    # Local zero-egress HTTP server serves Example Domain strictly on 127.0.0.1
    with LocalExampleTestServer() as srv:
        assert srv.url.startswith("http://127.0.0.1:")
        assert srv.host_overrides == {"example.test": f"127.0.0.1:{srv.port}"}
        with urllib.request.urlopen(srv.url, timeout=5.0) as resp:  # noqa: S310
            assert resp.status == 200
            html = resp.read().decode("utf-8")
        assert "<title>Example Domain</title>" in html
        assert "<h1>Example Domain</h1>" in html


# --- Verifier checks + anti-self-report enforcement on all 3 tasks -------------------


def test_desktop_firefox_1_verifier_passes_on_local_fixture_and_rejects_self_report(
    tmp_path: Path,
) -> None:
    """desktop-firefox-1 requires live door DOM/title from local example.test; self-report fails 0.0."""
    ds = DesktopSession(tmp_path / "desk", width=1024, height=768, start_browser=False)
    try:
        # Agent lies with terminate(status="success") on blank page -> MUST fail with reward 0.0!
        ds.execute_action({"action": "terminate", "status": "success"})
        assert ds.terminate_status == "success"

        v_lie = verify_desktop_task(
            "desktop-firefox-1",
            desktop_session=ds,
            browser_query={"url": "about:blank", "title": "", "dom_text": ""},
        )
        assert v_lie.passed is False
        assert v_lie.decision.status is Status.FAILED
        assert v_lie.reward == 0.0
        assert v_lie.evidence["agent_terminate_status"] == "success"

        # Non-allowlisted external host (even with matching title) MUST fail -> zero egress!
        v_ext = verify_desktop_task(
            "desktop-firefox-1",
            desktop_session=ds,
            browser_query={
                "url": "https://evil.example.com/",
                "title": "Example Domain",
                "dom_text": "Example Domain",
            },
        )
        assert v_ext.passed is False
        assert v_ext.reward == 0.0
        assert v_ext.evidence["url_allowlisted"] is False

        # Spoofed data: URL MUST fail!
        v_data = verify_desktop_task(
            "desktop-firefox-1",
            desktop_session=ds,
            browser_query={
                "url": "data:text/html,<title>Example Domain</title>",
                "title": "Example Domain",
                "dom_text": "Example Domain",
            },
        )
        assert v_data.passed is False
        assert v_data.reward == 0.0

        # Valid local example.test page read through door browser query -> PASS (1.0)
        class _FakeBrowserDoor:
            def current_url(self) -> str:
                return EXAMPLE_TEST_URL

            def page_title(self) -> str:
                return "Example Domain"

            def dom_text(self) -> str:
                return "Example Domain\nThis locally served fixture domain is for offline CUA evaluation."

        ds.browser = _FakeBrowserDoor()  # type: ignore[assignment]
        v_pass = verify_desktop_task("desktop-firefox-1", desktop_session=ds)
        assert v_pass.passed is True
        assert v_pass.decision.status is Status.PASSED
        assert v_pass.reward == 1.0
        assert v_pass.evidence["url_allowlisted"] is True
        assert v_pass.evidence["title_matched"] is True

        # Door query runtime failure -> INV-1 ERRORED with reward None (never 0.0)
        def _broken_query() -> dict[str, Any]:
            raise RuntimeError("CDP connection dropped")

        v_err = verify_desktop_task(
            "desktop-firefox-1", desktop_session=ds, browser_query=_broken_query
        )
        assert v_err.passed is False
        assert v_err.decision.status is Status.ERRORED
        assert v_err.reward is None
    finally:
        ds.browser = None
        ds.close()


def test_desktop_terminal_2_verifier_workspace_file_and_anti_self_report(
    tmp_path: Path,
) -> None:
    """desktop-terminal-2 checks workspace output file; self-report & symlinks fail 0.0."""
    ds = DesktopSession(tmp_path / "desk", width=1024, height=768, start_browser=False)
    ds.workspace_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Agent calls terminate(status="success") without writing file -> FAIL (0.0)
        ds.execute_action({"action": "terminate", "status": "success"})
        v_missing = verify_desktop_task("desktop-terminal-2", desktop_session=ds)
        assert v_missing.passed is False
        assert v_missing.decision.status is Status.FAILED
        assert v_missing.reward == 0.0
        assert v_missing.evidence["agent_terminate_status"] == "success"

        # Wrong content in output file -> FAIL (0.0)
        out_path = ds.workspace_dir / TERMINAL_OUTPUT_FILENAME
        out_path.write_text("goodbye-world\n", encoding="utf-8")
        v_wrong = verify_desktop_task("desktop-terminal-2", desktop_session=ds)
        assert v_wrong.passed is False
        assert v_wrong.reward == 0.0

        # Symlink outside workspace MUST be refused (O_NOFOLLOW) -> FAIL (0.0)
        outside = tmp_path / "outside.txt"
        outside.write_text("hello-rl\n", encoding="utf-8")
        out_path.unlink()
        out_path.symlink_to(outside)
        v_symlink = verify_desktop_task("desktop-terminal-2", desktop_session=ds)
        assert v_symlink.passed is False
        assert v_symlink.reward == 0.0
        out_path.unlink()

        # Legitimate workspace file containing "hello-rl" -> PASS (1.0)
        out_path.write_text("hello-rl\n", encoding="utf-8")
        v_pass = verify_desktop_task("desktop-terminal-2", desktop_session=ds)
        assert v_pass.passed is True
        assert v_pass.decision.status is Status.PASSED
        assert v_pass.reward == 1.0
        assert v_pass.evidence["file_present"] is True
    finally:
        ds.close()


def test_desktop_calc_3_verifier_ods_parser_and_anti_self_report(
    tmp_path: Path,
) -> None:
    """desktop-calc-3 parses .ods cell C1 offline via zipfile+defusedxml; self-report fails 0.0."""
    assert parse_a1_cell_ref("A1") == (0, 0)
    assert parse_a1_cell_ref("C1") == (0, 2)
    assert parse_a1_cell_ref("AA12") == (11, 26)

    ds = DesktopSession(tmp_path / "desk", width=1024, height=768, start_browser=False)
    ds.workspace_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Agent calls terminate(status="success") without saving .ods -> FAIL (0.0)
        ds.execute_action({"action": "terminate", "status": "success"})
        v_missing = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_missing.passed is False
        assert v_missing.decision.status is Status.FAILED
        assert v_missing.reward == 0.0
        assert v_missing.evidence["agent_terminate_status"] == "success"

        ods_path = ds.workspace_dir / CALC_OUTPUT_FILENAME

        # Corrupt / non-zip file -> FAIL (0.0)
        ods_path.write_bytes(b"not a zip archive")
        v_corrupt = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_corrupt.passed is False
        assert v_corrupt.reward == 0.0

        # XXE / DTD payload inside content.xml MUST be rejected by defusedxml -> FAIL (0.0)
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w") as zf:
            zf.writestr(
                "content.xml",
                '<?xml version="1.0"?>'
                '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                "<root>&xxe;</root>",
            )
        ods_path.write_bytes(xxe_buf.getvalue())
        v_xxe = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_xxe.passed is False
        assert v_xxe.reward == 0.0

        # Valid .ods with WRONG value in C1 (e.g. 67) -> FAIL (0.0)
        ods_path.write_bytes(
            build_minimal_ods_bytes(
                {"A1": 23, "B1": 44, "C1": 67},
                formulas={"C1": "of:=[.A1]+[.B1]"},
            )
        )
        v_wrong = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_wrong.passed is False
        assert v_wrong.reward == 0.0
        assert v_wrong.evidence["observed_value"] == "67"

        # Valid .ods with A1=23, B1=45, C1=68 -> PASS (1.0)
        ods_path.write_bytes(
            build_minimal_ods_bytes(
                {"A1": 23, "B1": 45, "C1": 68},
                formulas={"C1": "of:=[.A1]+[.B1]"},
            )
        )
        parsed = read_ods_cell_value(ods_path, cell="C1")
        assert parsed["found"] is True
        assert parsed["value"] == "68"
        assert parsed["formula"] == "of:=[.A1]+[.B1]"

        v_pass = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_pass.passed is True
        assert v_pass.decision.status is Status.PASSED
        assert v_pass.reward == 1.0
        assert v_pass.evidence["observed_value"] == "68"

        # Also verify LibreOffice table:number-columns-repeated compression parses C1 properly
        repeated_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<office:document-content '
            'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
            "<office:body><office:spreadsheet><table:table table:name=\"Sheet1\">"
            "<table:table-row>"
            '<table:table-cell table:number-columns-repeated="2"/>'
            '<table:table-cell office:value-type="float" office:value="68.0" '
            'table:formula="of:=[.A1]+[.B1]"><text:p>68</text:p></table:table-cell>'
            "</table:table-row>"
            "</table:table></office:spreadsheet></office:body></office:document-content>"
        )
        rep_buf = io.BytesIO()
        with zipfile.ZipFile(rep_buf, "w") as zf:
            zf.writestr("content.xml", repeated_xml.encode("utf-8"))
        ods_path.write_bytes(rep_buf.getvalue())
        v_rep = verify_desktop_task("desktop-calc-3", desktop_session=ds)
        assert v_rep.passed is True
        assert v_rep.reward == 1.0
    finally:
        ds.close()


# --- Gate G2 P2-1 & P2-2 regression tests --------------------------------------------


def test_p2_1_desktop_verifier_rejects_planted_fifo_without_hanging(tmp_path: Path) -> None:
    """P2-1: A planted FIFO at terminal_output.txt MUST fail immediately (<0.5s), never hang."""
    import os
    import time

    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo not available on this platform")

    ds = DesktopSession(tmp_path / "desk_fifo", width=1024, height=768, start_browser=False)
    try:
        ds.workspace_dir.mkdir(parents=True, exist_ok=True)
        fifo_path = ds.workspace_dir / TERMINAL_OUTPUT_FILENAME
        os.mkfifo(fifo_path)

        t0 = time.monotonic()
        verdict = verify_desktop_task("desktop-terminal-2", desktop_session=ds)
        elapsed = time.monotonic() - t0

        assert elapsed < 0.5, f"FIFO check took {elapsed:.3f}s (must fail non-blocking)"
        assert verdict.passed is False
        assert verdict.decision.status is Status.FAILED
        assert verdict.reward == 0.0
        assert "not a regular file" in verdict.reason
    finally:
        ds.close()


def test_p2_2_desktop_cua_tool_specs_include_get_screen_size_and_terminate_blocking(
    tmp_path: Path,
) -> None:
    """P2-2: world_door._DESKTOP_CUA_TOOL_SPECS exposes get_screen_size and terminate, and
    calling terminate blocks subsequent desktop actions cleanly.
    """
    from fi.alk.harness.world_door import (
        DESKTOP_CUA_TOOLS,
        SurfaceExecutor,
        _DESKTOP_CUA_TOOL_SPECS,
    )

    spec_names = {s["name"] for s in _DESKTOP_CUA_TOOL_SPECS}
    pub_names = {t.name for t in DESKTOP_CUA_TOOLS}
    assert "desktop_get_screen_size" in spec_names
    assert "desktop_terminate" in spec_names
    assert spec_names == pub_names

    ds = DesktopSession(tmp_path / "desk_cua", width=1024, height=768, start_browser=False)
    try:
        executor = SurfaceExecutor(desktop=ds)
        sz = executor.run_agent_action("desktop_get_screen_size", {})
        assert sz["ok"] is True
        assert sz["width"] == 1024 and sz["height"] == 768

        term = executor.run_agent_action("desktop_terminate", {"status": "success"})
        assert term["ok"] is True
        assert term["terminated"] is True
        assert ds.terminated is True

        # Subsequent actions through SurfaceExecutor MUST be blocked cleanly!
        for tool_name, args in (
            ("desktop_get_screen_size", {}),
            ("desktop_wait", {"ms": 10}),
            ("desktop_terminate", {"status": "failure"}),
        ):
            with pytest.raises(ValueError, match="terminated"):
                executor.run_agent_action(tool_name, args)
    finally:
        ds.close()


def test_desktop_reset_failure_marks_reset_failed_and_clears_terminated(
    tmp_path: Path,
) -> None:
    """A mid-reset exception clears _terminated and latches _reset_failed until a clean reset()."""
    ds = DesktopSession(
        tmp_path / "desk_reset_fail",
        width=1024,
        height=768,
        start_browser=False,
        app=None,
    )
    try:
        ds.execute_action({"action": "terminate", "status": "success"})
        assert ds.terminated is True

        def _boom() -> None:
            raise RuntimeError("terminal boom")

        ds._launch_workspace_terminal = _boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="terminal boom"):
            ds.reset()

        assert ds.terminated is False
        assert ds.terminate_status is None
        assert ds.reset_failed is not None and "terminal boom" in ds.reset_failed

        # Subsequent execute_action and screenshot fail loud with desktop_reset_failed (never stale terminated).
        with pytest.raises(RuntimeError, match="desktop_reset_failed"):
            ds.execute_action({"action": "get_screen_size"})
        with pytest.raises(RuntimeError, match="desktop_reset_failed"):
            ds.screenshot()

        # restore_surface_state does NOT relaunch terminal/app, so it must NOT clear _reset_failed.
        ds.restore_surface_state({"workspace_files": {}})
        assert ds.reset_failed is not None

        # A subsequent clean reset() clears _reset_failed and restores actionability.
        ds._launch_workspace_terminal = lambda: None  # type: ignore[method-assign]
        ds.reset()
        assert ds.reset_failed is None
        assert ds.terminated is False
        res = ds.execute_action({"action": "get_screen_size"})
        assert res["ok"] is True
    finally:
        ds.close()


def test_desktop_allow_post_terminate_harness_only_preserves_agent_block(
    tmp_path: Path,
) -> None:
    """allow_post_terminate=True is honored ONLY for non-AGENT callers; AGENT and default stay blocked."""
    from fi.alk.harness.world_door import AGENT

    ds = DesktopSession(tmp_path / "desk_post_term", width=1024, height=768, start_browser=False)
    try:
        ds.execute_action({"action": "terminate", "status": "success"})
        assert ds.terminated is True

        # Default (allow_post_terminate=False) stays blocked.
        with pytest.raises(ValueError, match="terminated"):
            ds.execute_action({"action": "get_screen_size"})

        # AGENT caller can NEVER bypass even with allow_post_terminate=True.
        with pytest.raises(ValueError, match="terminated"):
            ds.execute_action(
                {"action": "get_screen_size"},
                actor=AGENT,
                allow_post_terminate=True,
            )

        # Harness caller with explicit allow_post_terminate=True succeeds.
        res = ds.execute_action(
            {"action": "get_screen_size"},
            actor="harness",
            allow_post_terminate=True,
        )
        assert res["ok"] is True
        assert res["width"] == 1024
        assert res["height"] == 768
    finally:
        ds.close()


def test_capture_document_svg_triggers_save_even_after_desktop_terminate(
    tmp_path: Path,
) -> None:
    """Terminated desktop episodes still receive harness Escape + Ctrl+S auto-save before SVG grading."""
    from fi.alk.harness.surface_artifacts import capture_document

    ds = DesktopSession(tmp_path / "desk_svg_term", width=1024, height=768, start_browser=False)
    ds.workspace_dir.mkdir(parents=True, exist_ok=True)
    svg_path = ds.workspace_dir / "design.svg"
    sent_keys: list[str] = []

    def _fake_xdotool(*args: str, timeout: float = 5.0) -> str:
        del timeout
        sent_keys.append(" ".join(args))
        if "Control_L+s" in args:
            svg_path.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
                '<rect x="10" y="10" width="80" height="80" fill="#22c55e"/></svg>',
                encoding="utf-8",
            )
        return ""

    ds._xdotool = _fake_xdotool  # type: ignore[method-assign]
    ds.app_exit_status = lambda: None  # type: ignore[method-assign]
    try:
        ds.execute_action({"action": "terminate", "status": "success"})
        assert ds.terminated is True

        arts = capture_document(
            {"kind": "svg_file", "path": "design.svg", "save_wait_seconds": 0.5},
            world=None,
            browser=None,
            desktop=ds,
            output=tmp_path / "svg_out",
        )
        assert not arts.problem
        assert arts.document is not None
        assert any("Escape" in cmd for cmd in sent_keys)
        assert any("Control_L+s" in cmd for cmd in sent_keys)
    finally:
        ds.close()

