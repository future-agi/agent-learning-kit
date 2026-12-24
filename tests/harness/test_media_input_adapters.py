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


# ---------------------------------------------------------------------------
# 4. P1-6, P2-3, P2-12 regressions: path_param, modes, containment, remap
# ---------------------------------------------------------------------------


def test_callback_adapter_honors_path_param_via_env_metadata_and_contract(
    callback_adapter_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _multimodal_image_payload()

    def predict(image_path: str) -> str:
        return image_path

    def extract_input(input: str) -> str:  # noqa: A002
        return input

    def kw_agent(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    # 1) ALK_MEDIA_PATH_PARAM env var binds custom parameter name.
    monkeypatch.setenv("ALK_MEDIA_PATH_PARAM", "image_path")
    assert (
        callback_adapter_module._call_with_introspection(predict, payload)
        == "/work/inputs/inv1/media.png"
    )
    monkeypatch.delenv("ALK_MEDIA_PATH_PARAM")

    # 2) metadata["media_input"] overrides path_param & mode (even when param collides with _PROMPT_PARAMS).
    meta_payload = {
        **payload,
        "metadata": {
            **payload["metadata"],
            "media_input": {
                "entry": "mod:extract_input",
                "mode": "file_path",
                "path_param": "input",
            },
        },
    }
    assert (
        callback_adapter_module._call_with_introspection(extract_input, meta_payload)
        == "/work/inputs/inv1/media.png"
    )
    kw_res = callback_adapter_module._call_with_introspection(kw_agent, meta_payload)
    assert kw_res["input"] == "/work/inputs/inv1/media.png"
    assert kw_res["media_path"] == "/work/inputs/inv1/media.png"

    # 3) ALK_CONTRACT_PATH loads media_input persisted by bind_media_input.
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(
            {
                "agent": "ocr_cb",
                "media_input": {
                    "entry": "mod:predict",
                    "mode": "file_path",
                    "path_param": "image_path",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ALK_CONTRACT_PATH", str(contract_path))
    assert (
        callback_adapter_module._call_with_introspection(predict, payload)
        == "/work/inputs/inv1/media.png"
    )


def test_callback_adapter_honors_all_media_input_modes(
    callback_adapter_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _multimodal_image_payload()

    def msg_agent(messages: list[dict[str, Any]], image_path: str = "unset") -> dict[str, Any]:
        return {"messages": messages, "image_path": image_path}

    def prompt_agent(prompt: str) -> str:
        return prompt

    def positional_agent(doc_file: str) -> str:
        return doc_file

    # Mode: content_parts -> keeps multimodal content blocks, omits file path & attached-file lines.
    monkeypatch.setenv("ALK_MEDIA_INPUT_MODE", "content_parts")
    monkeypatch.setenv("ALK_MEDIA_PATH_PARAM", "image_path")
    cp_res = callback_adapter_module._call_with_introspection(msg_agent, payload)
    assert isinstance(cp_res["messages"][0]["content"], list)
    assert cp_res["messages"][0]["content"][1]["type"] == "image_url"
    assert cp_res["image_path"] == "unset"
    assert (
        callback_adapter_module._call_with_introspection(prompt_agent, payload)
        == "Extract the invoice total."
    )

    # Mode: file_path -> strips base64 content parts, binds path_param and single unmatched positional.
    monkeypatch.setenv("ALK_MEDIA_INPUT_MODE", "file_path")
    fp_res = callback_adapter_module._call_with_introspection(msg_agent, payload)
    assert isinstance(fp_res["messages"][0]["content"], str)
    assert "Attached file: /work/inputs/inv1/media.png" in fp_res["messages"][0]["content"]
    assert fp_res["image_path"] == "/work/inputs/inv1/media.png"
    assert (
        callback_adapter_module._call_with_introspection(positional_agent, payload)
        == "/work/inputs/inv1/media.png"
    )

    # Mode: cli_arg -> same file-path-oriented delivery without base64 blocks.
    monkeypatch.setenv("ALK_MEDIA_INPUT_MODE", "cli_arg")
    cli_res = callback_adapter_module._call_with_introspection(msg_agent, payload)
    assert isinstance(cli_res["messages"][0]["content"], str)
    assert cli_res["image_path"] == "/work/inputs/inv1/media.png"

    # Mode: both -> delivers both multimodal content blocks AND path_param.
    monkeypatch.setenv("ALK_MEDIA_INPUT_MODE", "both")
    both_res = callback_adapter_module._call_with_introspection(msg_agent, payload)
    assert isinstance(both_res["messages"][0]["content"], list)
    assert both_res["messages"][0]["content"][1]["type"] == "image_url"
    assert both_res["image_path"] == "/work/inputs/inv1/media.png"


def test_callback_adapter_rejects_unsafe_media_paths(
    callback_adapter_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def path_cb(media_path: str) -> str:
        return media_path

    # 1) Path traversal (..) rejected.
    traversal_payload = {
        "thread_id": "t-bad-1",
        "messages": [{"role": "user", "content": "read"}],
        "metadata": {
            "media": [{"path": "/work/inputs/inv1/../../private/ground_truth/inv1.json"}]
        },
    }
    with pytest.raises(ValueError, match="unsafe media_path"):
        callback_adapter_module._call_with_introspection(path_cb, traversal_payload)

    # 2) Paths under private/ rejected.
    private_payload = {
        "thread_id": "t-bad-2",
        "messages": [{"role": "user", "content": "read"}],
        "metadata": {"media": [{"path": "/work/private/ground_truth/inv1.json"}]},
    }
    with pytest.raises(ValueError, match="unsafe media_path"):
        callback_adapter_module._call_with_introspection(path_cb, private_payload)

    # 3) Symlinks and out-of-root paths rejected when ALK_MEDIA_ALLOWED_ROOT is set.
    inputs_root = tmp_path / "inputs"
    sc_dir = inputs_root / "inv1"
    sc_dir.mkdir(parents=True)
    ok_media = sc_dir / "media.png"
    ok_media.write_bytes(b"\x89PNG\r\n\x1a\n")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")
    link = sc_dir / "link.png"
    link.symlink_to(outside)

    monkeypatch.setenv("ALK_MEDIA_ALLOWED_ROOT", str(inputs_root))
    ok_payload = {
        "thread_id": "t-ok",
        "messages": [{"role": "user", "content": "read"}],
        "metadata": {"media": [{"path": str(ok_media), "mime": "image/png"}]},
    }
    assert callback_adapter_module._call_with_introspection(path_cb, ok_payload) == str(ok_media)

    outside_payload = {
        "thread_id": "t-out",
        "messages": [{"role": "user", "content": "read"}],
        "metadata": {"media": [{"path": str(outside), "mime": "image/png"}]},
    }
    with pytest.raises(ValueError, match="outside allowed input root"):
        callback_adapter_module._call_with_introspection(path_cb, outside_payload)

    link_payload = {
        "thread_id": "t-link",
        "messages": [{"role": "user", "content": "read"}],
        "metadata": {"media": [{"path": str(link), "mime": "image/png"}]},
    }
    with pytest.raises(ValueError, match="symlink rejected"):
        callback_adapter_module._call_with_introspection(path_cb, link_payload)


def test_callback_adapter_single_pass_simultaneous_answer_mapping(
    callback_adapter_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Chained mapping {a -> b, b -> c} must NOT double-remap or delete b.
    chained = json.loads(
        callback_adapter_module.apply_answer_mapping(
            json.dumps({"a": 1, "b": 2, "keep": 3}),
            {"a": "b", "b": "c"},
        )
    )
    assert chained == {"b": 1, "c": 2, "keep": 3}

    # Cyclic swap {a -> b, b -> a} must preserve both values.
    swapped = json.loads(
        callback_adapter_module.apply_answer_mapping(
            json.dumps({"a": "first", "b": "second"}),
            {"a": "b", "b": "a"},
        )
    )
    assert swapped == {"a": "second", "b": "first"}

    # P1-6: _invoke MUST NOT apply answer_mapping inside the adapter so the controller
    # applies chained/cyclic answer_mapping exactly once (avoiding double-remapping).
    monkeypatch.setattr(
        callback_adapter_module,
        "CALLBACK",
        lambda prompt: json.dumps({"amount": 100, "total": 118}),
    )
    body = callback_adapter_module._invoke(
        {
            "thread_id": "t-remap",
            "messages": [{"role": "user", "content": "extract"}],
            "metadata": {
                "media_input": {
                    "answer_mapping": {"amount": "total", "total": "grand_total"}
                }
            },
        }
    )
    assert json.loads(body["content"]) == {"amount": 100, "total": 118}


def test_p2_3_callback_adapter_blocks_private_and_traversal_without_allowed_root(
    callback_adapter_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-3: Containment blocks .., /private/, bundle/private/, and mixed-case Private/
    even when neither ALK_MEDIA_ALLOWED_ROOT nor ALK_INPUTS_ROOT is set."""
    monkeypatch.delenv("ALK_MEDIA_ALLOWED_ROOT", raising=False)
    monkeypatch.delenv("ALK_INPUTS_ROOT", raising=False)

    def path_cb(media_path: str) -> str:
        return media_path

    for unsafe_path in (
        "/work/inputs/inv1/../../etc/passwd",
        "../private/ground_truth/inv1.json",
        "/private/ground_truth/inv1.json",
        "/work/bundle/private/ground_truth/inv1.json",
        "private/ground_truth/inv1.json",
        "/work/Private/ground_truth/inv1.json",
    ):
        payload = {
            "thread_id": "t-unsafe",
            "messages": [{"role": "user", "content": "read"}],
            "metadata": {"media": [{"path": unsafe_path, "mime": "image/png"}]},
        }
        with pytest.raises(ValueError, match="unsafe media_path"):
            callback_adapter_module._call_with_introspection(path_cb, payload)


def test_p1_6_bundle_author_emits_media_input_env_and_hosted_chat_target_passes_file_path(
    tmp_path: Path,
) -> None:
    """P1-6: Production-shaped test proving bundle_author_v2 emits ALK_MEDIA_INPUT_JSON
    into callback process env, predict(image_path) receives the file path (not prompt text),
    HostedChatTarget forwards contract.media_input, and answer_mapping is applied ONCE
    controller-side."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import resolve_environment_plan
    from fi.alk.harness.bundle_v2 import SourceProcess
    from fi.alk.harness.chat_call_runner import HostedChatTarget
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.materialized_runner import apply_answer_mapping

    repo = tmp_path / "ocr_repo"
    repo.mkdir()
    (repo / "agent.py").write_text(
        "import json\n"
        "def predict(image_path: str) -> str:\n"
        "    return json.dumps({'seen_arg': image_path, 'amount': 100, 'total': 118})\n",
        encoding="utf-8",
    )

    binding = {
        "entry": "agent:predict",
        "mode": "file_path",
        "path_param": "image_path",
        "answer_mapping": {"amount": "total", "total": "grand_total"},
    }
    job = HarnessJob.model_validate(
        {
            "job_id": "job-p1-6",
            "run_id": "run-p1-6",
            "execution": "hosted",
            "runtime": {"isolation": "dedicated_vm"},
            "source": {
                "kind": "github",
                "repository": "example/ocr_repo",
                "visibility": "public",
                "commit_sha": "a" * 40,
            },
            "agent": {"connector": "auto"},
        }
    )
    plan = resolve_environment_plan(
        repo,
        job,
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={
            "language": "python",
            "interface": {"kind": "callable", "entrypoint": "agent:predict"},
        },
        contract_media_input=binding,
    )
    control_proc = next(
        p for p in plan.processes if isinstance(p, SourceProcess) and p.name == plan.control_service
    )
    assert control_proc.environment["ALK_CALLBACK_ENTRYPOINT"] == "agent:predict"
    assert "ALK_MEDIA_INPUT_JSON" in control_proc.environment
    assert json.loads(control_proc.environment["ALK_MEDIA_INPUT_JSON"]) == binding

    # Launch real callback_http_adapter subprocess using ONLY the planned env (no monkeypatch.setenv!)
    script = tmp_path / "adapter.py"
    script.write_text(_callback_adapter_source(), encoding="utf-8")
    port = _free_port()
    proc_env = {
        **{
            k: v
            for k, v in os.environ.items()
            if not k.startswith("ALK_MEDIA_") and k != "ALK_CONTRACT_PATH"
        },
        "PORT": str(port),
        "ALK_CALLBACK_ENTRYPOINT": control_proc.environment["ALK_CALLBACK_ENTRYPOINT"],
        "ALK_MEDIA_INPUT_JSON": control_proc.environment["ALK_MEDIA_INPUT_JSON"],
        "PYTHONPATH": os.pathsep.join([str(repo), os.environ.get("PYTHONPATH", "")]),
    }
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env=proc_env,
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

        # Send a production-shaped multimodal payload (metadata has ONLY `media`, no `media_input`).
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

        # Adapter passed the file path (not prompt text) and left answer_mapping un-applied!
        raw_out = json.loads(body["content"])
        assert raw_out == {
            "seen_arg": "/work/inputs/inv1/media.png",
            "amount": 100,
            "total": 118,
        }

        # Controller applies answer_mapping ONCE -> exact single-pass chained remap!
        mapped = json.loads(apply_answer_mapping(body["content"], binding["answer_mapping"]))
        assert mapped == {
            "seen_arg": "/work/inputs/inv1/media.png",
            "total": 100,
            "grand_total": 118,
        }
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # Also verify HostedChatTarget forwards contract.media_input in turn metadata.
    captured_inputs: list[Any] = []

    class _FakeWrapper:
        async def call(self, agent_input: Any) -> Any:
            captured_inputs.append(agent_input)
            return SimpleNamespace(content="ok", tool_calls=[], metadata={})

    contract = AgentContract(agent="ocr_cb", modality="chat", media_input=binding)
    target = HostedChatTarget(
        wrapper=_FakeWrapper(),
        contract=contract,
        world=SimpleNamespace(calls=[]),  # type: ignore[arg-type]
        scenario_key="inv1",
        scenario_id="sc-inv1",
        first_turn_media={
            "content": [
                {"type": "text", "text": "Extract invoice"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ],
            "media": [{"path": "/work/inputs/inv1/media.png", "mime": "image/png"}],
        },
    )
    asyncio.run(target.say("Extract invoice"))
    assert len(captured_inputs) == 1
    assert captured_inputs[0].metadata["media_input"] == binding
    assert captured_inputs[0].metadata["media"][0]["path"] == "/work/inputs/inv1/media.png"
