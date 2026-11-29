"""`fi ci gate`: submission, verdict polling, exit codes and the summary, with HTTP mocked."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
from typer.testing import CliRunner

from fi.cli import ci_gate
from fi.cli.assertions.exit_codes import ExitCode
from fi.cli.commands import ci as ci_command
from fi.cli.main import app

BASE = "https://platform.test"
SUBMIT_URL = f"{BASE}/sdk/api/v1/evaluate-pipeline/"
VERDICT_URL = f"{BASE}/sdk/api/v1/evaluate-pipeline/verdict/"

GATES_YAML = """
gates:
  - eval_template: task_completion
    min: 80
  - eval_template: toxicity
    max_drop: 2
"""


def _response(status: int, body: Any = None, headers: dict[str, str] | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = b"" if body is None else json.dumps(body).encode("utf-8")
    response.headers.update(headers or {})
    return response


def _wrapped(result: dict[str, Any]) -> dict[str, Any]:
    """The platform's success wrapper."""
    return {"status": True, "result": result}


def _gate(template: str, passed: bool | None, **extra: Any) -> dict[str, Any]:
    row = {
        "eval_template": template,
        "candidate": 90.0,
        "baseline": 91.0,
        "delta": -1.0,
        "min": None,
        "max_drop": None,
        "passed": passed,
        "reason": "met" if passed else "below_min",
    }
    row.update(extra)
    return row


def _completed(verdict: str, gates: list[dict[str, Any]]) -> dict[str, Any]:
    return _wrapped(
        {
            "status": "completed",
            "message": "done",
            "verdict": verdict,
            "candidate": {"version": "abc1234", "id": "c"},
            "baseline": {"version": "base123", "id": "b"},
            "gates": gates,
        }
    )


PASSING = [
    _gate("task_completion", True, min=80),
    _gate("toxicity", True, max_drop=2),
]
PROCESSING = _wrapped({"status": "processing", "message": "Evaluations are being processed."})


class FakeSession:
    """Answers POSTs per URL from queues; the last response for a URL repeats."""

    def __init__(self, routes: dict[str, list[Any]]) -> None:
        self.routes = {url: list(responses) for url, responses in routes.items()}
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, json: Any = None, headers: Any = None, timeout: Any = None) -> requests.Response:
        self.calls.append({"url": url, "json": json, "headers": headers})
        queue = self.routes.get(url)
        if not queue:
            raise AssertionError(f"unexpected POST {url}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def urls(self) -> list[str]:
        return [call["url"] for call in self.calls]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Path]:
    gates = tmp_path / "gates.yaml"
    gates.write_text(GATES_YAML)
    data = tmp_path / "evals.jsonl"
    data.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"eval_template": "task_completion", "inputs": {"input": "q1", "output": "a1"}},
                {"eval_template": "task_completion", "inputs": {"input": "q2", "output": "a2"}},
                {"eval_template": "toxicity", "inputs": {"output": ["a1", "a2"]}, "model_name": "turing_flash"},
            ]
        )
        + "\n"
    )
    return {"gates": gates, "data": data, "dir": tmp_path}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_API_KEY", "test-api-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("GITHUB_SHA", "abc1234def5678")
    monkeypatch.delenv("FI_BASE_URL", raising=False)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(ci_gate.time, "sleep", fake.sleep)
    monkeypatch.setattr(ci_gate.time, "monotonic", fake.time)
    return fake


def _install(monkeypatch: pytest.MonkeyPatch, session: FakeSession) -> None:
    real = ci_command.GateClient

    def factory(**kwargs: Any) -> ci_gate.GateClient:
        return real(session=session, **kwargs)

    monkeypatch.setattr(ci_command, "GateClient", factory)


