"""Offline quickstart egress proof and reference-docs drift checks (T37 / TH-10524)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

from fi.alk import trinity
from fi.alk.harness import framework_support

REPO = Path(__file__).resolve().parents[1]
REFERENCE_DOCS = (
    REPO / "docs" / "reference" / "network-boundaries.md",
    REPO / "docs" / "reference" / "runtimes.md",
    REPO / "docs" / "reference" / "bundle-formats.md",
)

# Run the real `agent-learn` CLI entrypoint in a child process with non-loopback
# sockets blocked, so any accidental external connection fails loudly while the
# loopback Sink records any local-endpoint attempt.
_BLOCKED_CLI_SCRIPT = r"""
import socket
import sys
from fi.alk.cli import main

_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_orig_create_connection = socket.create_connection
_orig_getaddrinfo = socket.getaddrinfo


def _assert_loopback(address):
    if isinstance(address, tuple) and address and address[0] not in _LOOPBACK:
        raise AssertionError(f"non-loopback network forbidden: {address!r}")


def _guarded_connect(self, address):
    _assert_loopback(address)
    return _orig_connect(self, address)


def _guarded_connect_ex(self, address):
    _assert_loopback(address)
    return _orig_connect_ex(self, address)


def _guarded_create_connection(address, *args, **kwargs):
    _assert_loopback(address)
    return _orig_create_connection(address, *args, **kwargs)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host not in (None, "", *_LOOPBACK):
        raise AssertionError(f"non-loopback DNS lookup forbidden: {host!r}")
    return _orig_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.create_connection = _guarded_create_connection
socket.getaddrinfo = _guarded_getaddrinfo

