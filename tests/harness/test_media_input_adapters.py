"""Tests for MediaInput protocol support across callback and subprocess HTTP adapters."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _callback_adapter_source,
    _subprocess_adapter_source,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CALLBACK_ADAPTER_PATH = REPO_ROOT / "src/fi/alk/harness/callback_http_adapter.py"
SUBPROCESS_ADAPTER_PATH = REPO_ROOT / "src/fi/alk/harness/subprocess_http_adapter.py"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def callback_adapter_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    (tmp_path / "dummy_cb.py").write_text(
        "def reply(prompt: str) -> str:\n    return prompt\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", "dummy_cb:reply")
    spec = importlib.util.spec_from_file_location(
        "media_cb_adapter_module", CALLBACK_ADAPTER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _multimodal_image_payload() -> dict[str, Any]:
    return {
        "thread_id": "t-img-1",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extract the invoice total."},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                    },
                ],
            }
        ],
        "metadata": {
            "media": [
                {
                    "path": "/work/inputs/inv1/media.png",
                    "mime": "image/png",
                    "sha256": "deadbeef",
                    "bytes": 123,
                }
            ]
        },
    }


def _multimodal_audio_payload() -> dict[str, Any]:
    return {
        "thread_id": "t-aud-1",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Transcribe the caller message."},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": "UklGRg==", "format": "wav"},
                    },
                ],
            }
        ],
        "metadata": {
            "media": [
                {
                    "path": "/work/inputs/aud1/media.wav",
                    "mime": "audio/wav",
                    "sha256": "cafebabe",
                    "bytes": 456,
                }
            ]
        },
    }


# ---------------------------------------------------------------------------
# 1. Embedded adapter source sync
# ---------------------------------------------------------------------------


def test_bundle_author_embedded_adapters_stay_in_sync() -> None:
    assert _callback_adapter_source() == CALLBACK_ADAPTER_PATH.read_text(
        encoding="utf-8"
    )
    assert _subprocess_adapter_source() == SUBPROCESS_ADAPTER_PATH.read_text(
        encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 2. callback_http_adapter: messages, metadata, str, and media_path callbacks
# ---------------------------------------------------------------------------


def test_messages_callback_preserves_multimodal_parts_and_receives_metadata(
    callback_adapter_module: Any,
) -> None:
    captured: dict[str, Any] = {}

    def agent(messages: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
        captured["messages"] = messages
        captured["metadata"] = metadata
        return "ok"

    payload = _multimodal_image_payload()
    assert callback_adapter_module._call_with_introspection(agent, payload) == "ok"
    assert captured["messages"] == payload["messages"]
    assert isinstance(captured["messages"][0]["content"], list)
    assert captured["messages"][0]["content"][1]["type"] == "image_url"
    assert captured["metadata"]["media"] == payload["metadata"]["media"]


def test_messages_kwargs_callback_receives_multimodal_parts_and_metadata(
    callback_adapter_module: Any,
) -> None:
    captured: dict[str, Any] = {}

    def agent(messages: list[dict[str, Any]], **kwargs: Any) -> str:
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return "ok"

    payload = _multimodal_audio_payload()
    assert callback_adapter_module._call_with_introspection(agent, payload) == "ok"
    assert captured["messages"] == payload["messages"]
    assert captured["messages"][0]["content"][1]["type"] == "input_audio"
    assert captured["kwargs"]["metadata"]["media"] == payload["metadata"]["media"]

    # Backwards compatibility: when metadata is absent, do not inject unexpected kwargs.
    captured.clear()
    plain_payload = {
        "thread_id": "t-plain",
        "messages": [{"role": "user", "content": "hello"}],
    }
    assert callback_adapter_module._call_with_introspection(agent, plain_payload) == "ok"
    assert captured["kwargs"] == {}


def test_messages_only_callback_preserves_multimodal_parts_without_metadata_arg(
    callback_adapter_module: Any,
) -> None:
    seen: list[Any] = []

    def agent(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return "done"

    payload = _multimodal_image_payload()
    assert callback_adapter_module._call_with_introspection(agent, payload) == "done"
    assert seen[0] == payload["messages"]


def test_str_callback_receives_text_and_attached_file_lines(
    callback_adapter_module: Any,
) -> None:
    def prompt_agent(prompt: str) -> str:
        return prompt

    def positional_agent(user_request: str) -> str:
        return user_request

    payload = _multimodal_image_payload()
    expected = (
        "Extract the invoice total.\n"
        "Attached file: /work/inputs/inv1/media.png (image/png)"
    )
    assert (
        callback_adapter_module._call_with_introspection(prompt_agent, payload)
        == expected
    )
    assert (
        callback_adapter_module._call_with_introspection(positional_agent, payload)
        == expected
    )


def test_str_callback_handles_multiple_media_single_dict_and_missing_paths(
    callback_adapter_module: Any,
) -> None:
    def agent(prompt: str) -> str:
        return prompt

    multi_payload = {
        "thread_id": "t-multi",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "Compare these pages."}],
            }
        ],
        "metadata": {
            "media": [
                {"path": "/work/inputs/inv1/page1.png", "mime": "image/png"},
                {"mime": "image/png"},  # missing path -> skipped
                {"path": "", "mime": "image/png"},  # empty path -> skipped
                {"path": "/work/inputs/inv1/page2.png", "mime": "image/png"},
            ]
        },
    }
    assert callback_adapter_module._call_with_introspection(agent, multi_payload) == (
        "Compare these pages.\n"
        "Attached file: /work/inputs/inv1/page1.png (image/png)\n"
        "Attached file: /work/inputs/inv1/page2.png (image/png)"
    )

    # Single dict metadata.media normalized cleanly.
    single_dict_payload = {
        "thread_id": "t-single",
        "messages": [{"role": "user", "content": "Read audio"}],
        "metadata": {
            "media": {"path": "/work/inputs/aud1/clip.wav", "mime": "audio/wav"}
        },
    }
    assert (
        callback_adapter_module._call_with_introspection(agent, single_dict_payload)
        == "Read audio\nAttached file: /work/inputs/aud1/clip.wav (audio/wav)"
    )

    # Content part carrying path directly (without metadata.media) is also supported.
    part_path_payload = {
        "thread_id": "t-part-path",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "OCR this."},
                    {
                        "type": "image_url",
                        "path": "/work/inputs/inv2/doc.png",
                        "mime": "image/png",
                        "image_url": {"url": "data:image/png;base64,AAAA"},
                    },
                ],
            }
        ],
    }
    assert (
        callback_adapter_module._call_with_introspection(agent, part_path_payload)
        == "OCR this.\nAttached file: /work/inputs/inv2/doc.png (image/png)"
    )

    # Media-only payload (no text part) produces no leading newline.
    media_only_payload = {
        "thread_id": "t-media-only",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAAA"},
                    }
                ],
            }
        ],
        "metadata": {
            "media": [{"path": "/work/inputs/inv3/only.png", "mime": "image/png"}]
        },
    }
    assert (
        callback_adapter_module._call_with_introspection(agent, media_only_payload)
        == "Attached file: /work/inputs/inv3/only.png (image/png)"
    )


def test_media_path_and_media_parameter_injection(
    callback_adapter_module: Any,
) -> None:
    payload = _multimodal_image_payload()

    def path_only(media_path: str) -> str:
        return media_path

    def prompt_and_path(prompt: str, media_path: str) -> dict[str, str]:
        return {"prompt": prompt, "media_path": media_path}

    def positional_and_path(user_text: str, media_path: str = "") -> dict[str, str]:
        return {"user_text": user_text, "media_path": media_path}

    def media_list_cb(media: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return media

    assert (
        callback_adapter_module._call_with_introspection(path_only, payload)
        == "/work/inputs/inv1/media.png"
    )
    assert callback_adapter_module._call_with_introspection(
        prompt_and_path, payload
    ) == {
        "prompt": (
            "Extract the invoice total.\n"
            "Attached file: /work/inputs/inv1/media.png (image/png)"
        ),
        "media_path": "/work/inputs/inv1/media.png",
    }
    assert callback_adapter_module._call_with_introspection(
        positional_and_path, payload
    ) == {
        "user_text": (
            "Extract the invoice total.\n"
            "Attached file: /work/inputs/inv1/media.png (image/png)"
        ),
        "media_path": "/work/inputs/inv1/media.png",
    }
    assert (
        callback_adapter_module._call_with_introspection(media_list_cb, payload)
        == payload["metadata"]["media"]
    )

    # Without media, media_path is empty string and media is empty list.
    plain_payload = {
        "thread_id": "t-none",
        "messages": [{"role": "user", "content": "plain text"}],
    }
    assert callback_adapter_module._call_with_introspection(path_only, plain_payload) == ""
    assert (
        callback_adapter_module._call_with_introspection(media_list_cb, plain_payload)
        == []
    )


def test_callback_adapter_http_invoke_end_to_end_media_input(tmp_path: Path) -> None:
    (tmp_path / "media_agents.py").write_text(
        "import json\n"
        "def multimodal_agent(messages, metadata=None):\n"
        "    return json.dumps({'messages': messages, 'metadata': metadata})\n",
        encoding="utf-8",
    )
    script = tmp_path / "adapter.py"
    script.write_text(_callback_adapter_source(), encoding="utf-8")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            **os.environ,
            "ALK_CALLBACK_ENTRYPOINT": "media_agents:multimodal_agent",
            "PORT": str(port),
            "PYTHONPATH": os.pathsep.join(
                [str(tmp_path), os.environ.get("PYTHONPATH", "")]
            ),
        },
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                time.sleep(0.1)

        payload = _multimodal_image_payload()
        req = urllib.request.Request(
            f"{base}/invoke",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        echoed = json.loads(body["content"])
        assert echoed["messages"] == payload["messages"]
        assert echoed["metadata"]["media"] == payload["metadata"]["media"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# 3. subprocess_http_adapter: {ALK_MEDIA_PATH}, ALK_MEDIA_PATH, ALK_MEDIA_JSON
# ---------------------------------------------------------------------------


def _start_subprocess_adapter(
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    input_spec: dict[str, Any] | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread, dict[str, Any]]:
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(command))
    if input_spec is None:
        monkeypatch.delenv("ALK_SUBPROCESS_INPUT", raising=False)
    else:
        monkeypatch.setenv("ALK_SUBPROCESS_INPUT", json.dumps(input_spec))
    namespace: dict[str, Any] = {"__name__": "compiled_media_subprocess_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, namespace


def _post_payload(
    server: ThreadingHTTPServer, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    port = server.server_address[1]
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/invoke",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_subprocess_expand_command_media_placeholders_and_no_double_expand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, thread, ns = _start_subprocess_adapter(monkeypatch, ["echo", "ok"])
    try:
        expanded, changed = ns["_expand_command"](
            [
                "python",
                "extract.py",
                "{ALK_MEDIA_PATH}",
                "--alt={{ALK_MEDIA_PATH}}",
                "--env=$ALK_MEDIA_PATH",
                "--braced=${ALK_MEDIA_PATH}",
                "--prompt={ALK_USER_MESSAGE}",
                "--keep=$ALK_MEDIA_PATH_EXTRA",
            ],
            "read {ALK_MEDIA_PATH} and $ALK_MEDIA_PATH",
            {"ALK_MEDIA_PATH": "/work/inputs/inv1/media.png"},
            media_path="/work/inputs/inv1/media.png",
        )
        assert changed is True
        assert expanded == [
            "python",
            "extract.py",
            "/work/inputs/inv1/media.png",
            "--alt=/work/inputs/inv1/media.png",
            "--env=/work/inputs/inv1/media.png",
            "--braced=/work/inputs/inv1/media.png",
            "--prompt=read {ALK_MEDIA_PATH} and $ALK_MEDIA_PATH",
            "--keep=$ALK_MEDIA_PATH_EXTRA",
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_subprocess_adapter_stdin_json_substitutes_media_path_and_sets_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_script = tmp_path / "extract.py"
    cli_script.write_text(
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'media_path': os.environ.get('ALK_MEDIA_PATH'),\n"
        "    'media_json': json.loads(os.environ.get('ALK_MEDIA_JSON', '[]')),\n"
        "    'user_msg': os.environ.get('ALK_USER_MESSAGE'),\n"
        "    'stdin_payload': json.loads(sys.stdin.read()),\n"
        "}))\n",
        encoding="utf-8",
    )
    server, thread, _ = _start_subprocess_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script), "--file", "{ALK_MEDIA_PATH}"],
        input_spec=None,
    )
    try:
        payload = _multimodal_image_payload()
        status, body = _post_payload(server, payload)
        assert status == 200
        result = json.loads(body["content"])
        assert result["argv"] == ["--file", "/work/inputs/inv1/media.png"]
        assert result["media_path"] == "/work/inputs/inv1/media.png"
        assert result["media_json"] == payload["metadata"]["media"]
        assert result["user_msg"] == "Extract the invoice total."
        assert result["stdin_payload"]["messages"] == payload["messages"]

        # Graceful degradation when metadata.media is absent.
        plain_payload = {
            "thread_id": "t-no-media",
            "messages": [{"role": "user", "content": "plain turn"}],
            "new_message": {"role": "user", "content": "plain turn"},
        }
        status2, body2 = _post_payload(server, plain_payload)
        assert status2 == 200
        result2 = json.loads(body2["content"])
        assert result2["argv"] == ["--file", ""]
        assert result2["media_path"] == ""
        assert result2["media_json"] == []
        assert result2["user_msg"] == "plain turn"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_subprocess_adapter_argv_and_temp_file_modes_substitute_media_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_script = tmp_path / "cli_media.py"
    cli_script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "file_text = ''\n"
        "if '--prompt-file' in argv:\n"
        "    file_text = Path(argv[argv.index('--prompt-file') + 1]).read_text(encoding='utf-8')\n"
        "print(json.dumps({\n"
        "    'argv': argv,\n"
        "    'file_text': file_text,\n"
        "    'media_path': os.environ.get('ALK_MEDIA_PATH'),\n"
        "    'media_json': json.loads(os.environ.get('ALK_MEDIA_JSON', '[]')),\n"
        "}))\n",
        encoding="utf-8",
    )
    payload = _multimodal_image_payload()

    # 1. argv mode: {ALK_MEDIA_PATH} in static args + utterance inserted at arg_index
    server_argv, thread_argv, _ = _start_subprocess_adapter(
        monkeypatch,
        command=[
            sys.executable,
            str(cli_script),
            "--image",
            "{ALK_MEDIA_PATH}",
            "--prompt",
        ],
        input_spec={"mode": "argv", "arg_index": 5},
    )
    try:
        status, body = _post_payload(server_argv, payload)
        assert status == 200
        res = json.loads(body["content"])
        assert res["argv"] == [
            "--image",
            "/work/inputs/inv1/media.png",
            "--prompt",
            "Extract the invoice total.",
        ]
        assert res["media_path"] == "/work/inputs/inv1/media.png"
        assert res["media_json"] == payload["metadata"]["media"]
    finally:
        server_argv.shutdown()
        server_argv.server_close()
        thread_argv.join(timeout=5)

    # 2. temp_file mode: {ALK_MEDIA_PATH} in static args + prompt temp file at arg_index
    server_tf, thread_tf, _ = _start_subprocess_adapter(
        monkeypatch,
        command=[
            sys.executable,
            str(cli_script),
            "--image",
            "{ALK_MEDIA_PATH}",
            "--prompt-file",
        ],
        input_spec={"mode": "temp_file", "arg_index": 5, "filename": "prompt.txt"},
    )
    try:
        status, body = _post_payload(server_tf, payload)
        assert status == 200
        res = json.loads(body["content"])
        assert res["argv"][:3] == [
            "--image",
            "/work/inputs/inv1/media.png",
            "--prompt-file",
        ]
        assert res["argv"][3].endswith("prompt.txt")
        assert res["file_text"] == "Extract the invoice total."
        assert res["media_path"] == "/work/inputs/inv1/media.png"
        assert res["media_json"] == payload["metadata"]["media"]
    finally:
        server_tf.shutdown()
        server_tf.server_close()
        thread_tf.join(timeout=5)


def test_subprocess_adapter_normalizes_single_dict_media_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_script = tmp_path / "env_dump.py"
    cli_script.write_text(
        "import json, os\n"
        "print(json.dumps({\n"
        "    'media_path': os.environ.get('ALK_MEDIA_PATH'),\n"
        "    'media_json': json.loads(os.environ.get('ALK_MEDIA_JSON', '[]')),\n"
        "}))\n",
        encoding="utf-8",
    )
    server, thread, _ = _start_subprocess_adapter(
        monkeypatch,
        command=[sys.executable, str(cli_script)],
        input_spec={"mode": "stdin_text"},
    )
    try:
        payload = {
            "thread_id": "t-dict",
            "messages": [{"role": "user", "content": "transcribe"}],
            "metadata": {
                "media": {"path": "/work/inputs/aud2/voice.wav", "mime": "audio/wav"}
            },
        }
        status, body = _post_payload(server, payload)
        assert status == 200
        res = json.loads(body["content"])
        assert res["media_path"] == "/work/inputs/aud2/voice.wav"
        assert res["media_json"] == [
            {"path": "/work/inputs/aud2/voice.wav", "mime": "audio/wav"}
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
