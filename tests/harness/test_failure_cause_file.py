from __future__ import annotations

import importlib.metadata
import json
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from fi.alk.harness import hosted_authoring_entrypoint as entrypoint
from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.diagnostics import DiagnosticLocation, RepairOwner
from fi.alk.harness.failure_reasons import (
    FAILURE_CAUSE_SCHEMA_VERSION,
    MAX_CANDIDATES,
    MAX_EVIDENCE,
    MAX_FAILURE_CAUSE_BYTES,
    FailureReason,
    ReasonCode,
)
from fi.alk.harness.job import FailureCause


def test_write_failure_cause_v2_shape_and_kit_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)
    monkeypatch.setenv("ALK_BUILD_ID", "912fb023-dirty")

    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("agent/main.py", "agent/server.py"),
        evidence=(DiagnosticLocation(source_path="pyproject.toml", line=14),),
    )
    entrypoint._write_failure_cause("runtime_validation_failed", reason=reason)

    raw = cause_path.read_bytes()
    assert len(raw) <= MAX_FAILURE_CAUSE_BYTES
    body = json.loads(raw.decode("utf-8"))
    assert body == {
        "schema_version": FAILURE_CAUSE_SCHEMA_VERSION,
        "cause": "runtime_validation_failed",
        "reason": {
            "code": "generated_runtime_entrypoint_ambiguous",
            "owner": "source",
            "candidates": ["agent/main.py", "agent/server.py"],
        },
        "evidence": [{"path": "pyproject.toml", "line": 14}],
        "kit_version": importlib.metadata.version("agent-learning-kit"),
        "kit_sha": "912fb023",
    }
    mode = stat.S_IMODE(cause_path.stat().st_mode)
    assert mode == 0o600


def test_write_failure_cause_omits_kit_sha_when_absent_or_non_sha_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)
    monkeypatch.delenv("ALK_BUILD_ID", raising=False)

    entrypoint._write_failure_cause("agent_exited_before_ready")
    body = json.loads(cause_path.read_text(encoding="utf-8"))
    assert body["schema_version"] == 2
    assert body["cause"] == "agent_exited_before_ready"
    assert body["kit_version"] == importlib.metadata.version("agent-learning-kit")
    assert "kit_sha" not in body
    assert "reason" not in body
    assert "evidence" not in body

    # Dockerfile default revision is not a git sha and must be omitted.
    monkeypatch.setenv("ALK_BUILD_ID", "20260923-parallel-world-slots-self-repair")
    entrypoint._write_failure_cause("agent_exited_before_ready")
    body2 = json.loads(cause_path.read_text(encoding="utf-8"))
    assert "kit_sha" not in body2

    # Clean -desktop suffix extracts the leading hex sha.
    monkeypatch.setenv("ALK_BUILD_ID", "abcdef1234567890-desktop")
    entrypoint._write_failure_cause("agent_exited_before_ready")
    body3 = json.loads(cause_path.read_text(encoding="utf-8"))
    assert body3["kit_sha"] == "abcdef1234567890"


def test_write_failure_cause_enforces_8kib_cap_and_truncates_50_candidates_to_12(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)
    monkeypatch.delenv("ALK_BUILD_ID", raising=False)

    fifty_candidates = tuple(f"pkg/sub_{i:02d}/{'a' * 160}.py" for i in range(50))
    twenty_evidence = tuple(
        DiagnosticLocation(source_path=f"pkg/file_{i:02d}.py", line=i + 1)
        for i in range(20)
    )
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=fifty_candidates,
        evidence=twenty_evidence,
    )
    entrypoint._write_failure_cause("runtime_validation_failed", reason=reason)

    raw = cause_path.read_bytes()
    assert len(raw) <= MAX_FAILURE_CAUSE_BYTES
    body = json.loads(raw.decode("utf-8"))
    assert len(body["reason"]["candidates"]) == MAX_CANDIDATES
    assert body["reason"]["candidates"] == list(fifty_candidates[:MAX_CANDIDATES])
    assert len(body["evidence"]) == MAX_EVIDENCE
    assert body["evidence"] == [
        {"path": f"pkg/file_{i:02d}.py", "line": i + 1} for i in range(MAX_EVIDENCE)
    ]