raise SystemExit(main(sys.argv[1:]))
"""


def _load_egress_sink():
    spec = importlib.util.spec_from_file_location(
        "alk_egress_recorder", REPO / "tests" / "harness" / "egress_recorder.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Sink


def _run_quickstart(
    tmp_path: Path,
    extra_env: dict[str, str],
) -> tuple[Path, Path, dict, dict]:
    project = tmp_path / "project"
    project.mkdir()
    ledger_dir = tmp_path / "ledger"

    # Allowlist child env so no ambient host credentials or endpoints leak in.
    env = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT")
        if name in os.environ
    }
    env.update(
        HOME=str(tmp_path),
        AGENT_LEARNING_LEDGER_PATH=str(ledger_dir),
        NO_PROXY="*",
        PYTHONPATH=str(REPO / "src"),
        **extra_env,
    )

    def invoke(*argv: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-c", _BLOCKED_CLI_SCRIPT, *argv],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (
            f"command {argv!r} failed (rc={result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
        return result

    doctor_proc = invoke("doctor")
    doctor_payload = json.loads(doctor_proc.stdout)
    assert doctor_payload["status"] == "passed", doctor_payload

    invoke("init", ".", "--preset", "run")
    invoke("run", "manifests/run.json", "--output", "artifacts/run.json")

    artifact = project / "artifacts" / "run.json"
    assert artifact.is_file(), "offline quickstart did not write artifacts/run.json"
    run_payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert run_payload["kind"] == "agent-learning.run.v1", run_payload
    assert run_payload["status"] == "passed", run_payload
    return project, ledger_dir, doctor_payload, run_payload


def test_offline_quickstart_no_keys_zero_egress(tmp_path: Path) -> None:
    Sink = _load_egress_sink()
    with Sink() as sink:
        _, _, doctor_payload, run_payload = _run_quickstart(tmp_path, {})
        assert doctor_payload["status"] == "passed"
        assert run_payload["status"] == "passed"
        assert sink.requests() == []


def test_offline_quickstart_with_fi_keys_and_telemetry_offline_writes_ledger(
    tmp_path: Path,
) -> None:
    Sink = _load_egress_sink()
    with Sink() as sink:
        _, ledger_dir, _, run_payload = _run_quickstart(
            tmp_path,
            {
                "ALK_TELEMETRY": "offline",
                "FI_API_KEY": "test-fi-key",
                "FI_SECRET_KEY": "test-fi-secret",
                "AGENT_LEARNING_API_KEY": "test-alk-key",
                "AGENT_LEARNING_SECRET_KEY": "test-alk-secret",
                "FI_BASE_URL": sink.url,
                "FI_TRACES_URL": sink.url,
                "HARNESS_PLATFORM_URL": sink.url,
                "OTEL_EXPORTER_OTLP_ENDPOINT": sink.url,
                "AGENTCC_BASE_URL": sink.url,
            },
        )
        assert run_payload["status"] == "passed"
        assert sink.requests() == []

    runs_jsonl = ledger_dir / "runs.jsonl"
    assert runs_jsonl.is_file(), "ALK_TELEMETRY=offline must still write a local ledger row"
    rows = [
        json.loads(line)
        for line in runs_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 1, "expected at least one ledger row"
    assert any(
        row.get("schema") == "agent-learning.ledger-row.v1"
        and row.get("kind") == "agent-learning.run.v1"
        and row.get("run_id")
        for row in rows
    ), rows


def _src_corpus() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((REPO / "src" / "fi").rglob("*.py"))
    )


def test_reference_docs_env_vars_and_flags_exist_in_src() -> None:
    corpus = _src_corpus()
    env_pattern = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]*\b")
    flag_pattern = re.compile(r"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]+)")

    env_vars: set[str] = set()
    flags: set[str] = set()
    for doc in REFERENCE_DOCS:
        text = doc.read_text(encoding="utf-8")
        for forbidden in (
            "agent-learn connect",
            "AGENT_LEARN_NO_UPDATE_CHECK",
            "NO_UPDATE_CHECK",
            "fi sim local",
        ):
            assert forbidden not in text, f"{doc.name} must not reference {forbidden!r}"

        # Extract backticked code spans and fenced code blocks.
        segments = re.findall(r"```[^\n]*\n(.*?)```", text, re.S)
        segments += re.findall(r"`([^`\n]+)`", text)
        for segment in segments:
            env_vars.update(env_pattern.findall(segment))
            flags.update(flag_pattern.findall(segment))

    assert {"ALK_TELEMETRY", "ALK_EXECUTION", "AGENT_LEARNING_TELEMETRY", "AGENTCC_API_KEY"} <= env_vars
    assert {"--on", "--telemetry", "--local-only", "--preset", "--output"} <= flags

    missing_env = sorted(name for name in env_vars if name not in corpus)
    assert missing_env == [], f"Reference docs name env vars not found in src/fi/: {missing_env}"

    missing_flags = sorted(flag for flag in flags if flag not in corpus)
    assert missing_flags == [], f"Reference docs name CLI flags not found in src/fi/: {missing_flags}"


def test_reference_docs_pass_docs_executability_gate(monkeypatch) -> None:
    monkeypatch.setattr(trinity, "_execute_docs_backing_fresh", lambda *_: None)
    status = trinity._release_docs_executability_status(REPO, [])
    ours = {str(path.relative_to(REPO)).replace(os.sep, "/") for path in REFERENCE_DOCS}
    for kind in ("metadata_errors", "claims_errors"):
        found = [entry for entry in status[kind] if entry.get("path") in ours]
        assert found == [], (kind, found)
    assert status["index_errors"] == []
    indexed = {page["path"] for page in status["pages"]}
    assert ours <= indexed


def test_opt_in_docs_pages_declare_needs_before_first_command() -> None:
    expected_opt_in = {
        "docs/eval/benchmark-sandboxes.md",
        "docs/frameworks/bedrock.md",
        "docs/frameworks/cerebras.md",
        "docs/frameworks/cohere.md",
        "docs/frameworks/deepseek.md",
        "docs/frameworks/fireworks.md",
        "docs/frameworks/huggingface.md",
        "docs/frameworks/instructor.md",
        "docs/frameworks/litellm.md",
        "docs/frameworks/portkey.md",
        "docs/frameworks/strands.md",
        "docs/frameworks/together.md",
        "docs/frameworks/xai.md",
    }
    seen_opt_in: set[str] = set()
    for path in sorted((REPO / "docs").rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            continue
        end = text.find("\n---\n", 4)
        frontmatter = yaml.safe_load(text[4:end])
        if not isinstance(frontmatter, dict) or frontmatter.get("opt_in_lane") is not True:
            continue
        rel = str(path.relative_to(REPO)).replace(os.sep, "/")
        seen_opt_in.add(rel)
        body = text[end + len("\n---\n"):]
        first_fence = body.find("```")
        assert first_fence != -1, f"{rel} has opt_in_lane: true but no command block"
        before_first_cmd = body[:first_fence]
        assert re.search(r"(?m)^\*\*Needs:\*\*", before_first_cmd), (
            f"{rel} has opt_in_lane: true but no **Needs:** line before its first command"
        )
    assert expected_opt_in <= seen_opt_in


def test_supported_frameworks_page_states_local_run_requirement() -> None:
    page = (REPO / "docs" / "frameworks" / "supported.md").read_text(encoding="utf-8")
    assert "Only a row marked proven at Run is supported for local runs." in page
    assert page == framework_support.markdown_page()