def _invoke(files: dict[str, Path], *extra: str, data: bool = True) -> Any:
    args = [
        "ci",
        "gate",
        "--project",
        "my-agent",
        "--baseline-version",
        "base123",
        "--gates",
        str(files["gates"]),
        "--base-url",
        BASE,
        "--report",
        str(files["dir"] / "out" / "report.json"),
        "--summary",
        str(files["dir"] / "out" / "summary.md"),
        "--poll-interval",
        "5",
    ]
    if data:
        args += ["--data", str(files["data"])]
    return CliRunner().invoke(app, args + list(extra))


def _report(files: dict[str, Path]) -> dict[str, Any]:
    return json.loads((files["dir"] / "out" / "report.json").read_text())


# --------------------------------------------------------------------------- verdicts


def test_pass_submits_once_then_polls_and_exits_0(monkeypatch, files, env, clock):
    session = FakeSession(
        {
            SUBMIT_URL: [_response(200, _wrapped({"evaluation_run_id": "r1"}))],
            VERDICT_URL: [_response(200, PROCESSING), _response(200, _completed("pass", PASSING))],
        }
    )
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.SUCCESS, result.output
    assert session.urls() == [SUBMIT_URL, VERDICT_URL, VERDICT_URL]
    submit = session.calls[0]
    assert submit["headers"]["X-Api-Key"] == "test-api-key"
    assert submit["headers"]["X-Secret-Key"] == "test-secret-key"
    assert submit["json"] == {
        "project_name": "my-agent",
        "version": "abc1234",
        "eval_data": [
            {"eval_template": "task_completion", "inputs": {"input": ["q1", "q2"], "output": ["a1", "a2"]}},
            {"eval_template": "toxicity", "inputs": {"output": ["a1", "a2"]}, "model_name": "turing_flash"},
        ],
    }
    assert session.calls[1]["json"] == {
        "project_name": "my-agent",
        "candidate_version": "abc1234",
        "baseline_version": "base123",
        "gates": [
            {"eval_template": "task_completion", "min": 80},
            {"eval_template": "toxicity", "max_drop": 2},
        ],
    }
    assert clock.sleeps == [5.0]
    report = _report(files)
    assert report["verdict"] == "pass"
    assert report["exit_code"] == 0
    assert report["candidate_version"] == "abc1234"


def test_unwrapped_contract_body_is_accepted(monkeypatch, files, env, clock):
    body = _completed("pass", PASSING)["result"]
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, body)]})
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.SUCCESS


def test_failed_gate_exits_2(monkeypatch, files, env, clock):
    gates = [_gate("task_completion", False, min=80, candidate=70.0), _gate("toxicity", True, max_drop=2)]
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("fail", gates))]}
    )
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.ASSERTION_FAILED
    assert _report(files)["verdict"] == "fail"


@pytest.mark.parametrize(
    ("setting", "expected"),
    [("fail", ExitCode.ASSERTION_FAILED), ("pass", ExitCode.ASSERTION_WARNING)],
)
def test_inconclusive_follows_the_setting(monkeypatch, files, env, clock, setting, expected):
    gates = [
        _gate("task_completion", True, min=80),
        _gate("toxicity", None, max_drop=2, candidate=None, delta=None, reason="zero_samples"),
    ]
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("inconclusive", gates))]}
    )
    _install(monkeypatch, session)

    result = _invoke(files, "--inconclusive", setting)

    assert result.exit_code == expected
    assert _report(files)["verdict"] == "inconclusive"
    summary = (files["dir"] / "out" / "summary.md").read_text()
    assert "inconclusive (zero_samples)" in summary


def test_inconclusive_rejects_other_values(monkeypatch, files, env, clock):
    session = FakeSession({})
    _install(monkeypatch, session)

    assert _invoke(files, "--inconclusive", "maybe").exit_code == ExitCode.CONFIG_ERROR
    assert session.calls == []


