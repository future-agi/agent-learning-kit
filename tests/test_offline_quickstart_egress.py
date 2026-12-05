"""Offline quickstart egress proof and reference-docs drift checks."""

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
from fi.alk.harness import cli as harness_cli
from fi.alk.harness import framework_support

REPO = Path(__file__).resolve().parents[1]
REFERENCE_DOCS = (
    REPO / "docs" / "reference" / "network-boundaries.md",
    REPO / "docs" / "reference" / "runtimes.md",
    REPO / "docs" / "reference" / "bundle-formats.md",
)

# Install a non-loopback socket/DNS guard in the child process. Every blocked
# attempt is appended directly to a parent-owned log file BEFORE raising so a
# caller that swallows `Exception` (such as background telemetry handlers) can
# never hide an attempted external connection.
_GUARD_PREAMBLE = r"""
import os
import socket
import sys

_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_LOG_PATH = sys.argv[1]
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_orig_create_connection = socket.create_connection
_orig_getaddrinfo = socket.getaddrinfo


def _record_blocked(kind, target):
    with open(_LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(f"{kind}:{target!r}\n")
        handle.flush()
        os.fsync(handle.fileno())


def _assert_loopback(kind, address):
    if isinstance(address, tuple) and address and address[0] not in _LOOPBACK:
        _record_blocked(kind, address)
        raise AssertionError(f"non-loopback network forbidden: {address!r}")


def _guarded_connect(self, address):
    _assert_loopback("connect", address)
    return _orig_connect(self, address)


def _guarded_connect_ex(self, address):
    _assert_loopback("connect_ex", address)
    return _orig_connect_ex(self, address)


def _guarded_create_connection(address, *args, **kwargs):
    _assert_loopback("create_connection", address)
    return _orig_create_connection(address, *args, **kwargs)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host not in (None, "", *_LOOPBACK):
        _record_blocked("getaddrinfo", host)
        raise AssertionError(f"non-loopback DNS lookup forbidden: {host!r}")
    return _orig_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.create_connection = _guarded_create_connection
socket.getaddrinfo = _guarded_getaddrinfo
"""

_BLOCKED_CLI_SCRIPT = (
    _GUARD_PREAMBLE
    + "\nfrom fi.alk.cli import main\nraise SystemExit(main(sys.argv[2:]))\n"
)

_BLOCKED_EMIT_RUN_SCRIPT = (
    _GUARD_PREAMBLE
    + r"""
from fi.alk.telemetry import emit_run

summary = emit_run(
    kind="simulate",
    name="offline-egress-regression",
    verdict="passed",
    metrics={"pass_rate": 1.0},
)
print(summary.status)
"""
)


