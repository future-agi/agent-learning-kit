from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from fi.alk.harness import input_requests
from fi.alk.harness.diagnostics import DiagnosticLocation, RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.input_requests import (
    AwaitingInput,
    InputAnswer,
    InputEvidence,
    InputPolicy,
    InputRequest,
    InputType,
    await_answer,
    clear_request,
    load_build_input_env,
    question_id,
    write_build_input_env,
    write_request,
)


def _sample_request(
    *,
    type_: InputType = InputType.CHOOSE_ENTRYPOINT,
    subject: str = "entrypoint",
    secret: bool = False,
    options: tuple[str, ...] = ("agent/main.py", "agent/server.py"),
    reason_code: str = ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS.value,
) -> InputRequest:
    return InputRequest(
        question_id=question_id(type_, subject),
        type=type_,
        subject=subject,
        secret=secret,
        options=options,
        evidence=(InputEvidence(path="agent/main.py", line=1),),
        reason_code=reason_code,
        asked_at=1765450000.0,
    )


def test_schemas_reject_extra_keys_and_invalid_fields() -> None:
    qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    with pytest.raises(ValidationError):
        InputRequest(
            question_id=qid,
            type=InputType.CHOOSE_ENTRYPOINT,
            subject="entrypoint",
            options=("a.py", "b.py"),
            reason_code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS.value,
            unexpected="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        InputAnswer(
            question_id=qid,
            action="answer",
            value="a.py",
            extra_field="nope",  # type: ignore[call-arg]
        )

    for bad_path in (
        "/abs/path.py",
        "../escape.py",
        "./a.py",
        "a//b.py",
        "a/./b.py",
        "work/a.py",
        "run/a.py",
    ):
        with pytest.raises(ValidationError):
            InputEvidence(path=bad_path, line=1)

    with pytest.raises(ValidationError):
        InputAnswer(question_id=qid, action="park_now", value="forbidden")

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY"),
            type=InputType.SUPPLY_MISSING_ENV_VAR,
            subject="AMAP_API_KEY",
            secret=False,
            evidence=(InputEvidence(path="app.py", line=1),),
            reason_code=ReasonCode.RUNTIME_ENV_VAR_MISSING.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.SUPPLY_MISSING_ENV_VAR, "APP_REGION"),
            type=InputType.SUPPLY_MISSING_ENV_VAR,
            subject="APP_REGION",
            secret=False,
            evidence=(),
            reason_code=ReasonCode.RUNTIME_ENV_VAR_MISSING.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=qid,
            type=InputType.CHOOSE_ENTRYPOINT,
            subject="entrypoint",
            options=("a.py",),
            reason_code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=qid,
            type=InputType.CHOOSE_ENTRYPOINT,
            subject="entrypoint",
            options=tuple(f"ep_{i}.py" for i in range(9)),
            reason_code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.CHOOSE_BUILD_OVERRIDE, "shell_cmd"),
            type=InputType.CHOOSE_BUILD_OVERRIDE,
            subject="shell_cmd",
            options=("rm -rf /",),
            reason_code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_version"),
            type=InputType.CHOOSE_BUILD_OVERRIDE,
            subject="python_version",
            options=("3.9",),
            reason_code=ReasonCode.PYTHON_VERSION_UNSUPPORTED.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_extras"),
            type=InputType.CHOOSE_BUILD_OVERRIDE,
            subject="python_extras",
            options=(),
            reason_code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_extras"),
            type=InputType.CHOOSE_BUILD_OVERRIDE,
            subject="python_extras",
            options=tuple(f"extra{i}" for i in range(9)),
            reason_code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED.value,
        )

    with pytest.raises(ValidationError):
        InputRequest(
            question_id=question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_extras"),
            type=InputType.CHOOSE_BUILD_OVERRIDE,
            subject="python_extras",
            options=("a" * 41,),
            reason_code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED.value,
        )


def test_question_id_is_stable_and_c6_formatted() -> None:
    first = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    second = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    other = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "OTHER_API_KEY")

    assert first == second
    assert first != other
    assert first.startswith("q_")
    assert len(first) == 18