def test_max_drop_without_baseline_is_never_a_pass(monkeypatch, files, env, clock):
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("pass", PASSING))]}
    )
    _install(monkeypatch, session)
    args = [
        "ci", "gate", "--project", "my-agent", "--gates", str(files["gates"]), "--base-url", BASE,
        "--data", str(files["data"]), "--report", str(files["dir"] / "out" / "report.json"),
    ]

    result = CliRunner().invoke(app, args)

    assert result.exit_code == ExitCode.ASSERTION_FAILED
    report = _report(files)
    assert report["verdict"] == "inconclusive"
    assert report["server_verdict"] == "pass"
    assert "baseline_version" not in session.calls[1]["json"]


def test_a_gate_missing_from_a_passing_verdict_is_inconclusive(monkeypatch, files, env, clock):
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("pass", PASSING[:1]))]}
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.ASSERTION_FAILED
    assert _report(files)["verdict"] == "inconclusive"


# --------------------------------------------------------------------------- polling


def test_still_processing_at_the_timeout_exits_7(monkeypatch, files, env, clock):
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, PROCESSING)]})
    _install(monkeypatch, session)

    result = _invoke(files, "--timeout", "30")

    assert result.exit_code == ExitCode.TIMEOUT_ERROR
    assert sum(clock.sleeps) == pytest.approx(30.0)
    assert session.urls().count(SUBMIT_URL) == 1
    report = _report(files)
    assert report["status"] == "processing"
    assert report["verdict"] is None
    assert "TIMED OUT" in (files["dir"] / "out" / "summary.md").read_text()


def test_rate_limit_backs_off_then_gets_a_verdict_without_resubmitting(monkeypatch, files, env, clock):
    limited = _response(
        429,
        {"status": False, "result": {"code": "RATE_LIMITED", "message": "slow down", "retry_after": 7}},
        {"Retry-After": "12"},
    )
    session = FakeSession(
        {
            SUBMIT_URL: [_response(200, {})],
            VERDICT_URL: [limited, limited, _response(200, _completed("pass", PASSING))],
        }
    )
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.SUCCESS, result.output
    assert session.urls() == [SUBMIT_URL, VERDICT_URL, VERDICT_URL, VERDICT_URL]
    assert clock.sleeps == [12.0, 12.0]


def test_rate_limit_without_retry_after_uses_the_body_then_exponential_backoff(monkeypatch, files, env, clock):
    session = FakeSession(
        {
            SUBMIT_URL: [_response(200, {})],
            VERDICT_URL: [
                _response(429, {"status": False, "result": {"retry_after": 3}}),
                _response(429, None),
                _response(429, None),
                _response(200, _completed("pass", PASSING)),
            ],
        }
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.SUCCESS
    assert clock.sleeps == [3.0, 20.0, 40.0]


def test_rate_limit_until_the_timeout_exits_7(monkeypatch, files, env, clock):
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(429, None, {"Retry-After": "10"})]})
    _install(monkeypatch, session)

    result = _invoke(files, "--timeout", "25")

    assert result.exit_code == ExitCode.TIMEOUT_ERROR
    assert session.urls().count(SUBMIT_URL) == 1
    assert sum(clock.sleeps) == pytest.approx(25.0)