def _load_egress_sink():
    spec = importlib.util.spec_from_file_location(
        "alk_egress_recorder", REPO / "tests" / "harness" / "egress_recorder.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Sink


def _base_env(tmp_path: Path, ledger_dir: Path, extra_env: dict[str, str]) -> dict[str, str]:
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
    return env


def _run_quickstart(
    tmp_path: Path,
    extra_env: dict[str, str],
) -> tuple[Path, Path, dict, dict]:
    project = tmp_path / "project"
    project.mkdir()
    ledger_dir = tmp_path / "ledger"
    guard_log = tmp_path / "egress-guard.log"
    guard_log.write_text("", encoding="utf-8")
    env = _base_env(tmp_path, ledger_dir, extra_env)

    def invoke(*argv: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-c", _BLOCKED_CLI_SCRIPT, str(guard_log), *argv],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        blocked = guard_log.read_text(encoding="utf-8").strip()
        assert blocked == "", f"command {argv!r} attempted non-loopback egress:\n{blocked}"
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


def test_egress_guard_catches_swallowed_non_loopback_attempts(tmp_path: Path) -> None:
    """Negative control: even swallowed socket/DNS attempts are caught via the guard log."""
    guard_log = tmp_path / "egress-guard.log"
    guard_log.write_text("", encoding="utf-8")
    probe_script = (
        _GUARD_PREAMBLE
        + r"""
for call in (
    lambda: socket.create_connection(("example.com", 443), timeout=1),
    lambda: socket.getaddrinfo("example.com", 443),
):
    try:
        call()
    except Exception:
        pass
"""
    )
    result = subprocess.run(
        [sys.executable, "-c", probe_script, str(guard_log)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lines = guard_log.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("create_connection:") for line in lines), lines
    assert any(line.startswith("getaddrinfo:") for line in lines), lines


def test_offline_quickstart_no_keys_zero_egress(tmp_path: Path) -> None:
    _, _, doctor_payload, run_payload = _run_quickstart(tmp_path, {})
    assert doctor_payload["status"] == "passed"
    assert run_payload["status"] == "passed"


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


def test_auto_telemetry_emits_to_sink_while_offline_blocks_egress_and_writes_ledger(
    tmp_path: Path,
) -> None:
    """Prove `ALK_TELEMETRY=offline` actively suppresses egress on an auto-emitting path."""
    Sink = _load_egress_sink()
    for mode, expect_requests in (("auto", True), ("offline", False)):
        case_dir = tmp_path / mode
        case_dir.mkdir()
        ledger_dir = case_dir / "ledger"
        guard_log = case_dir / "egress-guard.log"
        guard_log.write_text("", encoding="utf-8")
        with Sink() as sink:
            env = _base_env(
                case_dir,
                ledger_dir,
                {
                    "ALK_TELEMETRY": mode,
                    "FI_API_KEY": "test-fi-key",
                    "FI_SECRET_KEY": "test-fi-secret",
                    "FI_BASE_URL": sink.url,
                    "FI_TRACES_URL": sink.url,
                    "OTEL_EXPORTER_OTLP_ENDPOINT": sink.url,
                },
            )
            result = subprocess.run(
                [sys.executable, "-c", _BLOCKED_EMIT_RUN_SCRIPT, str(guard_log)],
                cwd=case_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert guard_log.read_text(encoding="utf-8").strip() == ""
            assert result.returncode == 0, result.stderr + result.stdout
            requests = sink.requests()
            if expect_requests:
                assert len(requests) >= 1, "expected ALK_TELEMETRY=auto to hit loopback collector"
            else:
                assert requests == [], f"ALK_TELEMETRY=offline leaked requests: {requests}"
        runs_jsonl = ledger_dir / "runs.jsonl"
        assert runs_jsonl.is_file(), f"expected local ledger row in mode={mode}"
        rows = [
            json.loads(line)
            for line in runs_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(rows) == 1
        assert rows[0]["phase"] == "simulate"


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

    missing_env = sorted(
        name
        for name in env_vars
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", corpus)
    )
    assert missing_env == [], f"Reference docs name env vars not found in src/fi/: {missing_env}"

    missing_flags = sorted(
        flag
        for flag in flags
        if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])", corpus)
    )
    assert missing_flags == [], f"Reference docs name CLI flags not found in src/fi/: {missing_flags}"

    # Verify the documented harness subcommands register --on, --telemetry, and --local-only.
    parser = harness_cli.build_parser()
    for stage, required in (
        ("auto", ["--path", "."]),
        ("run", ["--name", "example"]),
        ("simulate", ["--name", "example"]),
    ):
        parsed = parser.parse_args([stage, *required, "--on", "local", "--telemetry", "offline"])
        assert parsed.on == "local"
        assert parsed.telemetry == "offline"
        parsed_local = parser.parse_args([stage, *required, "--local-only"])
        assert parsed_local.local_only is True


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
    opt_in_cmd_pattern = re.compile(
        r"(?:--live\b|--sandbox\s+docker\b|\bharness\s+(?:auto|author|simulate)\b)"
    )
    seen_opt_in: set[str] = set()
    for path in sorted((REPO / "docs").rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            continue
        end = text.find("\n---\n", 4)
        frontmatter = yaml.safe_load(text[4:end])
        if not isinstance(frontmatter, dict):
            continue
        rel = str(path.relative_to(REPO)).replace(os.sep, "/")
        body = text[end + len("\n---\n"):]
        if frontmatter.get("opt_in_lane") is True:
            seen_opt_in.add(rel)
            first_fence = body.find("```")
            assert first_fence != -1, f"{rel} has opt_in_lane: true but no command block"
            before_first_cmd = body[:first_fence]
            assert re.search(r"(?m)^\*\*Needs:\*\*", before_first_cmd), (
                f"{rel} has opt_in_lane: true but no **Needs:** line before its first command"
            )
        elif frontmatter.get("opt_in_lane") is False:
            bash_blocks = re.findall(r"```(?:bash|sh|shell)\n(.*?)```", body, re.S)
            for block in bash_blocks:
                assert not opt_in_cmd_pattern.search(block), (
                    f"{rel} has opt_in_lane: false but includes an opt-in command:\n{block}"
                )
    assert expected_opt_in <= seen_opt_in


def test_supported_frameworks_page_states_local_run_requirement() -> None:
    page = (REPO / "docs" / "frameworks" / "supported.md").read_text(encoding="utf-8")
    assert "Only a row marked proven at Run is supported for local runs." in page
    assert page == framework_support.markdown_page()
