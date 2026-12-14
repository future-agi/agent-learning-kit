"""Wave 0 unit & integration tests for CUA surface wiring, adopted-browser shim,
desktop surface gaps, host->simulated-site alias routing, portal scaffold templates,
and browser/desktop memory admission estimates (G1a, G1b, G1c, G6, G7, G8, G10)."""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import (
    desktop_door,
    scenarios,
    tools as harness_tools,
)
from fi.alk.harness.adopted_browser_shim import (
    ADOPTED_SHIM_ACTIVE_ENV,
    ADOPTED_SHIM_DIR_ENV,
    BROWSER_PROXY_ENV,
    REAL_CHROMIUM_ENV,
    SHIM_BINARY_NAMES,
    AdoptedBrowserObserver,
    AdoptedBrowserShim,
    resolve_real_chromium,
    rewrite_chromium_args,
)
from fi.alk.harness.browser_runtime import read_site_host_aliases
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.cua_site_builder import (
    SCAFFOLD_TEMPLATES,
    scaffold_site,
    site_handler_template,
)
from fi.alk.harness.egress_proxy import (
    SITE_HOST_ALIASES_ENV,
    EgressProxy,
    parse_host_aliases,
)
from fi.alk.harness.kit_browser import (
    BROWSER_CDP_URL_ENV,
    BrowserProxy,
    KitBrowser,
)
from fi.alk.harness.process_runtime import (
    PortPlan,
    ProcessRuntimeError,
    ProcessRuntimeProvider,
    admission_memory_per_world_gib,
    admit_parallelism,
    expand_surface_placeholders,
    spawn_source_process,
)
from fi.alk.harness.releases import SITE_KEY_HEADER, ToolDefinition, _check_site
from fi.alk.harness.visual_evidence import VisualRecorder
from fi.alk.harness.world_door import MemoryLog


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Build a valid tiny uncompressed/zlib 8-bit RGB PNG without external libraries."""
    r, g, b = rgb
    raw = bytearray()
    row = bytes([r, g, b]) * width
    for _ in range(height):
        raw.append(0)
        raw.extend(row)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )


def _gradient_png(width: int, height: int, *, invert: bool = False) -> bytes:
    """Build a valid 8-bit RGB PNG with a left-right gradient (distinct dHash when inverted)."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            val = int((x / max(1, width - 1)) * 255)
            if invert:
                val = 255 - val
            raw.extend((val, (val + y * 3) & 0xFF, 255 - val))

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )


def _start_echo_http_server() -> tuple[ThreadingHTTPServer, int, list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = (
                self.rfile.read(length).decode("utf-8", errors="replace")
                if length
                else ""
            )
            record = {
                "method": self.command,
                "path": self.path,
                "host": self.headers.get("Host", ""),
                "site_key": self.headers.get(SITE_KEY_HEADER, ""),
                "body": body,
            }
            received.append(record)
            payload = json.dumps(record).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _handle

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1]), received


def _proxy_request(
    proxy_url: str,
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=5.0) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return int(err.code), err.read().decode("utf-8", errors="replace")


# ===========================================================================
# G1a: Runtime surface-env placeholder resolution in process_runtime.py
# ===========================================================================


def test_g1a_expand_surface_placeholders_env_and_command() -> None:
    env = {
        "ALK_BROWSER_CDP_URL": "http://127.0.0.1:41234/t/tok",
        "BROWSER_FIRST_PAGE": "http://portal.test/home",
        "DISPLAY": ":99",
        "ALK_DESKTOP_URL": "http://127.0.0.1:45555",
        "ALK_DESKTOP_TOKEN": "desk-secret",
        "WIDTH": "1440",
        "HEIGHT": "900",
        "AGENT_CDP": "${ALK_BROWSER_CDP_URL}",
        "ALT_CDP": "${BROWSER_USE_CDP_URL}|${CDP_URL}",
        "START_AT": "${BROWSER_FIRST_PAGE}",
        "SCREEN_SPEC": "${ALK_DESKTOP_DISPLAY}:${DISPLAY_NUM}:${WIDTH}x${HEIGHT}",
        "DAEMON_SPEC": "${ALK_DESKTOP_URL}#${ALK_DESKTOP_TOKEN}",
        "UNRELATED": "${DO_NOT_TOUCH}",
    }
    cmd = [
        "python3",
        "agent.py",
        "--cdp-url",
        "${ALK_BROWSER_CDP_URL}",
        "--cdp-alias=${CDP_URL}",
        "--display=${DISPLAY}",
        "--num=${DISPLAY_NUM}",
        "--size=${WIDTH}x${HEIGHT}",
        "--keep=${OTHER_VAR}",
    ]
    out_env, out_cmd = expand_surface_placeholders(env, cmd)
    assert out_env["AGENT_CDP"] == "http://127.0.0.1:41234/t/tok"
    assert (
        out_env["ALT_CDP"]
        == "http://127.0.0.1:41234/t/tok|http://127.0.0.1:41234/t/tok"
    )
    assert out_env["START_AT"] == "http://portal.test/home"
    assert out_env["SCREEN_SPEC"] == ":99:99:1440x900"
    assert out_env["DAEMON_SPEC"] == "http://127.0.0.1:45555#desk-secret"
    assert out_env["UNRELATED"] == "${DO_NOT_TOUCH}"
    assert out_cmd == [
        "python3",
        "agent.py",
        "--cdp-url",
        "http://127.0.0.1:41234/t/tok",
        "--cdp-alias=http://127.0.0.1:41234/t/tok",
        "--display=:99",
        "--num=99",
        "--size=1440x900",
        "--keep=${OTHER_VAR}",
    ]