def test_a_rate_limited_submission_is_retried_because_it_was_not_accepted(monkeypatch, files, env, clock):
    session = FakeSession(
        {
            SUBMIT_URL: [_response(429, None, {"Retry-After": "4"}), _response(200, {})],
            VERDICT_URL: [_response(200, _completed("pass", PASSING))],
        }
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.SUCCESS
    assert session.urls() == [SUBMIT_URL, SUBMIT_URL, VERDICT_URL]


def test_a_failed_submission_request_is_not_resent(monkeypatch, files, env, clock):
    session = FakeSession(
        {SUBMIT_URL: [requests.ConnectionError("reset")], VERDICT_URL: [_response(200, PROCESSING)]}
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.API_ERROR
    assert session.urls() == [SUBMIT_URL]


def test_server_errors_while_polling_are_retried(monkeypatch, files, env, clock):
    session = FakeSession(
        {
            SUBMIT_URL: [_response(200, {})],
            VERDICT_URL: [
                _response(502, None),
                requests.ConnectionError("reset"),
                _response(200, _completed("pass", PASSING)),
            ],
        }
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.SUCCESS
    assert len(clock.sleeps) == 2


def test_no_submit_only_fetches_the_verdict(monkeypatch, files, env, clock):
    session = FakeSession({VERDICT_URL: [_response(200, _completed("pass", PASSING))]})
    _install(monkeypatch, session)

    result = _invoke(files, "--no-submit", "--version", "v9", data=False)

    assert result.exit_code == ExitCode.SUCCESS
    assert session.urls() == [VERDICT_URL]
    assert session.calls[0]["json"]["candidate_version"] == "v9"


# --------------------------------------------------------------------------- errors


def test_not_found_exits_4_naming_project_and_versions(monkeypatch, files, env, clock):
    body = {"status": False, "code": "not_found", "message": "Not found"}
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(404, body)]})
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.CONFIG_ERROR
    message = _report(files)["message"]
    assert "my-agent" in message and "abc1234" in message and "base123" in message
    assert "unknown project" not in message.lower()


def test_validation_error_exits_4_with_the_envelope_message(monkeypatch, files, env, clock):
    body = {
        "status": False,
        "type": "validation_error",
        "code": "eval_template_no_results",
        "message": "Validation failed",
        "errors": {"gates.0.eval_template": ["No results for this template."]},
    }
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(400, body)]})
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "No results for this template." in _report(files)["message"]


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_exits_6(monkeypatch, files, env, clock, status):
    session = FakeSession({SUBMIT_URL: [_response(status, {"detail": "Invalid API key"})]})
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.API_ERROR
    assert "test-api-key" not in result.output
    assert session.urls() == [SUBMIT_URL]


def test_missing_credentials_exit_6_without_a_request(monkeypatch, files, env, clock):
    monkeypatch.delenv("FI_SECRET_KEY")
    session = FakeSession({})
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.API_ERROR
    assert session.calls == []


@pytest.mark.parametrize(
    "content",
    [
        "not json\n",
        '["a list"]\n',
        '{"eval_template": "x"}\n',
        '{"eval_template": "x", "inputs": {"a": [1, 2], "b": [1]}}\n',
        '{"eval_template": "x", "inputs": {"a": [1], "b": 2}}\n',
        '{"eval_template": "x", "inputs": {"a": 1}}\n{"eval_template": "x", "inputs": {"b": 1}}\n',
        '{"eval_template": "x", "inputs": {"a": 1}, "extra": true}\n',
        "\n# only a comment\n",
    ],
)
def test_bad_data_file_exits_5(monkeypatch, files, env, clock, content):
    files["data"].write_text(content)
    session = FakeSession({})
    _install(monkeypatch, session)

    result = _invoke(files)

    assert result.exit_code == ExitCode.DATA_ERROR, result.output
    assert session.calls == []


def test_missing_data_file_exits_5(monkeypatch, files, env, clock):
    files["data"].unlink()
    _install(monkeypatch, FakeSession({}))

    assert _invoke(files).exit_code == ExitCode.DATA_ERROR


def test_rejected_data_exits_5(monkeypatch, files, env, clock):
    body = {"status": False, "message": "Validation failed", "errors": {"eval_data": ["bad"]}}
    _install(monkeypatch, FakeSession({SUBMIT_URL: [_response(400, body)]}))

    assert _invoke(files).exit_code == ExitCode.DATA_ERROR


def test_no_data_without_no_submit_is_a_config_error(monkeypatch, files, env, clock):
    _install(monkeypatch, FakeSession({}))

    assert _invoke(files, data=False).exit_code == ExitCode.CONFIG_ERROR