def test_write_request_uses_o_excl_mode_0600_and_replaces_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    req_path = tmp_path / "run" / "input-request.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    req_path.parent.mkdir(parents=True, exist_ok=True)
    req_path.write_text("stale-untrusted-data", encoding="utf-8")

    observed_flags: list[tuple[int, int]] = []
    real_open = os.open

    def spy_open(path, flags, mode=0o777):
        if Path(path) == req_path:
            observed_flags.append((flags, mode))
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", spy_open)
    req = _sample_request()
    write_request(req)

    assert len(observed_flags) == 1
    flags, mode = observed_flags[0]
    assert flags & os.O_EXCL
    assert flags & os.O_CREAT
    assert mode == 0o600
    assert stat.S_IMODE(req_path.stat().st_mode) == 0o600
    parsed = json.loads(req_path.read_text(encoding="utf-8"))
    assert parsed["schema_version"] == 1
    assert parsed["question_id"] == req.question_id
    assert parsed["options"] == ["agent/main.py", "agent/server.py"]


def test_await_answer_returns_within_one_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ans_path = tmp_path / "input-answer.json"
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    req = _sample_request()
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt
        ans_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "question_id": req.question_id,
                    "action": "answer",
                    "value": "agent/server.py",
                }
            ),
            encoding="utf-8",
        )

    answer = asyncio.run(
        await_answer(
            req,
            warm_seconds=600,
            sleeper=fake_sleep,
            clock=lambda: now[0],
            poll=2.0,
        )
    )
    assert answer.action == "answer"
    assert answer.value == "agent/server.py"
    assert len(sleeps) == 1
    assert sleeps[0] == 2.0


def test_await_answer_times_out_at_600s_with_fake_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ans_path = tmp_path / "input-answer.json"
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    req = _sample_request()
    now = [0.0]

    async def fake_sleep(dt: float) -> None:
        now[0] += dt

    with pytest.raises(AwaitingInput) as exc_info:
        asyncio.run(
            await_answer(
                req,
                warm_seconds=600,
                sleeper=fake_sleep,
                clock=lambda: now[0],
                poll=2.0,
            )
        )
    assert exc_info.value.request == req
    assert now[0] == pytest.approx(600.0)


def test_await_answer_raises_immediately_on_park_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ans_path = tmp_path / "input-answer.json"
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    req = _sample_request()
    ans_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "question_id": req.question_id,
                "action": "park_now",
            }
        ),
        encoding="utf-8",
    )
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)

    with pytest.raises(AwaitingInput) as exc_info:
        asyncio.run(
            await_answer(
                req,
                warm_seconds=600,
                sleeper=fake_sleep,
                clock=lambda: 0.0,
            )
        )
    assert exc_info.value.request == req
    assert sleeps == []


def test_await_answer_turns_secret_answer_into_park(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ans_path = tmp_path / "input-answer.json"
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    req = _sample_request(
        type_=InputType.SUPPLY_MISSING_ENV_VAR,
        subject="AMAP_API_KEY",
        secret=True,
        options=(),
        reason_code=ReasonCode.RUNTIME_ENV_VAR_MISSING.value,
    )
    ans_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "question_id": req.question_id,
                "action": "answer",
                "value": "sk-secret-must-never-be-consumed",
            }
        ),
        encoding="utf-8",
    )

    async def fail_sleep(_dt: float) -> None:
        raise AssertionError("should park immediately without sleeping")

    with pytest.raises(AwaitingInput) as exc_info:
        asyncio.run(
            await_answer(
                req,
                warm_seconds=600,
                sleeper=fail_sleep,
                clock=lambda: 0.0,
            )
        )
    assert exc_info.value.request == req
    assert "sk-secret-must-never-be-consumed" not in str(exc_info.value)
    assert not ans_path.exists()


def test_await_answer_ignores_non_option_value_and_keeps_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ans_path = tmp_path / "input-answer.json"
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    req = _sample_request()
    ans_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "question_id": req.question_id,
                "action": "answer",
                "value": "evil/unoffered.py",
            }
        ),
        encoding="utf-8",
    )
    now = [0.0]
    ticks = [0]

    async def fake_sleep(dt: float) -> None:
        now[0] += dt
        ticks[0] += 1
        if ticks[0] == 3:
            ans_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "question_id": req.question_id,
                        "action": "answer",
                        "value": "agent/main.py",
                    }
                ),
                encoding="utf-8",
            )

    answer = asyncio.run(
        await_answer(
            req,
            warm_seconds=600,
            sleeper=fake_sleep,
            clock=lambda: now[0],
            poll=2.0,
        )
    )
    assert ticks[0] == 3
    assert answer.value == "agent/main.py"