def test_absolute_path_rejected_in_reason_and_never_written_to_failure_cause_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="failure_reason_candidate_must_be_relative"):
        FailureReason(
            code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            owner=RepairOwner.SOURCE,
            candidates=("/work/source/agent.py",),
        )

    with pytest.raises(ValueError, match="failure_reason_candidate_must_be_relative"):
        FailureReason(
            code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            owner=RepairOwner.SOURCE,
            candidates=("../escape.py",),
        )

    with pytest.raises(ValidationError):
        DiagnosticLocation(source_path="/etc/passwd", line=1)

    # Defense-in-depth: even if someone bypasses constructors, _write_failure_cause drops
    # absolute paths, traversal segments, and secret-looking strings.
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)
    bypassed_loc = DiagnosticLocation.model_construct(
        source_path="/work/secret.py", line=7
    )
    good_loc = DiagnosticLocation(source_path="app/main.py", line=12)
    bypassed_reason = object.__new__(FailureReason)
    object.__setattr__(
        bypassed_reason, "code", ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS
    )
    object.__setattr__(bypassed_reason, "owner", RepairOwner.SOURCE)
    object.__setattr__(
        bypassed_reason,
        "candidates",
        (
            "/etc/passwd",
            "../parent.py",
            "sk-my-anthropic-api-key-0123456789",
            "agent/main.py",
        ),
    )
    object.__setattr__(bypassed_reason, "evidence", (bypassed_loc, good_loc))

    entrypoint._write_failure_cause("runtime_validation_failed", reason=bypassed_reason)
    text = cause_path.read_text(encoding="utf-8")
    body = json.loads(text)
    assert body["reason"]["candidates"] == ["agent/main.py"]
    assert body["evidence"] == [{"path": "app/main.py", "line": 12}]
    assert "/etc/passwd" not in text
    assert "/work/secret.py" not in text
    assert "sk-my-anthropic-api-key" not in text


def test_write_failure_cause_o_excl_replaces_planted_symlink_and_sets_0600(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "victim.json"
    target.write_text("original", encoding="utf-8")
    cause_path = tmp_path / "failure-cause.json"
    cause_path.symlink_to(target)
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)

    entrypoint._write_failure_cause(
        FailureCause.VOICE_TRANSPORT_UNSUPPORTED.value,
        reason=FailureReason(
            code=ReasonCode.VOICE_TRANSPORT_UNSUPPORTED,
            owner=RepairOwner.UNSUPPORTED,
        ),
    )

    assert not cause_path.is_symlink()
    assert target.read_text(encoding="utf-8") == "original"
    assert stat.S_IMODE(cause_path.stat().st_mode) == 0o600
    body = json.loads(cause_path.read_text(encoding="utf-8"))
    assert body["cause"] == "voice_transport_unsupported"
    assert body["reason"]["code"] == "voice_transport_unsupported"


def test_hosted_authoring_exit78_writes_reason_and_never_leaks_message_or_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(entrypoint, "establish_isolation", lambda: None)
    monkeypatch.setattr(entrypoint, "_load_values", lambda _path: {})
    monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(entrypoint, "_FAILURE_CAUSE_PATH", cause_path)

    secret_val = "sk-my-anthropic-api-key-9999888877776666"

    def failing_authoring(_argv, *, validate_runtime):
        assert validate_runtime is True
        raise RuntimeValidationError(
            "environment",
            f"raw stderr with /work/source/app.py and {secret_val}",
            cause=FailureCause.AGENT_EXITED_BEFORE_READY,
            reason=FailureReason(
                code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                owner=RepairOwner.SOURCE,
                candidates=("AMAP_API_KEY",),
                evidence=(
                    DiagnosticLocation(source_path="trip_planner/tools.py", line=18),
                ),
            ),
        )

    monkeypatch.setattr(entrypoint, "authoring_main", failing_authoring)
    assert entrypoint.main([]) == 78

    raw_text = cause_path.read_text(encoding="utf-8")
    assert secret_val not in raw_text
    assert "/work/source/app.py" not in raw_text
    assert "raw stderr" not in raw_text

    body = json.loads(raw_text)
    assert body["schema_version"] == 2
    assert body["cause"] == "agent_exited_before_ready"
    assert body["reason"] == {
        "code": "runtime_env_var_missing",
        "owner": "source",
        "candidates": ["AMAP_API_KEY"],
    }
    assert body["evidence"] == [{"path": "trip_planner/tools.py", "line": 18}]