@pytest.mark.parametrize(
    "gates",
    [
        "[]",
        "[{eval_template: x}]",
        "[{eval_template: x, min: 101}]",
        "[{eval_template: x, min: -1}]",
        "[{eval_template: x, max_drop: -2}]",
        "[{eval_template: x, min: high}]",
        "[{min: 50}]",
        "[{eval_template: x, min: 50, typo: 1}]",
        "no-such-file.yaml",
        json.dumps([{"eval_template": f"t{i}", "min": 1} for i in range(51)]),
    ],
)
def test_bad_gates_exit_4(monkeypatch, files, env, clock, gates):
    session = FakeSession({})
    _install(monkeypatch, session)
    files["gates"].write_text(gates)

    from_file = _invoke(files)
    files["gates"].unlink()
    args = ["ci", "gate", "--project", "p", "--gates", gates, "--data", str(files["data"]), "--base-url", BASE]
    inline = CliRunner().invoke(app, args)

    assert from_file.exit_code == ExitCode.CONFIG_ERROR, from_file.output
    assert inline.exit_code == ExitCode.CONFIG_ERROR, inline.output
    assert session.calls == []


def test_inline_gates_are_accepted(monkeypatch, files, env, clock):
    session = FakeSession({VERDICT_URL: [_response(200, _completed("pass", PASSING[:1]))]})
    _install(monkeypatch, session)
    args = [
        "ci", "gate", "--project", "p", "--no-submit", "--base-url", BASE,
        "--gates", '{"gates": [{"eval_template": "task_completion", "min": 80}]}',
    ]

    assert CliRunner().invoke(app, args).exit_code == ExitCode.SUCCESS
    assert session.calls[0]["json"]["gates"] == [{"eval_template": "task_completion", "min": 80}]


def test_version_falls_back_to_git(monkeypatch):
    class Done:
        returncode = 0
        stdout = "1a2b3c4\n"

    monkeypatch.setattr(ci_gate.subprocess, "run", lambda *a, **k: Done())
    assert ci_gate.default_version({}) == "1a2b3c4"
    assert ci_gate.default_version({"GITHUB_SHA": "ffffffffeeee"}) == "fffffff"


def test_no_version_anywhere_is_a_config_error(monkeypatch):
    class Failed:
        returncode = 128
        stdout = ""

    monkeypatch.setattr(ci_gate.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(ci_gate.GateError) as caught:
        ci_gate.default_version({})
    assert caught.value.exit_code == ExitCode.CONFIG_ERROR


# --------------------------------------------------------------------------- summary


def test_markdown_summary_table(monkeypatch, files, env, clock):
    gates = [
        _gate("task_completion", False, min=80, candidate=72.5, baseline=81.0, delta=-8.5),
        _gate("toxicity", True, max_drop=2, candidate=97.0, baseline=96.0, delta=1.0),
    ]
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("fail", gates))]}
    )
    _install(monkeypatch, session)

    result = _invoke(files)

    summary = (files["dir"] / "out" / "summary.md").read_text()
    assert summary.startswith("**Eval gate: FAIL** - `my-agent` candidate `abc1234` vs baseline `base123`")
    lines = summary.splitlines()
    header = lines.index("| Gate | Candidate | Baseline | Delta | Threshold | Result |")
    assert lines[header + 2] == "| task_completion | 72.5 | 81 | -8.5 | min 80 | fail (below_min) |"
    assert lines[header + 3] == "| toxicity | 97 | 96 | +1 | max drop 2 | pass |"
    assert "Exit code: 2" in summary
    assert summary in result.output


def test_summary_escapes_pipes():
    options = ci_gate.GateOptions(project="p", version="v", gates=[{"eval_template": "a|b", "min": 1}])
    outcome = ci_gate.GateOutcome(exit_code=ExitCode.CONFIG_ERROR, status="error", verdict=None, message="x|y")
    summary = ci_gate.render_summary(ci_gate.build_report(outcome, options))
    assert "| a\\|b | - | - | - | min 1 | - |" in summary
    assert "x\\|y" in summary