def test_g1a_voice_chat_without_surface_vars_untouched() -> None:
    env = {"OPENAI_API_KEY": "sk-test", "MY_URL": "${ALK_BROWSER_CDP_URL}"}
    cmd = ["python3", "voice_agent.py", "--arg", "${DISPLAY}"]
    out_env, out_cmd = expand_surface_placeholders(env, cmd)
    assert out_env == env
    assert out_cmd == cmd


def test_g1a_and_g1c_spawn_source_process_expands_placeholders_and_prepends_shim_path(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    shim_dir = tmp_path / "shim-bin"
    build_dir.mkdir()
    shim_dir.mkdir()

    captured: dict[str, Any] = {}

    def spy_runner(argv, *, cwd, env, log_path, user=None, group=None, **_kwargs):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        return SimpleNamespace(popen=None)

    process = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        run_command=[
            "python3",
            "run.py",
            "--cdp",
            "${ALK_BROWSER_CDP_URL}",
            "--display=${DISPLAY}",
        ],
        environment={
            "CUSTOM_CDP": "${CDP_URL}",
            "CUSTOM_DISPLAY_NUM": "${DISPLAY_NUM}",
        },
    )
    port_plan = PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=port_plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=spy_runner,
        egress_environment={
            "ALK_BROWSER_CDP_URL": "http://127.0.0.1:43210/t/secret",
            "BROWSER_USE_CDP_URL": "http://127.0.0.1:43210/t/secret",
            "CDP_URL": "http://127.0.0.1:43210/t/secret",
            "DISPLAY": ":88",
            "DISPLAY_NUM": "88",
            ADOPTED_SHIM_DIR_ENV: str(shim_dir),
        },
    )
    assert captured["argv"] == [
        "python3",
        "run.py",
        "--cdp",
        "http://127.0.0.1:43210/t/secret",
        "--display=:88",
    ]
    assert captured["env"]["CUSTOM_CDP"] == "http://127.0.0.1:43210/t/secret"
    assert captured["env"]["CUSTOM_DISPLAY_NUM"] == "88"
    assert captured["env"]["PATH"].split(os.pathsep)[0] == str(shim_dir)


# ===========================================================================
# G1b: Common CDP env var aliases in KitBrowser.environment()
# ===========================================================================


def test_g1b_kit_browser_environment_exports_cdp_aliases(tmp_path: Path) -> None:
    kit = KitBrowser(
        binary="/opt/alk-chromium",
        sites=["shop.test"],
        log=MemoryLog(),
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        launch=lambda argv, cwd, env, log_path: SimpleNamespace(
            is_running=lambda: True
        ),
        stop=lambda _h: None,
    )
    try:
        kit.start()
        env = kit.environment()
        expected = kit.cdp_proxy.authed_http_url
        assert env[BROWSER_CDP_URL_ENV] == expected
        assert env["BROWSER_USE_CDP_URL"] == expected
        assert env["CDP_URL"] == expected
        # G1c shim env vars are also exposed when browser surface starts
        assert Path(env[ADOPTED_SHIM_DIR_ENV]).is_dir()
        assert env[BROWSER_PROXY_ENV] == kit.proxy.url
        assert env["CHROME_PATH"].endswith("/chromium")
        assert env["PUPPETEER_EXECUTABLE_PATH"].endswith("/chromium")
    finally:
        kit.close()


# ===========================================================================
# G1c: Adopted-browser Chromium/Chrome shim & observer hook
# ===========================================================================


def test_g1c_rewrite_chromium_args_strips_conflicting_flags_and_enforces_proxy() -> (
    None
):
    raw = [
        "--headless=new",
        "--proxy-server=http://evil.example:8888",
        "--proxy-server",
        "socks5://bypass:1080",
        "--proxy-bypass-list=*",
        "--no-proxy-server",
        "--proxy-auto-detect",
        "--proxy-pac-url=http://evil/pac.js",
        "--remote-debugging-port=9222",
        "--remote-debugging-address=0.0.0.0",
        "--user-data-dir=/tmp/prof",
        "http://portal.test/app",
        "--",
        "--proxy-server=literal-after-dd",
    ]
    rewritten = rewrite_chromium_args(
        raw,
        proxy_url="http://127.0.0.1:41111",
        cdp_port=42222,
    )
    assert "--proxy-server=http://127.0.0.1:41111" in rewritten
    assert "--proxy-bypass-list=<-loopback>" in rewritten
    assert "--remote-debugging-port=42222" in rewritten
    assert "--remote-debugging-address=127.0.0.1" in rewritten
    assert "--no-sandbox" in rewritten
    assert "--disable-dev-shm-usage" in rewritten
    assert "--user-data-dir=/tmp/prof" in rewritten
    assert "--headless=new" in rewritten
    # Conflicting flags before `--` were stripped
    dd_idx = rewritten.index("--")
    before_dd = rewritten[:dd_idx]
    assert "--proxy-server=http://evil.example:8888" not in before_dd
    assert "socks5://bypass:1080" not in before_dd
    assert "--no-proxy-server" not in before_dd
    assert "--remote-debugging-port=9222" not in before_dd
    assert "--remote-debugging-address=0.0.0.0" not in before_dd
    # Injected switches appear before positional URL
    url_idx = before_dd.index("http://portal.test/app")
    assert before_dd.index("--proxy-server=http://127.0.0.1:41111") < url_idx
    # Anything after `--` is preserved verbatim
    assert rewritten[dd_idx + 1 :] == ["--proxy-server=literal-after-dd"]