def test_failure_cause_payload_tools_bounded_trimmed_first_and_bad_paths_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness import failure_reasons
    from fi.alk.harness.failure_reasons import (
        MAX_TOOLS,
        build_failure_cause_payload,
    )
    from fi.alk.harness.tool_binding import Binding, ToolBinding

    # Constructor rejects non-relative paths in ToolBinding.
    with pytest.raises(ValueError, match="failure_reason_tool_path_must_be_relative"):
        FailureReason(
            code=ReasonCode.TOOL_NOT_BOUND,
            owner=RepairOwner.SOURCE,
            tools=(
                ToolBinding(
                    tool="verify_requester",
                    code=Binding.FACTORY_CREATED,
                    path="/etc/passwd",
                    line=1,
                ),
            ),
        )

    # 13 tools are capped to 12 in payload.
    thirteen = tuple(
        ToolBinding(
            tool=f"tool_{i:02d}",
            code=Binding.FACTORY_CREATED,
            path="src/tools.ts",
            line=i + 1,
        )
        for i in range(13)
    )
    payload = build_failure_cause_payload(
        FailureCause.TOOL_NOT_BOUND.value,
        FailureReason(
            code=ReasonCode.TOOL_NOT_BOUND,
            owner=RepairOwner.SOURCE,
            candidates=("src/tools.ts",),
            evidence=(DiagnosticLocation(source_path="src/tools.ts", line=3),),
            tools=thirteen,
        ),
        kit_version="0.1.0",
    )
    assert payload["schema_version"] == 2
    assert len(payload["tools"]) == MAX_TOOLS
    assert payload["tools"][0] == {
        "name": "tool_00",
        "binding": "factory_created",
        "path": "src/tools.ts",
        "line": 1,
    }

    # Defense-in-depth: bypassed ToolBinding with bad path drops path/line but keeps the tool binding.
    bypassed = object.__new__(FailureReason)
    object.__setattr__(bypassed, "code", ReasonCode.TOOL_NOT_BOUND)
    object.__setattr__(bypassed, "owner", RepairOwner.SOURCE)
    object.__setattr__(bypassed, "candidates", ())
    object.__setattr__(bypassed, "evidence", ())
    object.__setattr__(
        bypassed,
        "tools",
        (
            ToolBinding(
                tool="bad_path_tool",
                code=Binding.FACTORY_CREATED,
                path="/etc/passwd",
                line=1,
            ),
            ToolBinding(
                tool="good_tool",
                code=Binding.NO_ENTRYPOINT,
            ),
        ),
    )
    cleaned = build_failure_cause_payload(
        FailureCause.TOOL_NOT_BOUND.value, bypassed, kit_version="0.1.0"
    )
    assert cleaned["tools"] == [
        {"name": "bad_path_tool", "binding": "factory_created"},
        {"name": "good_tool", "binding": "no_entrypoint"},
    ]
    assert "/etc/passwd" not in json.dumps(cleaned)

    # Under the byte cap, tools are trimmed before evidence and candidates.
    monkeypatch.setattr(failure_reasons, "MAX_FAILURE_CAUSE_BYTES", 1024)
    some_candidates = tuple(f"pkg/c_{i:02d}/tools.ts" for i in range(4))
    some_evidence = tuple(
        DiagnosticLocation(source_path=f"pkg/e_{i:02d}/tools.ts", line=i + 1)
        for i in range(4)
    )
    many_tools = tuple(
        ToolBinding(
            tool=f"t_{i:02d}_{'z' * 40}",
            code=Binding.FACTORY_CREATED,
            path=f"pkg/t_{i:02d}/tools.ts",
            line=i + 1,
        )
        for i in range(12)
    )
    capped = build_failure_cause_payload(
        FailureCause.TOOL_NOT_BOUND.value,
        FailureReason(
            code=ReasonCode.TOOL_NOT_BOUND,
            owner=RepairOwner.SOURCE,
            candidates=some_candidates,
            evidence=some_evidence,
            tools=many_tools,
        ),
        kit_version="0.1.0",
    )
    encoded = json.dumps(capped, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= 1024
    # Evidence and candidates survive while tools are trimmed first.
    assert len(capped["evidence"]) == len(some_evidence)
    assert len(capped["reason"]["candidates"]) == len(some_candidates)
    assert len(capped.get("tools", [])) < len(many_tools)


def test_failure_cause_payload_enforces_platform_safe_path_re_for_monorepo_and_long_paths() -> (
    None
):
    import re

    from fi.alk.harness.failure_reasons import (
        Binding,
        ToolBinding,
        build_failure_cause_payload,
    )

    platform_safe_path = re.compile(r"^[A-Za-z0-9_./:-]{1,128}$")
    scoped_path = "packages/@acme/hr/src/tools.ts"
    paren_path = "src/app/(agents)/tools.ts"
    long_path = f"packages/{'a' * 126}/tools.ts"  # 144 chars
    assert len(long_path) == 144
    ok_path = "src/tools.ts"

    reason = FailureReason(
        code=ReasonCode.TOOL_NOT_BOUND,
        owner=RepairOwner.SOURCE,
        candidates=(scoped_path, paren_path, long_path, ok_path),
        evidence=(
            DiagnosticLocation(source_path=scoped_path, line=3),
            DiagnosticLocation(source_path=paren_path, line=5),
            DiagnosticLocation(source_path=long_path, line=7),
            DiagnosticLocation(source_path=ok_path, line=9),
        ),
        tools=(
            ToolBinding(
                tool="scoped_tool",
                code=Binding.FACTORY_CREATED,
                path=scoped_path,
                line=3,
            ),
            ToolBinding(
                tool="paren_tool",
                code=Binding.FACTORY_CREATED,
                path=paren_path,
                line=5,
            ),
            ToolBinding(
                tool="long_tool",
                code=Binding.FACTORY_CREATED,
                path=long_path,
                line=7,
            ),
            ToolBinding(
                tool="ok_tool",
                code=Binding.FACTORY_CREATED,
                path=ok_path,
                line=9,
            ),
        ),
    )

    payload = build_failure_cause_payload(
        FailureCause.TOOL_NOT_BOUND.value, reason, kit_version="0.1.0"
    )

    assert payload["reason"] == {
        "code": "tool_not_bound",
        "owner": "source",
        "candidates": [ok_path],
    }
    assert payload["evidence"] == [{"path": ok_path, "line": 9}]
    assert payload["tools"] == [
        {"name": "scoped_tool", "binding": "factory_created"},
        {"name": "paren_tool", "binding": "factory_created"},
        {"name": "long_tool", "binding": "factory_created"},
        {"name": "ok_tool", "binding": "factory_created", "path": ok_path, "line": 9},
    ]
    for cand in payload["reason"]["candidates"]:
        assert platform_safe_path.fullmatch(cand)
    for ev in payload["evidence"]:
        assert platform_safe_path.fullmatch(ev["path"])
    for item in payload["tools"]:
        if "path" in item:
            assert platform_safe_path.fullmatch(item["path"])