def test_policy_from_job_capability_gating_and_warm_seconds_clamping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_INPUT_WARM_SECONDS", raising=False)
    assert InputPolicy.from_job(SimpleNamespace(metadata={})).enabled is False
    assert (
        InputPolicy.from_job(
            SimpleNamespace(metadata={"input_requests": {"version": True}})
        ).enabled
        is False
    )
    assert (
        InputPolicy.from_job(
            SimpleNamespace(metadata={"input_requests": {"version": 2}})
        ).enabled
        is False
    )

    clamped_low = InputPolicy.from_job(
        SimpleNamespace(metadata={"input_requests": {"version": 1, "warm_seconds": 10}})
    )
    assert clamped_low.enabled is True
    assert clamped_low.warm_seconds == 60

    clamped_high = InputPolicy.from_job(
        SimpleNamespace(
            metadata={"input_requests": {"version": 1, "warm_seconds": 9999}}
        )
    )
    assert clamped_high.warm_seconds == 900

    monkeypatch.setenv("ALK_INPUT_WARM_SECONDS", "120")
    from_env = InputPolicy.from_job(
        SimpleNamespace(metadata={"input_requests": {"version": 1}})
    )
    assert from_env.warm_seconds == 120


def test_policy_apply_rechecks_membership_and_forbids_secrets_in_build_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "main.py").write_text("print('main')\n", encoding="utf-8")
    (tmp_path / "agent" / "server.py").write_text("print('server')\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "config.py").write_text(
        "\n" * 11 + "REGION = os.getenv('SERVICE_REGION')\n", encoding="utf-8"
    )
    policy = InputPolicy(enabled=True, warm_seconds=600)
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("agent/main.py", "agent/server.py"),
    )
    req = policy.question_for(reason, source=tmp_path)
    assert req is not None

    forged = InputAnswer(
        question_id=req.question_id,
        action="answer",
        value="agent/not_offered.py",
    )
    with pytest.raises(ValueError, match="input_answer_not_allowed"):
        policy.apply(forged)

    valid = InputAnswer(
        question_id=req.question_id,
        action="answer",
        value="agent/server.py",
    )
    policy.apply(valid)
    assert policy.entrypoint_choice() == "agent/server.py"

    # Non-secret env var writes build-inputs.json with 0600, secret env var is forbidden.
    authoring = tmp_path / "authoring"
    written = write_build_input_env(authoring, "APP_REGION", "us-east-1")
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert load_build_input_env(authoring) == {"APP_REGION": "us-east-1"}

    with pytest.raises(ValueError, match="build_input_secret_forbidden"):
        write_build_input_env(authoring, "AMAP_API_KEY", "sk-never")
    with pytest.raises(ValueError, match="build_input_env_name_invalid"):
        write_build_input_env(authoring, "PATH", "/tmp")

    req_path = tmp_path / "req.json"
    ans_path = tmp_path / "ans.json"
    req_path.write_text("{}", encoding="utf-8")
    ans_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    clear_request()
    assert not req_path.exists()
    assert not ans_path.exists()

    # Evidence location conversion filters relative paths properly.
    env_policy = InputPolicy(enabled=True, warm_seconds=600)
    env_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("SERVICE_REGION",),
        evidence=(DiagnosticLocation(source_path="app/config.py", line=12),),
    )
    env_req = env_policy.question_for(env_reason, source=tmp_path)
    assert env_req is not None
    assert env_req.secret is False
    assert env_req.evidence == (InputEvidence(path="app/config.py", line=12),)


def test_write_request_clears_stale_answer_file_and_merge_preserves_readiness_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.input_requests import merge_job_input_state

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    req_path.parent.mkdir(parents=True)
    ans_path.write_text('{"planted": true}', encoding="utf-8")
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)

    write_request(_sample_request())
    assert req_path.is_file()
    assert not ans_path.exists()

    # Readiness answer carried into reloaded job prevents re-asking or exceeding 2 total.
    readiness_job = SimpleNamespace(
        metadata={"input_requests": {"version": 1, "warm_seconds": 600}}
    )
    reloaded_job = SimpleNamespace(
        metadata={"input_requests": {"version": 1, "warm_seconds": 600}}
    )
    p1 = InputPolicy.from_job(readiness_job)
    r1 = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC, owner=RepairOwner.SOURCE
    )
    q1 = p1.question_for(r1, source=tmp_path)
    assert q1 is not None
    p1.apply(
        InputAnswer(
            question_id=q1.question_id,
            action="answer",
            value="ignore_and_resolve",
        )
    )

    merge_job_input_state(readiness_job, reloaded_job)
    p2 = InputPolicy.from_job(reloaded_job)
    assert p2.node_lockfile_override() == "ignore_and_resolve"
    # Same question is not asked again after reload.
    assert p2.question_for(r1, source=tmp_path) is None
    # Only 1 more question allowed (total cap 2 across readiness + final).
    (tmp_path / "a.py").write_text("print('a')\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("print('b')\n", encoding="utf-8")
    r2 = FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED, owner=RepairOwner.SOURCE
    )
    assert p2.question_for(r2, source=tmp_path) is not None
    r3 = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )
    assert p2.question_for(r3, source=tmp_path) is None