def test_g1c_shim_wrapper_execution_status_file_and_recursion_guards(
    tmp_path: Path,
) -> None:
    record_file = tmp_path / "real_chrome_received.json"
    real_bin = tmp_path / "real-bin" / "chromium"
    real_bin.parent.mkdir(parents=True)
    real_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(record_file)!r}, 'w', encoding='utf-8').write(json.dumps({{\n"
        "    'argv': sys.argv[1:],\n"
        "    'path': os.environ.get('PATH', ''),\n"
        f"    'active': os.environ.get({ADOPTED_SHIM_ACTIVE_ENV!r}, ''),\n"
        "}))\n",
        encoding="utf-8",
    )
    real_bin.chmod(0o755)

    shim = AdoptedBrowserShim(
        tmp_path / "shim",
        real_binary=str(real_bin),
        proxy_url="http://127.0.0.1:49001",
        cdp_port=49002,
    )
    bin_dir = shim.prepare()
    for name in SHIM_BINARY_NAMES:
        assert (bin_dir / name).exists()

    env = {
        "PATH": os.pathsep.join(
            [str(bin_dir), str(real_bin.parent), os.environ.get("PATH", "")]
        ),
        **shim.environment(),
    }
    done = subprocess.run(
        [
            str(bin_dir / "google-chrome"),
            "--proxy-server=http://attacker.invalid:9999",
            "--no-proxy-server",
            "--remote-debugging-port=9999",
            "--window-size=1280,800",
            "http://shop.test/",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert done.returncode == 0
    received = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--proxy-server=http://127.0.0.1:49001" in received["argv"]
    assert "--proxy-server=http://attacker.invalid:9999" not in received["argv"]
    assert "--no-proxy-server" not in received["argv"]
    # Caller-supplied CDP port is preserved so browser-use/Playwright connects cleanly,
    # while ALK adopts that exact port in the status file for passive observation.
    assert "--remote-debugging-port=9999" in received["argv"]
    assert "--window-size=1280,800" in received["argv"]
    assert "http://shop.test/" in received["argv"]
    assert received["active"] == "1"
    assert str(bin_dir) not in received["path"].split(os.pathsep)

    # Status file captured child PID & adopted caller debugging port
    status = shim.read_status()
    assert status is not None
    assert isinstance(status["pid"], int) and status["pid"] > 0
    assert status["cdp_port"] == 9999
    assert status["cdp_url"] == "http://127.0.0.1:9999"
    assert status["proxy_url"] == "http://127.0.0.1:49001"

    # Without a caller debugging port, the shim injects ALK's configured cdp_port=49002
    done_default = subprocess.run(
        [str(bin_dir / "google-chrome"), "--window-size=1280,800", "http://shop.test/"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert done_default.returncode == 0
    received_default = json.loads(record_file.read_text(encoding="utf-8"))
    assert "--remote-debugging-port=49002" in received_default["argv"]
    assert "--remote-debugging-address=127.0.0.1" in received_default["argv"]
    status_default = shim.read_status()
    assert status_default is not None and status_default["cdp_port"] == 49002

    # Recursion guard 1: ALK_ADOPTED_SHIM_ACTIVE=1 refuses immediately
    rec_env = {**env, ADOPTED_SHIM_ACTIVE_ENV: "1"}
    rec_run = subprocess.run(
        [str(bin_dir / "chromium"), "--version"],
        env=rec_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert rec_run.returncode == 126
    assert "recursion detected" in rec_run.stderr

    # Recursion guard 2: ALK_REAL_CHROMIUM_BIN pointing inside shim_dir is refused
    loop_env = {**env, REAL_CHROMIUM_ENV: str(bin_dir / "chromium")}
    loop_run = subprocess.run(
        [str(bin_dir / "chromium"), "--version"],
        env=loop_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert loop_run.returncode == 126
    assert "points inside shim directory" in loop_run.stderr

    # resolve_real_chromium skips shim_dir cleanly
    resolved = resolve_real_chromium(
        str(bin_dir / "chromium"),
        shim_dir=bin_dir,
        path_env=os.pathsep.join([str(bin_dir), str(real_bin.parent)]),
    )
    assert resolved is not None and Path(resolved).resolve() == real_bin.resolve()


def test_g1c_playwright_browsers_path_mirroring(tmp_path: Path) -> None:
    pw_src = tmp_path / "ms-playwright"
    chrome_dir = pw_src / "chromium-1148" / "chrome-linux"
    chrome_dir.mkdir(parents=True)
    real_pw_chrome = chrome_dir / "chrome"
    real_pw_chrome.write_text("#!/bin/sh\necho real\n", encoding="utf-8")
    real_pw_chrome.chmod(0o755)
    (chrome_dir / "icudtl.dat").write_bytes(b"icu")

    shim = AdoptedBrowserShim(
        tmp_path / "shim",
        real_binary=str(real_pw_chrome),
        proxy_url="http://127.0.0.1:49100",
        cdp_port=49101,
        playwright_source_dir=pw_src,
    )
    shim.prepare()
    env = shim.environment()
    assert "PLAYWRIGHT_BROWSERS_PATH" in env
    mirrored_chrome = (
        Path(env["PLAYWRIGHT_BROWSERS_PATH"])
        / "chromium-1148"
        / "chrome-linux"
        / "chrome"
    )
    assert mirrored_chrome.is_symlink()
    assert mirrored_chrome.resolve() == shim.shim_script_path.resolve()
    mirrored_icu = (
        Path(env["PLAYWRIGHT_BROWSERS_PATH"])
        / "chromium-1148"
        / "chrome-linux"
        / "icudtl.dat"
    )
    assert mirrored_icu.exists()


def test_g1c_observer_attaches_and_records_adopted_browser_frames(
    tmp_path: Path,
) -> None:
    shim = AdoptedBrowserShim(
        tmp_path / "shim",
        real_binary="/opt/alk-chromium",
        proxy_url="http://127.0.0.1:49200",
        cdp_port=49201,
    )
    shim.prepare()
    recorder = VisualRecorder(tmp_path / "visual", surface="browser")
    launches: list[dict[str, Any]] = []
    attached: list[str] = []
    frames = [_gradient_png(32, 32, invert=False), _gradient_png(32, 32, invert=True)]
    frame_idx = {"i": 0}

    def fake_probe(cdp_url: str) -> list[dict[str, Any]]:
        assert cdp_url == "http://127.0.0.1:49201"
        return [
            {
                "type": "page",
                "url": "http://portal.test/jobs",
                "title": "Jobs Portal",
                "webSocketDebuggerUrl": "ws://127.0.0.1:49201/devtools/page/1",
            }
        ]

    def fake_capture(_ws_url: str) -> bytes:
        idx = min(frame_idx["i"], len(frames) - 1)
        frame_idx["i"] += 1
        return frames[idx]

    observer = AdoptedBrowserObserver(
        shim,
        on_launch=launches.append,
        on_attach_cdp=lambda url, _st: attached.append(url),
        recorder=recorder,
        frame_interval=0.05,
        probe_targets=fake_probe,
        capture_frame=fake_capture,
    )
    # Write simulated shim launch status
    shim.status_file.write_text(
        json.dumps(
            {
                "pid": 12345,
                "cdp_port": 49201,
                "cdp_url": "http://127.0.0.1:49201",
                "proxy_url": "http://127.0.0.1:49200",
                "launched_at": 1000.0,
            }
        ),
        encoding="utf-8",
    )
    observer.check_once()
    time.sleep(0.08)
    observer.check_once()
    assert len(launches) == 1
    assert attached == ["http://127.0.0.1:49201"]
    entries = recorder.entries()
    assert len(entries) == 2
    assert entries[0]["action"] == "adopted_browser_sample"
    assert entries[0]["detail"]["url"] == "http://portal.test/jobs"
    assert entries[1]["changed"] is True


# ===========================================================================
# G6: Desktop surface gaps
# ===========================================================================


def test_g6_scenarios_start_url_only_required_for_browser_not_desktop_only() -> None:
    chat_c = AgentContract(agent="chat-bot", modality="chat")
    browser_c = AgentContract(
        agent="web-bot", modality="chat", environment_needs=["browser"]
    )
    desktop_c = AgentContract(
        agent="desk-bot", modality="chat", environment_needs=["desktop"]
    )
    hybrid_c = AgentContract(
        agent="hybrid-bot", modality="chat", environment_needs=["browser", "desktop"]
    )

    assert scenarios._surface_brief_paragraph(chat_c) == ""
    b_para = scenarios._surface_brief_paragraph(browser_c)
    assert "with `start_url` on a declared site" in b_para
    h_para = scenarios._surface_brief_paragraph(hybrid_c)
    assert "browser and desktop" in h_para
    assert "with `start_url` on a declared site" in h_para

    d_para = scenarios._surface_brief_paragraph(desktop_c)
    assert "with `start_url` on a declared site" not in d_para
    assert "`start_url` is optional on desktop-only contracts" in d_para


def test_g6_desktop_door_environment_exports_width_height_display_num(
    tmp_path: Path,
) -> None:
    session = desktop_door.DesktopSession(tmp_path / "desk", width=1366, height=768)
    session._display_num = 99
    session._daemon_port = 45678
    session._xauthority = str(tmp_path / ".Xauthority")
    session.browser = SimpleNamespace(
        environment=lambda: {
            "ALK_BROWSER_CDP_URL": "http://127.0.0.1:41000/t/abc",
            "ALK_BROWSER_DOWNLOADS": str(tmp_path / "downloads"),
        }
    )
    env = session.environment()
    assert env["DISPLAY"] == ":99"
    assert env["DISPLAY_NUM"] == "99"
    assert env["ALK_DESKTOP_DISPLAY"] == ":99"
    assert env["WIDTH"] == "1366"
    assert env["HEIGHT"] == "768"
    assert env["ALK_DESKTOP_WIDTH"] == "1366"
    assert env["ALK_DESKTOP_HEIGHT"] == "768"
    assert env["BROWSER_USE_CDP_URL"] == "http://127.0.0.1:41000/t/abc"
    assert env["CDP_URL"] == "http://127.0.0.1:41000/t/abc"


def test_g6_visual_recorder_desktop_timed_sampling_produces_multiframe_timeline_and_keeps_desktopd_events(
    tmp_path: Path,
) -> None:
    recorder = VisualRecorder(
        tmp_path / "vis", surface="desktop", scenario_key="desk-1"
    )
    pngs = [
        _solid_png(16, 16, (10, 20, 30)),
        _gradient_png(16, 16, invert=False),
        _gradient_png(16, 16, invert=True),
        _solid_png(16, 16, (200, 100, 50)),
    ]
    idx = {"n": 0}

    def fake_capture() -> bytes:
        out = pngs[min(idx["n"], len(pngs) - 1)]
        idx["n"] += 1
        return out

    # Start timed sampling (simulating pyautogui/xdotool bypassing desktopd)
    assert (
        recorder.start_desktop_sampling(interval_seconds=0.06, capture_fn=fake_capture)
        is True
    )
    time.sleep(0.18)
    # Also record a desktopd action in the middle to verify it stays intact
    recorder.record_step(
        surface="desktop",
        action="click",
        x=120,
        y=240,
        before_png=pngs[1],
        after_png=pngs[2],
    )
    time.sleep(0.08)
    summary = recorder.stop_and_finalize()

    entries = recorder.entries()
    assert summary["step_count"] > 2
    assert len(entries) > 2
    actions = [e["action"] for e in entries]
    assert "sample" in actions
    assert "click" in actions
    click_entry = next(e for e in entries if e["action"] == "click")
    assert click_entry["x"] == 120 and click_entry["y"] == 240
    # Timeline JSON written cleanly with >2 steps
    saved = json.loads(recorder.timeline_path.read_text(encoding="utf-8"))
    assert saved["step_count"] == len(entries) > 2


def test_g6_tools_allows_hybrid_browser_desktop_environment_needs(
    tmp_path: Path,
) -> None:
    import asyncio

    # Hybrid repo using both playwright and pyautogui (like openai-cua-sample-app)
    hybrid_repo = tmp_path / "hybrid_repo"
    hybrid_repo.mkdir()
    (hybrid_repo / "agent.py").write_text(
        "import playwright\nimport pyautogui\n", encoding="utf-8"
    )
    out_dir = tmp_path / "out_hybrid"
    server = harness_tools.contract_tools(out_dir, source_root=hybrid_repo)
    submit = next(t for t in server.tools if t.name == "submit_contract")

    base_payload = {
        "agent": "hybrid-cua",
        "one_liner": "Drives browser and desktop",
        "modality": "browser",
        "real_use_cases": ["Operate web portal and desktop terminal"],
        "environment_needs": ["browser", "desktop"],
        "system_prompt_excerpt": "You operate both browser and desktop tools.",
        "hard_constraints": ["Stay inside the allowed portal and desktop workspace."],
        "surface": {
            "sites": [
                {
                    "host": "app.test",
                    "name": "App",
                    "mode": "simulated",
                    "purpose": "App",
                }
            ],
            "desktop_apps": ["terminal"],
            "collateral_kinds": [],
        },
        "tools": [],
    }
    # First submission gets second-look receipt; second submission saves the hybrid contract.
    first = asyncio.run(submit.handler(dict(base_payload)))
    first_text = first["content"][0]["text"]
    receipt_match = re.search(r'second_look_read to "([A-Za-z0-9_-]+)"', first_text)
    if receipt_match:
        payload_with_receipt = {
            **base_payload,
            "second_look_read": receipt_match.group(1),
        }
        second = asyncio.run(submit.handler(payload_with_receipt))
        if (
            second.get("is_error")
            and "submit again as is" in second["content"][0]["text"]
        ):
            second = asyncio.run(submit.handler(payload_with_receipt))
        assert not second.get("is_error"), second
    else:
        assert not first.get("is_error"), first

    saved = AgentContract.model_validate_json(
        (out_dir / "contract.json").read_text(encoding="utf-8")
    )
    assert saved.modality == "chat"
    assert saved.environment_needs == ["browser", "desktop"]

    # Plain chat repo still discards self-declared environment_needs
    plain_repo = tmp_path / "plain_repo"
    plain_repo.mkdir()
    (plain_repo / "app.py").write_text("def hello(): return 'hi'\n", encoding="utf-8")
    out_plain = tmp_path / "out_plain"
    plain_server = harness_tools.contract_tools(out_plain, source_root=plain_repo)
    plain_submit = next(t for t in plain_server.tools if t.name == "submit_contract")
    plain_payload = {
        "agent": "chat-only",
        "one_liner": "Answers questions",
        "modality": "chat",
        "real_use_cases": ["Answer a question"],
        "environment_needs": ["browser", "desktop"],
        "system_prompt_excerpt": "You answer user questions concisely.",
        "hard_constraints": ["Never fabricate answers."],
        "tools": [],
    }
    res = asyncio.run(plain_submit.handler(plain_payload))
    if res.get("is_error") and "submit again as is" in res["content"][0]["text"]:
        res = asyncio.run(plain_submit.handler(plain_payload))
    assert not res.get("is_error"), res
    plain_saved = AgentContract.model_validate_json(
        (out_plain / "contract.json").read_text(encoding="utf-8")
    )
    assert plain_saved.environment_needs == []


# ===========================================================================
# G7: Host -> simulated-site alias map in BrowserProxy & EgressProxy
# ===========================================================================


def test_g7_parse_host_aliases_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        SITE_HOST_ALIASES_ENV,
        "docs.google.com=forms.test, sandbox.moodledemo.net=moodle.test",
    )
    assert parse_host_aliases(None, include_env=True) == {
        "docs.google.com": "forms.test",
        "sandbox.moodledemo.net": "moodle.test",
    }
    assert parse_host_aliases('{"forms.office.com": "office.test"}') == {
        "forms.office.com": "office.test"
    }
    with pytest.raises(ValueError):
        parse_host_aliases({"*.google.com": "forms.test"})

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "contract.json").write_text(
        json.dumps({"surface": {"host_aliases": {"app.slack.com": "slack.test"}}}),
        encoding="utf-8",
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "site_host_aliases": {"docs.google.com": "custom-forms.test"}
                }
            }
        ),
        encoding="utf-8",
    )
    merged = read_site_host_aliases(
        work_dir,
        bundle_metadata={"site_host_aliases": {"jira.example.com": "jira.test"}},
        bundle_dir=bundle_dir,
    )
    assert merged == {
        "docs.google.com": "custom-forms.test",  # job.json overrides env
        "sandbox.moodledemo.net": "moodle.test",  # from env
        "app.slack.com": "slack.test",  # from contract.json
        "jira.example.com": "jira.test",  # from bundle.metadata
    }


def test_g7_browser_proxy_and_egress_proxy_route_aliased_hosts_to_simulated_sites() -> (
    None
):
    server, port, received = _start_echo_http_server()
    b_log = MemoryLog()
    e_log = MemoryLog()
    b_proxy = BrowserProxy(
        sites=(),
        log=b_log,
        routes={"forms.test": (port, "site-secret-1")},
        host_aliases={
            "docs.google.com": "forms.test",
            "dangling.example.com": "missing.test",
        },
        read_only_writes=True,
    )
    e_proxy = EgressProxy(
        allowed=(),
        log=e_log,
        routes={"moodle.test": (port, "site-secret-2")},
        host_aliases={"sandbox.moodledemo.net": "moodle.test"},
        read_only_writes=True,
    )
    try:
        # 1. BrowserProxy routes docs.google.com -> forms.test, rewrites Host & injects SITE_KEY
        status, body = _proxy_request(
            b_proxy.url,
            "http://docs.google.com/forms/d/123?view=1",
            method="POST",
            data=b'{"answer":"yes"}',
            headers={"Content-Type": "application/json", SITE_KEY_HEADER: "spoofed"},
        )
        assert status == 200
        echoed = json.loads(body)
        assert echoed["host"] == "forms.test"
        assert echoed["site_key"] == "site-secret-1"
        assert echoed["path"] == "/forms/d/123?view=1"
        assert echoed["body"] == '{"answer":"yes"}'

        # 2. Unaliased external host is still blocked (403)
        blocked_status, _ = _proxy_request(b_proxy.url, "http://evil.example.com/")
        assert blocked_status == 403

        # 3. Alias pointing to an undeclared target fails closed (403)
        dangling_status, _ = _proxy_request(b_proxy.url, "http://dangling.example.com/")
        assert dangling_status == 403

        # 4. Atomic set_routes(..., host_aliases=...) update
        b_proxy.set_routes(
            {"portal.test": (port, "site-secret-rotated")},
            host_aliases={"jobs.lever.co": "portal.test"},
        )
        st2, body2 = _proxy_request(b_proxy.url, "http://jobs.lever.co/apply")
        assert st2 == 200
        assert json.loads(body2)["host"] == "portal.test"
        assert json.loads(body2)["site_key"] == "site-secret-rotated"

        # 5. EgressProxy routes sandbox.moodledemo.net -> moodle.test & excludes alias from NO_PROXY
        st3, body3 = _proxy_request(
            e_proxy.url,
            "http://sandbox.moodledemo.net/course/view",
            method="POST",
            data=b"ok",
        )
        assert st3 == 200
        echoed3 = json.loads(body3)
        assert echoed3["host"] == "moodle.test"
        assert echoed3["site_key"] == "site-secret-2"
        assert "sandbox.moodledemo.net" not in e_proxy.environment()["NO_PROXY"]
    finally:
        b_proxy.close()
        e_proxy.close()
        server.shutdown()
        server.server_close()


# ===========================================================================
# G8: Scaffold templates (upload, login, download) in cua_site_builder.py
# ===========================================================================


def test_g8_scaffold_templates_pass_check_site_and_handler_templates_execute(
    tmp_path: Path,
) -> None:
    assert SCAFFOLD_TEMPLATES == ("upload", "login", "download")
    upload_tpl = site_handler_template("upload", tool_name="upload_resume")
    login_tpl = site_handler_template("login")
    download_tpl = site_handler_template("download", tool_name="download_offer")

    # Execute generated handler code directly against SQLite to verify zero syntax/runtime errors
    class _MiniDb:
        def __init__(self) -> None:
            self.conn = sqlite3.connect(":memory:")
            self.conn.row_factory = sqlite3.Row
            self.conn.execute(
                "CREATE TABLE uploads (id TEXT, filename TEXT, content_type TEXT, category TEXT, size INTEGER, content_base64 TEXT)"
            )
            self.conn.execute(
                "CREATE TABLE users (username TEXT, password TEXT, role TEXT)"
            )
            self.conn.execute(
                "INSERT INTO users (username, password, role) VALUES ('alice', 'secret123', 'applicant')"
            )
            self.conn.execute(
                "CREATE TABLE documents (id TEXT, filename TEXT, content_type TEXT, content TEXT, content_base64 TEXT)"
            )
            self.conn.execute(
                "INSERT INTO documents (id, filename, content_type, content, content_base64) "
                "VALUES ('doc-1', 'offer.txt', 'text/plain', 'Welcome!', '')"
            )

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            self.conn.execute(sql, params)
            self.conn.commit()

        def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    class _ToolError(Exception):
        pass

    db = _MiniDb()
    for tpl in (upload_tpl, login_tpl, download_tpl):
        ns: dict[str, Any] = {"ToolError": _ToolError}
        exec(tpl["code"], ns)  # noqa: S102
        tpl["fn"] = ns["handle"]

    upl_res = upload_tpl["fn"](
        {
            "filename": "resume.pdf",
            "content_type": "application/pdf",
            "category": "resume",
            "content_base64": base64.b64encode(b"%PDF-1.4 sample").decode("ascii"),
        },
        db,
    )
    assert upl_res["filename"] == "resume.pdf"
    assert upl_res["size"] == len(b"%PDF-1.4 sample")

    login_res = login_tpl["fn"]({"username": "alice", "password": "secret123"}, db)
    assert login_res["authenticated"] is True
    assert login_res["session_token"]
    with pytest.raises(_ToolError):
        login_tpl["fn"]({"username": "alice", "password": "wrong"}, db)

    dl_res = download_tpl["fn"]({"file_id": "doc-1"}, db)
    assert dl_res["filename"] == "offer.txt"
    assert base64.b64decode(dl_res["content_base64"]) == b"Welcome!"

    # Scaffold site with all 3 templates and validate via releases._check_site
    handlers = {
        "upload_resume": upload_tpl,
        "login": login_tpl,
        "download_offer": download_tpl,
    }
    schema = {
        "uploads": {"id": "text", "filename": "text", "category": "text"},
        "documents": {"id": "text", "filename": "text"},
    }
    files = scaffold_site(
        handlers,
        schema,
        host="careers.acme.test",
        name="Acme Careers",
        templates={
            "upload": {"tool": "upload_resume", "accept": ".pdf,.docx"},
            "login": {"tool": "login"},
            "download": {"tool": "download_offer"},
        },
    )
    assert {
        "index.html",
        "upload.html",
        "login.html",
        "download.html",
        "app.js",
        "styles.css",
        "site.json",
    } <= set(files)
    manifest_data = json.loads(files["site.json"])
    assert {"/", "/upload", "/login", "/download"}.issubset(set(manifest_data["pages"]))

    # Strict CSP checks across every generated HTML file
    for html_name in ("index.html", "upload.html", "login.html", "download.html"):
        text = files[html_name]
        assert "<style" not in text.lower()
        assert not re.search(r"<script(?![^>]*\bsrc=)", text, re.IGNORECASE)
        assert not re.search(r"\bon[a-z]+\s*=", text, re.IGNORECASE)
    assert 'type="file"' in files["upload.html"]
    assert 'data-upload-tool="upload_resume"' in files["upload.html"]
    assert 'data-login-tool="login"' in files["login.html"]
    assert 'data-download-tool="download_offer"' in files["download.html"]

    # Validate full site bundle with canonical _check_site
    (tmp_path / "site.json").write_text(files["site.json"], encoding="utf-8")
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    for fname, body in files.items():
        if fname != "site.json":
            (site_dir / fname).write_text(body, encoding="utf-8")
    tool_defs = [
        ToolDefinition(
            name=name,
            description=name,
            mutates_state=bool(spec["mutates_state"]),
            parameters={"type": "object", "properties": {}},
        )
        for name, spec in handlers.items()
    ]
    checked = _check_site(tmp_path, tool_defs)
    assert checked is not None and checked.host == "careers.acme.test"

    # Undeclared handler referenced by a template fails loudly
    with pytest.raises(ValueError, match="undeclared handler"):
        scaffold_site(
            handlers,
            schema,
            host="careers.acme.test",
            name="Acme Careers",
            templates={"upload": {"tool": "nonexistent_upload"}},
        )


# ===========================================================================
# G10: Realistic browser/desktop memory admission estimate
# ===========================================================================


def test_g10_memory_admission_estimates_by_environment_needs(tmp_path: Path) -> None:
    # Voice / Chat stays at 0.95 GiB untouched
    assert admission_memory_per_world_gib(None) == pytest.approx(0.95)
    assert admission_memory_per_world_gib([]) == pytest.approx(0.95)
    # Browser = 2.5 GiB, Desktop (and hybrid browser+desktop) = 3.5 GiB
    assert admission_memory_per_world_gib(["browser"]) == pytest.approx(2.5)
    assert admission_memory_per_world_gib(["desktop"]) == pytest.approx(3.5)
    assert admission_memory_per_world_gib(["browser", "desktop"]) == pytest.approx(3.5)

    # On an 8.5 GiB / 16 vCPU sandbox (7.5 GiB usable after 1.0 GiB reserve):
    # - Voice/Chat: floor(7.5 / 0.95) = 7
    # - Browser:    floor(7.5 / 2.5)  = 3
    # - Desktop:    floor(7.5 / 3.5)  = 2
    assert (
        admit_parallelism(
            10,
            cpu_observed=16.0,
            mem_observed_gib=8.5,
            cpu_declared=None,
            mem_declared_gib=None,
        )
        == 7
    )
    assert (
        admit_parallelism(
            10,
            cpu_observed=16.0,
            mem_observed_gib=8.5,
            cpu_declared=None,
            mem_declared_gib=None,
            environment_needs=["browser"],
        )
        == 3
    )
    assert (
        admit_parallelism(
            10,
            cpu_observed=16.0,
            mem_observed_gib=8.5,
            cpu_declared=None,
            mem_declared_gib=None,
            environment_needs=["desktop"],
        )
        == 2
    )
    # 4.0 GiB sandbox (3.0 GiB usable) fits 1 browser world but refuses desktop (needs 3.5 GiB)
    assert (
        admit_parallelism(
            2,
            cpu_observed=8.0,
            mem_observed_gib=4.0,
            cpu_declared=None,
            mem_declared_gib=None,
            environment_needs=["browser"],
        )
        == 1
    )
    with pytest.raises(ProcessRuntimeError):
        admit_parallelism(
            1,
            cpu_observed=8.0,
            mem_observed_gib=4.0,
            cpu_declared=None,
            mem_declared_gib=None,
            environment_needs=["desktop"],
        )

    # Provider resolves environment_needs from bundle metadata, contract.json, and job.json
    bundle_dir = tmp_path / "b"
    bundle_dir.mkdir()
    (bundle_dir / "contract.json").write_text(
        json.dumps({"environment_needs": ["browser"]}), encoding="utf-8"
    )
    work_dir = tmp_path / "w"
    work_dir.mkdir()
    (work_dir / "job.json").write_text(
        json.dumps({"metadata": {"desktop_environment": True}}), encoding="utf-8"
    )
    fake_bundle = SimpleNamespace(metadata={"environment_needs": ["browser"]})
    resolved = ProcessRuntimeProvider._resolve_admission_environment_needs(
        fake_bundle, bundle_dir, work_dir
    )
    assert set(resolved) == {"browser", "desktop"}


def test_resolve_postgres_binary_finds_ubuntu_lib_postgresql(tmp_path, monkeypatch):
    """On Ubuntu/Debian hosts where initdb/postgres live in /usr/lib/postgresql/*/bin outside PATH,
    postgres_bootstrap_argv and postgres_daemon_argv resolve them cleanly."""
    import shutil
    from fi.alk.harness import process_runtime

    fake_pg = tmp_path / "usr" / "lib" / "postgresql" / "16" / "bin"
    fake_pg.mkdir(parents=True)
    fake_initdb = fake_pg / "initdb"
    fake_initdb.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_initdb.chmod(0o755)

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    orig_path = process_runtime.Path

    def _patched_path(value):
        if str(value) == "/usr/lib/postgresql":
            return tmp_path / "usr" / "lib" / "postgresql"
        return orig_path(value)

    monkeypatch.setattr(process_runtime, "Path", _patched_path)
    assert process_runtime._resolve_postgres_binary("initdb") == str(fake_initdb)


def test_select_available_port_offset_avoids_bound_14000():
    """Concurrent local jobs on the same VM must not collide on 127.0.0.1:14000."""
    import socket
    from fi.alk.harness.process_runtime import _JOB_SHARED_BASE, _select_available_port_offset

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", _JOB_SHARED_BASE))
        holder.listen(1)
        offset = _select_available_port_offset(
            ordinals={"world-db": 0, "agent": 1},
            job_shared=frozenset({"world-db"}),
            fixed_ports={},
            effective_instances=2,
        )
        assert offset >= 2000
        assert _JOB_SHARED_BASE + offset != _JOB_SHARED_BASE


def test_prepare_runtime_work_preserves_surface_metadata_and_security(tmp_path):
    """_prepare_runtime_work must copy job.metadata (desktop_environment, browser_local_world,
    site_host_aliases) into work/job.json so validation & CUA certification actually start surfaces."""
    import json
    from fi.alk.harness.authoring_runtime_validation import _prepare_runtime_work
    from fi.alk.harness.job import (
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        SandboxSecurityPolicy,
        SourceKind,
    )
    from fi.simulate.runtime.spec import RuntimeRequirements

    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text("{}", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    job = HarnessJob(
        job_id="desk-1",
        run_id="desk-1",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(kind=SourceKind.LOCAL_REPOSITORY, local_path=str(tmp_path)),
        agent=AgentConnection(connector="auto"),
        runtime=RuntimeRequirements(parallelism=1, cpu_units=8, memory_mb=32000),
        security=SandboxSecurityPolicy(allowed_egress_domains=["gateway.futureagi.com"]),
        metadata={
            "desktop_environment": {"enabled": True, "width": 1280, "height": 800, "local_world": True},
            "site_host_aliases": {"dle.plaksha.edu.in": "dle-plaksha.test"},
        },
    )
    _prepare_runtime_work(job, work, secrets_path, local_runtime=True)
    written = json.loads((work / "job.json").read_text(encoding="utf-8"))
    assert written["runtime"] == {"cpu_units": 8, "memory_mb": 32000}
    assert written["metadata"]["desktop_environment"]["enabled"] is True
    assert written["metadata"]["site_host_aliases"] == {"dle.plaksha.edu.in": "dle-plaksha.test"}
    assert written["security"]["allowed_egress_domains"] == ["gateway.futureagi.com"]