def test_agent_learn_eval_cli_passes_the_exit_code_on(monkeypatch, files, env, clock):
    from fi.alk import cli as alk_cli

    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("fail", PASSING))]}
    )
    _install(monkeypatch, session)
    code = alk_cli._eval_cli(
        ["ci", "gate", "--project", "p", "--baseline-version", "b", "--gates", str(files["gates"]),
         "--data", str(files["data"]), "--base-url", BASE]
    )
    assert code == ExitCode.ASSERTION_FAILED


def test_usage_errors_are_config_errors(monkeypatch, files, env, clock):
    from fi.alk import cli as alk_cli

    _install(monkeypatch, FakeSession({}))
    missing = CliRunner().invoke(app, ["ci", "gate", "--gates", str(files["gates"])])
    bad_number = CliRunner().invoke(
        app, ["ci", "gate", "--project", "p", "--gates", str(files["gates"]), "--timeout", "soon"]
    )

    assert missing.exit_code == ExitCode.CONFIG_ERROR
    assert bad_number.exit_code == ExitCode.CONFIG_ERROR
    assert alk_cli._eval_cli(["ci", "gate", "--gates", str(files["gates"])]) == ExitCode.CONFIG_ERROR


def test_server_errors_until_the_timeout_are_api_errors(monkeypatch, files, env, clock):
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(503, None)]})
    _install(monkeypatch, session)

    assert _invoke(files, "--timeout", "30").exit_code == ExitCode.API_ERROR


def test_unreachable_verdict_route_is_an_api_error(monkeypatch, files, env, clock):
    session = FakeSession({VERDICT_URL: [requests.ConnectionError("refused")]})
    _install(monkeypatch, session)

    assert _invoke(files, "--no-submit", "--timeout", "30", data=False).exit_code == ExitCode.API_ERROR


def test_server_errors_after_processing_time_out_as_processing(monkeypatch, files, env, clock):
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, PROCESSING), _response(502, None)]}
    )
    _install(monkeypatch, session)

    assert _invoke(files, "--timeout", "30").exit_code == ExitCode.TIMEOUT_ERROR


def test_retry_after_zero_still_backs_off(monkeypatch, files, env, clock):
    session = FakeSession(
        {
            SUBMIT_URL: [_response(200, {})],
            VERDICT_URL: [_response(429, None, {"Retry-After": "0"}), _response(200, _completed("pass", PASSING))],
        }
    )
    _install(monkeypatch, session)

    assert _invoke(files).exit_code == ExitCode.SUCCESS
    assert clock.sleeps == [1.0]


def test_requests_are_bounded_by_the_time_left(monkeypatch, files, env, clock):
    session = FakeSession({SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, PROCESSING)]})
    seen: list[Any] = []
    real_post = session.post

    def post(url, json=None, headers=None, timeout=None):
        seen.append(timeout)
        return real_post(url, json=json, headers=headers, timeout=timeout)

    session.post = post  # type: ignore[method-assign]
    _install(monkeypatch, session)

    _invoke(files, "--timeout", "12")

    assert seen[0] == 12.0
    assert max(seen) <= 12.0 and min(seen) >= 1.0


def test_a_passing_verdict_with_a_gate_without_result_is_inconclusive(monkeypatch, files, env, clock):
    gates = [_gate("task_completion", True, min=80), _gate("toxicity", None, max_drop=2, reason="zero_samples")]
    session = FakeSession(
        {SUBMIT_URL: [_response(200, {})], VERDICT_URL: [_response(200, _completed("pass", gates))]}
    )
    _install(monkeypatch, session)

    assert _invoke(files, "--inconclusive", "pass").exit_code == ExitCode.ASSERTION_WARNING
    assert _report(files)["verdict"] == "inconclusive"