def test_admit_cases_fixture_parity(tmp_path: Path) -> None:
    fixture_path = Path(__file__).parent / "fixtures" / "alk_admit_cases.v1.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    assert tuple(fixture["native_pythons"]) == input_requests._native_pythons()
    assert (
        tuple(fixture["node_lockfile_options"]) == input_requests.NODE_LOCKFILE_OPTIONS
    )
    assert fixture["max_python_extras"] == input_requests.MAX_PYTHON_EXTRAS
    assert fixture["max_python_extra_chars"] == input_requests.MAX_PYTHON_EXTRA_CHARS
    assert fixture["max_entrypoint_options"] == input_requests.MAX_ENTRYPOINT_OPTIONS
    assert (
        tuple(fixture["entrypoint_extensions"]) == input_requests.ENTRYPOINT_EXTENSIONS
    )
    assert (
        fixture["callback_entrypoint_regex"]
        == input_requests.CALLBACK_ENTRYPOINT_RE.pattern
    )

    for case in fixture["cases"]:
        case_dir = tmp_path / case["id"]
        case_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in case["files"].items():
            file_path = case_dir / rel_path
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8")

        raw_reason = case["reason"]
        reason = FailureReason(
            code=ReasonCode(raw_reason["code"]),
            owner=RepairOwner(raw_reason["owner"]),
            candidates=tuple(raw_reason.get("candidates", ())),
            evidence=tuple(
                DiagnosticLocation(source_path=ev["path"], line=ev["line"])
                for ev in raw_reason.get("evidence", ())
            ),
        )
        policy = InputPolicy(enabled=True, warm_seconds=600)
        req = policy.question_for(reason, source=case_dir)

        if not case["expect_admit"]:
            assert req is None, f"expected reject for fixture case {case['id']}"
            continue

        assert req is not None, f"expected admit for fixture case {case['id']}"
        expected = case["request"]
        assert req.type.value == expected["type"], case["id"]
        assert req.subject == expected["subject"], case["id"]
        assert req.secret is expected["secret"], case["id"]
        assert list(req.options) == expected["options"], case["id"]
        assert [{"path": ev.path, "line": ev.line} for ev in req.evidence] == expected[
            "evidence"
        ], case["id"]
        assert req.reason_code == expected["reason_code"], case["id"]
        assert req.question_id == question_id(req.type, req.subject), case["id"]


def test_admit_parity_hardening_cr_symlinks_oversize_and_top_level_callback(
    tmp_path: Path,
) -> None:
    # 1. Lone \r line endings + \r\x85 never crash tokenizer and match raw-bytes decoding.
    cr_repo = tmp_path / "cr_repo"
    cr_repo.mkdir()
    (cr_repo / "cfg.py").write_bytes(b"a = 1\r# comment\r\x85 x\n")
    cr_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("APP_REGION",),
        evidence=(DiagnosticLocation(source_path="cfg.py", line=1),),
    )
    assert InputPolicy(enabled=True).question_for(cr_reason, source=cr_repo) is None

    # Raw bytes keep lone \r (no newline normalization), matching PLAT-3 archive decode:
    # in JS, `//` runs until `\n`, so a lone `\r` does NOT end the comment.
    (cr_repo / "cr_comment.js").write_bytes(
        b"// c\rprocess.env.APP_REGION\nconst x = 1;\n"
    )
    cr_comment_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("APP_REGION",),
        evidence=(DiagnosticLocation(source_path="cr_comment.js", line=1),),
    )
    assert (
        InputPolicy(enabled=True).question_for(cr_comment_reason, source=cr_repo)
        is None
    )

    # 2. Oversized (> 512 KiB) entrypoint files are rejected (PLAT-3 skips them from archive index).
    big_repo = tmp_path / "big_repo"
    big_repo.mkdir()
    (big_repo / "small.py").write_text("print('small')\n", encoding="utf-8")
    (big_repo / "huge.py").write_bytes(b"# " + b"a" * (512 * 1024 + 10) + b"\n")
    big_reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("small.py", "huge.py"),
    )
    assert InputPolicy(enabled=True).question_for(big_reason, source=big_repo) is None

    # 3. Symlinks (leaf file or parent dir) are rejected across env evidence, entrypoints, and module:fn.
    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / "real_dir").mkdir()
    (sym_repo / "real_dir" / "real.py").write_text(
        "import os\ndef agent_callback(m):\n    return os.environ['APP_REGION']\n",
        encoding="utf-8",
    )
    (sym_repo / "link.py").symlink_to(sym_repo / "real_dir" / "real.py")
    (sym_repo / "linkdir").symlink_to(sym_repo / "real_dir")

    for bad_ev_path in ("link.py", "linkdir/real.py"):
        ev_reason = FailureReason(
            code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
            owner=RepairOwner.SOURCE,
            candidates=("APP_REGION",),
            evidence=(DiagnosticLocation(source_path=bad_ev_path, line=3),),
        )
        assert (
            InputPolicy(enabled=True).question_for(ev_reason, source=sym_repo) is None
        )

    ep_sym_reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("real_dir/real.py", "link.py", "linkdir/real.py"),
    )
    assert (
        InputPolicy(enabled=True).question_for(ep_sym_reason, source=sym_repo) is None
    )

    cb_sym_reason = FailureReason(
        code=ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=(
            "real_dir.real:agent_callback",
            "link:agent_callback",
            "linkdir.real:agent_callback",
        ),
    )
    assert (
        InputPolicy(enabled=True).question_for(cb_sym_reason, source=sym_repo) is None
    )

    # 4. Exact 128/129 path length boundary (matching PLAT-3 MAX_PATH_LENGTH = 128).
    long_repo = tmp_path / "long_repo"
    exact_128 = "/".join(["d" * 30] * 4) + "/a.py"
    assert len(exact_128) == 128
    over_129 = "/".join(["d" * 30] * 4) + "/ab.py"
    assert len(over_129) == 129
    for rel in (exact_128, over_129):
        (long_repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (long_repo / rel).write_text(
            "import os\nVAL = os.environ['APP_REGION']\n", encoding="utf-8"
        )
    ok_128_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("APP_REGION",),
        evidence=(DiagnosticLocation(source_path=exact_128, line=2),),
    )
    assert (
        InputPolicy(enabled=True).question_for(ok_128_reason, source=long_repo)
        is not None
    )
    bad_129_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("APP_REGION",),
        evidence=(DiagnosticLocation(source_path=over_129, line=2),),
    )
    assert (
        InputPolicy(enabled=True).question_for(bad_129_reason, source=long_repo) is None
    )

    # 5. Symlinked or > 1 MiB pyproject.toml is ignored for both scripts and extras.
    outside_pyproject = tmp_path / "outside_pyproject.toml"
    outside_pyproject.write_text(
        '[project]\nname = "demo"\n[project.optional-dependencies]\nvoice = ["httpx"]\n'
        '[project.scripts]\ncli = "demo:cli"\nserver = "demo:server"\n',
        encoding="utf-8",
    )
    sym_pyp_repo = tmp_path / "sym_pyp_repo"
    sym_pyp_repo.mkdir()
    (sym_pyp_repo / "pyproject.toml").symlink_to(outside_pyproject)
    assert input_requests.declared_python_extras(sym_pyp_repo) == ()
    assert input_requests._declared_pyproject_scripts(sym_pyp_repo) == set()

    big_pyp_repo = tmp_path / "big_pyp_repo"
    big_pyp_repo.mkdir()
    (big_pyp_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[project.optional-dependencies]\nvoice = ["httpx"]\n'
        '[project.scripts]\ncli = "demo:cli"\nserver = "demo:server"\n'
        + "# "
        + "x" * (1_048_576 + 10)
        + "\n",
        encoding="utf-8",
    )
    assert input_requests.declared_python_extras(big_pyp_repo) == ()
    assert input_requests._declared_pyproject_scripts(big_pyp_repo) == set()
