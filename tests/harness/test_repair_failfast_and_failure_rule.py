"""Regression tests for unfillable callable fail-fast and broken failure_rule repair."""

from __future__ import annotations

import ast
import asyncio
import itertools
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    validate_and_repair,
)
from fi.alk.harness.contract import (
    AgentContract,
    Runtime,
    RuntimeConfigFile,
    RuntimeHttpFailureRule,
    RuntimeInterface,
)
from fi.alk.harness.diagnostics import (
    HarnessDiagnostic,
    UnfillableCallable,
    unfillable_callables,
)
from fi.alk.harness.job import HarnessJob, HarnessStage
from fi.alk.harness.repair_controller import RepairBudgets, RepairController
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    RuntimeRepairMode,
    _contract_hash,
    apply_runtime_plan_patch,
    validate_runtime_plan_patch,
)
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

VARIANT_C_SOURCE = """\
import os
from hayhooks import BasePipelineWrapper


class PipelineWrapper(BasePipelineWrapper):
    def setup(self) -> None:
        self.api_key = os.environ["ANTHROPIC_API_KEY"]

    def run_api(self, urls: list[str], question: str) -> str:
        return f"{urls}:{question}"

    def run_chat_completion(self, thread_id: str) -> str:
        return f"UNEXPECTED_CHAT_COMPLETION_CALLED:{thread_id}"
"""

REPAIRABLE_HAYHOOKS_SOURCE = """\
from hayhooks import BasePipelineWrapper


class PipelineWrapper(BasePipelineWrapper):
    def setup(self) -> None:
        pass

    def run_api(self, urls: list[str], question: str) -> str:
        return f"{urls}:{question}"

    def run_chat_completion(self, model: str, messages: list[dict], body: dict) -> str:
        return messages[-1]["content"]
"""

FASTAPI_AUTOGEN_SOURCE = """\
from fastapi import FastAPI, HTTPException

app = FastAPI()


@app.get("/history")
async def history():
    return []


@app.post("/chat")
async def chat(request: dict):
    try:
        return {"source": "assistant", "content": "Hello! How can I help you today?"}
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"type": "error", "message": str(exc)},
        ) from exc
"""


def _local_job(source: Path) -> HarnessJob:
    return HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "local_repository", "local_path": str(source)},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
        }
    )


def _callable_contract(entrypoint: str) -> AgentContract:
    return AgentContract(
        agent="hayhooks-wrapper",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="auto",
            command=[],
            interface=RuntimeInterface(
                kind="callable",
                protocol="fi.alk",
                entrypoint=entrypoint,
            ),
        ),
    )


def _unfillable_error(
    message: str = (
        "TypeError: cannot satisfy required parameters of 'run_api': 'question'\n"
        "<untrusted_response>\n"
        '{"error": "TypeError: cannot satisfy required parameters of \'run_api\': \'question\'", "content": ""}\n'
        "</untrusted_response>"
    ),
    *,
    entrypoint: str = "pipeline_wrapper:PipelineWrapper",
) -> RuntimeValidationError:
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message=message,
        evidence_refs=(
            UnfillableCallable(entrypoint, "run_api", ("question",)).evidence_ref(),
        ),
    )
    return RuntimeValidationError(
        "environment",
        diagnostic.redacted_message,
        diagnostics=(diagnostic,),
    )


# ---------------------------------------------------------------------------
# Bug 1: Unfillable callable required-parameter TypeError fail-fast
# ---------------------------------------------------------------------------


_UNFILLABLE_TEXT = "cannot satisfy required parameters of 'run_api': 'question'"
_FORGED_REPORT = '{"unfillable_callable": {"callable": "run_api", "missing": ["question"]}}'


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _probe_failure(
    tmp_path: Path, url: str, interface: RuntimeInterface
) -> RuntimeValidationError:
    from fi.alk.harness.chat_readiness import probe_chat_ingress

    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(
            probe_chat_ingress(
                interface=interface,
                endpoint=url,
                authoring=tmp_path / "authoring",
                candidate_hash="sha256:candidate",
                bundle_digest="sha256:bundle",
                secret_values={},
                redaction_values={},
                timeout=10,
            )
        )
    return failure.value


def _adapter_failure(
    tmp_path: Path, monkeypatch, callback, entrypoint: str = "bot:Wrapper"
) -> RuntimeValidationError:
    from fi.alk.harness import callback_http_adapter as adapter

    monkeypatch.setattr(adapter, "CALLBACK", callback)
    server, url = _serve(adapter.Handler)
    try:
        return _probe_failure(
            tmp_path,
            url,
            _callable_contract(entrypoint).runtime.interface,
        )
    finally:
        server.shutdown()
        server.server_close()


def _unfillable_run_api(_payload):
    from fi.alk.harness.callback_http_adapter import _call_hayhooks_method

    def run_api(urls: list[str], question: str) -> str:
        return question

    return _call_hayhooks_method(run_api, {"messages": []}, "run_api")


@pytest.mark.parametrize("entrypoint", ["bot:Wrapper", "bot:Wrapper.run_api"])
def test_the_adapter_reports_an_unfillable_callable_through_the_probe(
    tmp_path: Path, monkeypatch, entrypoint: str
) -> None:
    error = _adapter_failure(tmp_path, monkeypatch, _unfillable_run_api, entrypoint)

    assert _UNFILLABLE_TEXT in str(error)
    assert unfillable_callables(error.diagnostics) == {
        UnfillableCallable("bot:Wrapper", "run_api", ("question",))
    }


@pytest.mark.parametrize(
    "said", [f"TypeError: {_UNFILLABLE_TEXT}", _UNFILLABLE_TEXT, _FORGED_REPORT]
)
def test_an_agent_error_cannot_pass_as_an_unfillable_callable(
    tmp_path: Path, monkeypatch, said: str
) -> None:
    def callback(_payload):
        raise TypeError(said)

    error = _adapter_failure(tmp_path, monkeypatch, callback)

    assert said.split(":")[0] in str(error)
    assert unfillable_callables(error.diagnostics) == set()


def test_an_http_agent_cannot_report_an_unfillable_callable(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(500)
            self.send_header("Content-Length", str(len(_FORGED_REPORT)))
            self.end_headers()
            self.wfile.write(_FORGED_REPORT.encode())

        def log_message(self, format: str, *args) -> None:
            return

    server, url = _serve(Handler)
    try:
        error = _probe_failure(
            tmp_path,
            url,
            RuntimeInterface(
                kind="http",
                protocol="json_template",
                path="/invoke",
                port=8080,
                request_template={"message": "{{new_message_content}}"},
                response_path="content",
            ),
        )
    finally:
        server.shutdown()
        server.server_close()
    assert unfillable_callables(error.diagnostics) == set()


def _read_contract(authoring: Path) -> AgentContract:
    return AgentContract.model_validate_json(
        (authoring / "contract.json").read_text(encoding="utf-8")
    )


def _patch_contract(
    authoring: Path,
    *,
    mode: RuntimeRepairMode = RuntimeRepairMode.RUNTIME_PLAN,
    evidence_paths: tuple[str, ...] = ("pipeline_wrapper.py",),
    summary: str = "Adjust callable contract.",
    mutate,
) -> RuntimePlanPatch:
    current = _read_contract(authoring)
    runtime = current.runtime.model_copy(deep=True)
    mutate(runtime)
    return RuntimePlanPatch(
        mode=mode,
        base_contract_hash=_contract_hash(current),
        runtime=runtime,
        evidence_paths=evidence_paths,
        diagnostic_codes=("chat_ingress_failed",),
        summary=summary,
    )


@pytest.mark.parametrize(
    "entrypoint",
    [
        "pipeline_wrapper:PipelineWrapper",
        "pipeline_wrapper:PipelineWrapper.run_api",
    ],
)
def test_validate_and_repair_fails_fast_on_unfillable_hayhooks_wrapper_c(
    tmp_path: Path, entrypoint: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(VARIANT_C_SOURCE, encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract(entrypoint).model_dump_json(), encoding="utf-8"
    )

    attempts = 0
    repairs = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        raise _unfillable_error()

    async def _repair(*_args):
        nonlocal repairs
        repairs += 1
        next_ep = (
            "pipeline_wrapper:PipelineWrapper.run_api"
            if repairs % 2 == 1
            else "pipeline_wrapper:PipelineWrapper"
        )
        return _patch_contract(
            authoring,
            mutate=lambda rt: (
                setattr(rt.interface, "entrypoint", next_ep),
                rt.config_files.__setitem__(
                    ".env", RuntimeConfigFile(values={"ATTEMPT": str(repairs)})
                ),
            ),
        )

    with pytest.raises(
        RuntimeValidationError,
        match="cannot satisfy required parameters of 'run_api': 'question'",
    ):
        asyncio.run(
            validate_and_repair(
                _local_job(source),
                source,
                authoring,
                validate=_validate,
                repair=_repair,
                controller=RepairController(
                    RepairBudgets(
                        runtime_patches=4, environment_patches=4, held_case_rounds=0
                    )
                ),
            )
        )

    assert attempts == 1
    assert repairs == 0


def test_validate_and_repair_allows_repair_when_hayhooks_class_has_fillable_chat_method(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(
        REPAIRABLE_HAYHOOKS_SOURCE, encoding="utf-8"
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper.run_api").model_dump_json(),
        encoding="utf-8",
    )

    attempts = 0
    repairs = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _unfillable_error()
        return 1

    async def _repair(*_args):
        nonlocal repairs
        repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: setattr(
                rt.interface, "entrypoint", "pipeline_wrapper:PipelineWrapper"
            ),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=4, environment_patches=4, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 2
    assert repairs == 1


def test_validate_and_repair_allows_alternative_ingress_but_stops_on_repeated_unfillable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(VARIANT_C_SOURCE, encoding="utf-8")
    (source / "server.py").write_text(FASTAPI_AUTOGEN_SOURCE, encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper").model_dump_json(),
        encoding="utf-8",
    )

    # Subcase A: repair switches to alternative ingress and succeeds on attempt 2.
    attempts = 0
    repairs = 0

    async def _validate_recovers(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _unfillable_error()
        return 1

    async def _repair_recovers(*_args):
        nonlocal repairs
        repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: rt.config_files.__setitem__(
                ".env", RuntimeConfigFile(values={"ATTEMPT": str(repairs)})
            ),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate_recovers,
            repair=_repair_recovers,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=4, environment_patches=4, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 2
    assert repairs == 1

    # Subcase B: repair mutates contract without resolving the TypeError -> stops before round 2.
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper").model_dump_json(),
        encoding="utf-8",
    )
    repeat_attempts = 0
    repeat_repairs = 0

    async def _validate_repeats(*_args):
        nonlocal repeat_attempts
        repeat_attempts += 1
        raise _unfillable_error()

    async def _repair_useless(*_args):
        nonlocal repeat_repairs
        repeat_repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: rt.config_files.__setitem__(
                ".env", RuntimeConfigFile(values={"ATTEMPT": str(repeat_repairs)})
            ),
        )

    with pytest.raises(
        RuntimeValidationError,
        match="cannot satisfy required parameters of 'run_api': 'question'",
    ):
        asyncio.run(
            validate_and_repair(
                _local_job(source),
                source,
                authoring,
                validate=_validate_repeats,
                repair=_repair_useless,
                controller=RepairController(
                    RepairBudgets(
                        runtime_patches=4, environment_patches=4, held_case_rounds=0
                    )
                ),
            )
        )
    assert repeat_attempts == 2
    assert repeat_repairs == 1


def test_validate_and_repair_still_repairs_callable_entrypoint_typo(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(
        REPAIRABLE_HAYHOOKS_SOURCE, encoding="utf-8"
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:TypoWrapper").model_dump_json(),
        encoding="utf-8",
    )

    attempts = 0
    repairs = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            diag = HarnessDiagnostic.create(
                stage=HarnessStage.CONNECTING_AGENT,
                component="chat_ingress",
                code="chat_ingress_failed",
                message="AttributeError: module 'pipeline_wrapper' has no attribute 'TypoWrapper'",
            )
            raise RuntimeValidationError(
                "environment", diag.redacted_message, diagnostics=(diag,)
            )
        return 1

    async def _repair(*_args):
        nonlocal repairs
        repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: setattr(
                rt.interface, "entrypoint", "pipeline_wrapper:PipelineWrapper"
            ),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=4, environment_patches=4, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 2
    assert repairs == 1


_FILLABLE_FUNCTION = "def answer(question: str) -> str:\n    return question\n"
_FILLABLE_CLASS = (
    "class Assistant:\n    def reply(self, text: str) -> str:\n        return text\n"
)
_NOTHING_FILLABLE = (
    "import logging\n\nLOG = logging.getLogger(__name__)\nLIMIT = 3\n\n\n"
    "def add(left, right):\n    return left + right\n"
)


def _alternative_ingress(source: Path, files: dict[str, str], entrypoint: str) -> bool:
    from fi.alk.harness.chat_ingress_scan import (
        has_alternative_ingress_for_unfillable_callable,
    )

    for name, text in {"pipeline_wrapper.py": VARIANT_C_SOURCE, **files}.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return has_alternative_ingress_for_unfillable_callable(
        source, _callable_contract(entrypoint), failed_methods=frozenset({"run_api"})
    )


@pytest.mark.parametrize(
    "entrypoint",
    [
        "pipeline_wrapper:PipelineWrapper",
        "pipeline_wrapper:PipelineWrapper.run_api",
    ],
)
@pytest.mark.parametrize(
    ("files", "goes_to_repair"),
    [
        pytest.param({"helpers.py": _NOTHING_FILLABLE}, False, id="nothing-fillable"),
        pytest.param({"bot.py": _FILLABLE_FUNCTION}, True, id="function-other-file"),
        pytest.param(
            {"app/core/bot.py": _FILLABLE_FUNCTION}, True, id="function-subpackage"
        ),
        pytest.param({"assistant.py": _FILLABLE_CLASS}, True, id="method-other-file"),
        pytest.param({"tests/bot.py": _FILLABLE_FUNCTION}, False, id="only-in-tests"),
        pytest.param({"venv/lib/bot.py": _FILLABLE_FUNCTION}, False, id="only-in-venv"),
        pytest.param({"bot.py": "def answer(question:\n"}, True, id="syntax-error"),
        pytest.param({"bot.py": "#" * 1_000_001}, True, id="file-over-the-size-limit"),
        pytest.param({"server.py": FASTAPI_AUTOGEN_SOURCE}, True, id="http-app"),
        pytest.param(
            {"cli.py": "import sys\n\nprint(sys.argv[1])\n"}, True, id="argv-script"
        ),
        pytest.param({"web/package.json": "{}"}, True, id="node-project"),
        pytest.param(
            {"bot.py": "from pydantic_ai import Agent\n\nagent = Agent('m')\n"},
            True,
            id="agent-object",
        ),
        pytest.param(
            {"bot.py": "from sdk import Base\n\n\nclass Bot(Base):\n    pass\n"},
            True,
            id="unknown-base-class",
        ),
        pytest.param(
            {"bot.py": "from sdk import wrap\n\n\n@wrap\ndef ask(a, b):\n    ...\n"},
            True,
            id="unknown-decorator",
        ),
        pytest.param(
            {"bot.py": "def ask(prompt, query):\n    return prompt\n"},
            False,
            id="two-prompt-parameters",
        ),
        pytest.param(
            {"other/pipeline_wrapper.py": VARIANT_C_SOURCE},
            False,
            id="second-unfillable-wrapper",
        ),
        pytest.param(
            {"other/pipeline_wrapper.py": REPAIRABLE_HAYHOOKS_SOURCE},
            True,
            id="second-fillable-wrapper",
        ),
    ],
)
def test_unfillable_callable_ends_the_build_only_without_another_entry(
    tmp_path: Path, files: dict[str, str], goes_to_repair: bool, entrypoint: str
) -> None:
    assert _alternative_ingress(tmp_path, files, entrypoint) is goes_to_repair


def test_validate_and_repair_reaches_a_fillable_function_in_another_file(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(VARIANT_C_SOURCE, encoding="utf-8")
    (source / "bot.py").write_text(_FILLABLE_FUNCTION, encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper").model_dump_json(),
        encoding="utf-8",
    )

    attempts = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _unfillable_error()
        return 1

    async def _repair(*_args):
        return _patch_contract(
            authoring,
            mode=RuntimeRepairMode.CHAT_INGRESS,
            evidence_paths=("bot.py",),
            mutate=lambda rt: setattr(rt.interface, "entrypoint", "bot:answer"),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            readiness_only=True,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=2, environment_patches=2, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 2
    assert _read_contract(authoring).runtime.interface.entrypoint == "bot:answer"


def _signature_grid() -> list[str]:
    names = (
        "prompt",
        "query",
        "messages",
        "thread_id",
        "payload",
        "user_prompt",
        "question",
        "agent_input",
        "model",
        "body",
    )
    pairs = list(itertools.permutations(names, 2))
    return [
        *names,
        *(f"{name}=None" for name in names),
        *(f"*, {name}" for name in names),
        *(f"{name}, *args, **kwargs" for name in names),
        *(f"{first}, {second}" for first, second in pairs),
        *(f"{first}, /, {second}=''" for first, second in pairs),
        *(f"{first}, *, {second}" for first, second in pairs),
        *(f"{first}=None, *, {second}='x'" for first, second in pairs),
        "*args",
        "**kwargs",
        "request: 'AgentInput'",
        "prompt, messages, thread_id",
        "urls, question, top_k",
        "prompt, messages, thread_id, payload",
    ]


def _definition(name: str, parameters: str) -> tuple[ast.FunctionDef, object]:
    text = f"def {name}({parameters}):\n    return locals()\n"
    namespace: dict = {}
    exec(text, namespace)  # noqa: S102
    return ast.parse(text).body[0], namespace[name]


@pytest.mark.parametrize("name", ["answer", "agent_callback", "run_chat_completion"])
def test_fillable_check_agrees_with_the_adapter_calling_a_function(name: str) -> None:
    from fi.alk.harness.callback_http_adapter import _call_with_introspection
    from fi.alk.harness.chat_ingress_scan import _function_may_take_message

    payload = {
        "thread_id": "t1",
        "messages": [{"role": "user", "content": "hello"}],
        "new_message": {"role": "user", "content": "hello"},
    }
    disagreements = []
    for parameters in _signature_grid():
        fn, live = _definition(name, parameters)
        try:
            delivered = "hello" in repr(_call_with_introspection(live, payload))
        except TypeError:
            delivered = False
        if _function_may_take_message(fn) is not delivered:
            disagreements.append(parameters)
    assert disagreements == []


@pytest.mark.parametrize("name", ["run_api", "run_chat_completion"])
def test_fillable_check_agrees_with_the_hayhooks_planner(name: str) -> None:
    from fi.alk.harness.callback_http_adapter import (
        PROBE_PAYLOAD,
        plan_hayhooks_call,
    )
    from fi.alk.harness.chat_ingress_scan import _function_may_take_message

    disagreements = []
    for parameters in _signature_grid():
        fn, live = _definition(name, f"self, {parameters}")
        plan = plan_hayhooks_call(
            MethodType(live, object()), PROBE_PAYLOAD, name, probe=True
        )
        fillable = plan is not None and bool(plan[0] or plan[1])
        if fillable and plan[2] == "none":
            fillable = "*args" in parameters or "**kwargs" in parameters
        if (
            _function_may_take_message(fn, is_method=True, hayhooks=True)
            is not fillable
        ):
            disagreements.append(parameters)
    assert disagreements == []


# ---------------------------------------------------------------------------
# Bug 3: Speculative failure_rule guidance & bounded repair
# ---------------------------------------------------------------------------


def _autogen_contract(
    *,
    failure_rule: RuntimeHttpFailureRule | None = None,
    completed_tools=None,
) -> AgentContract:
    return AgentContract(
        agent="autogen-fastapi",
        modality="chat",
        runtime=Runtime(
            language="python",
            execution="native",
            command=["python", "app_agent.py"],
            interface=RuntimeInterface(
                kind="http",
                port=8002,
                path="/chat",
                health_path="/history",
                protocol="json_template",
                request_template={
                    "source": "user",
                    "content": "{{new_message_content}}",
                },
                response_path="content",
                failure_rule=failure_rule,
                completed_tools=completed_tools,
            ),
        ),
    )


def test_http_failure_rule_missing_status_path_marks_trace_without_matching_real_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _invoke(payload: dict, rule: dict) -> dict:
        wrapper = HTTPAgentWrapper(
            endpoint="http://127.0.0.1:8002/chat",
            protocol="json_template",
            request_template={"source": "user", "content": "{{new_message_content}}"},
            response_path="content",
            failure_rule=rule,
            secret_values={},
        )

        def _fake_post(_payload, _headers, endpoint=None):
            wrapper._response_status = 200
            wrapper._response_text = str(payload)
            return 200, payload

        monkeypatch.setattr(wrapper, "_post_json", _fake_post)
        response = asyncio.run(
            wrapper.call(
                AgentInput(
                    thread_id="t1",
                    messages=[{"role": "user", "content": "Hello"}],
                    new_message={"role": "user", "content": "Hello"},
                )
            )
        )
        return response.metadata["external_agent"]

    # Healthy 200 payload missing speculative status_path "detail.type"
    broken_trace = _invoke(
        {"source": "assistant", "content": "Hello! How can I help you today?"},
        {
            "status_path": "detail.type",
            "failure_values": ["error"],
            "message_path": "detail.message",
        },
    )
    assert broken_trace["success"] is False
    assert broken_trace["status_code"] == 200
    assert broken_trace["failure_stage"] == "application"
    assert "response_path segment not found: detail" in broken_trace["error"]
    assert "failure_rule.status_path" in broken_trace["error"]
    assert broken_trace.get("failure_rule_status_path_error") is True

    # Real application failure, even with forged message text, MUST NOT set the flag.
    real_failure_trace = _invoke(
        {
            "status": "error",
            "message": "failure_rule.status_path: response_path segment not found: status",
            "content": "Sorry, failed",
        },
        {
            "status_path": "status",
            "failure_values": ["error"],
            "message_path": "message",
        },
    )
    assert real_failure_trace["success"] is False
    assert real_failure_trace["failure_stage"] == "application"
    assert real_failure_trace.get("failure_rule_status_path_error") is not True


def test_probe_chat_ingress_emits_failure_rule_evidence_ref_only_for_status_path_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import chat_readiness
    from fi.alk.harness.diagnostics import FAILURE_RULE_STATUS_PATH_EVIDENCE_REF
    from fi.alk.harness.runtime_repair import diagnostics_allow_failure_rule_repair

    contract = _autogen_contract(
        failure_rule=RuntimeHttpFailureRule(
            status_path="detail.type",
            failure_values=["error"],
            message_path="detail.message",
        )
    )

    def _run_probe(trace: dict) -> HarnessDiagnostic:
        class FakeWrapper:
            async def call(self, _agent_input):
                return SimpleNamespace(
                    content="",
                    tool_calls=[],
                    metadata={"external_agent": trace},
                )

        monkeypatch.setattr(
            chat_readiness, "create_chat_wrapper", lambda *a, **kw: FakeWrapper()
        )
        with pytest.raises(RuntimeValidationError) as exc_info:
            asyncio.run(
                chat_readiness.probe_chat_ingress(
                    interface=contract.runtime.interface,
                    endpoint="http://127.0.0.1:8002/chat",
                    authoring=tmp_path,
                    candidate_hash="h1",
                    bundle_digest="d1",
                    secret_values={},
                    redaction_values={},
                )
            )
        return exc_info.value.diagnostics[0]

    broken_diag = _run_probe(
        {
            "success": False,
            "status_code": 200,
            "failure_stage": "application",
            "error": "failure_rule.status_path: response_path segment not found: detail",
            "failure_rule_status_path_error": True,
            "response_excerpt": '{"source": "assistant", "content": "Hello!"}',
        }
    )
    assert broken_diag.code == "chat_ingress_failed"
    assert FAILURE_RULE_STATUS_PATH_EVIDENCE_REF in broken_diag.evidence_refs
    assert diagnostics_allow_failure_rule_repair((broken_diag,)) is True

    real_diag = _run_probe(
        {
            "success": False,
            "status_code": 200,
            "failure_stage": "application",
            "error": "failure_rule.status_path: response_path segment not found: detail",
            "response_excerpt": '{"status": "error", "message": "Upstream failed"}',
        }
    )
    assert real_diag.code == "chat_ingress_failed"
    assert FAILURE_RULE_STATUS_PATH_EVIDENCE_REF not in real_diag.evidence_refs
    assert diagnostics_allow_failure_rule_repair((real_diag,)) is False


@pytest.mark.parametrize(
    ("mode", "allow_ingress"),
    [
        (RuntimeRepairMode.CHAT_INGRESS, True),
        (RuntimeRepairMode.RUNTIME_PLAN, False),
    ],
)
def test_runtime_repair_allows_clearing_or_fixing_broken_failure_rule_in_both_modes(
    tmp_path: Path, mode: RuntimeRepairMode, allow_ingress: bool
) -> None:
    (tmp_path / "app_agent.py").write_text(FASTAPI_AUTOGEN_SOURCE, encoding="utf-8")
    contract = _autogen_contract(
        failure_rule=RuntimeHttpFailureRule(
            status_path="detail.type",
            failure_values=["error"],
            message_path="detail.message",
        )
    )

    # 1. Clearing bogus failure_rule succeeds ONLY when allow_failure_rule_repair=True.
    cleared_runtime = contract.runtime.model_copy(deep=True)
    cleared_runtime.interface.failure_rule = None
    clear_patch = RuntimePlanPatch(
        mode=mode,
        base_contract_hash=_contract_hash(contract),
        runtime=cleared_runtime,
        evidence_paths=("app_agent.py",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Remove failure_rule targeting HTTP 500 detail.type absent on healthy 200 responses.",
    )
    repaired = validate_runtime_plan_patch(
        tmp_path,
        contract,
        clear_patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=allow_ingress,
        allow_failure_rule_repair=True,
    )
    assert repaired.runtime.interface.failure_rule is None

    # 2. Fixing status_path to a valid field also succeeds when allow_failure_rule_repair=True.
    fixed_runtime = contract.runtime.model_copy(deep=True)
    fixed_runtime.interface.failure_rule = RuntimeHttpFailureRule(
        status_path="source",
        failure_values=["error"],
    )
    fix_patch = clear_patch.model_copy(update={"runtime": fixed_runtime})
    fixed = validate_runtime_plan_patch(
        tmp_path,
        contract,
        fix_patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=allow_ingress,
        allow_failure_rule_repair=True,
    )
    assert fixed.runtime.interface.failure_rule.status_path == "source"

    # 3. Real application failure (allow_failure_rule_repair=False) STILL refuses removing failure_rule!
    expected_err = (
        "runtime_repair_ingress_policy_changed"
        if mode is RuntimeRepairMode.CHAT_INGRESS
        else "runtime_repair_readiness_interface_changed"
    )
    with pytest.raises(ValueError, match=expected_err):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            clear_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=allow_ingress,
            allow_failure_rule_repair=False,
        )

    # 4. Unrelated policy fields (include_tools, headers_template) remain locked even when
    # allow_failure_rule_repair=True!
    policy_runtime = cleared_runtime.model_copy(deep=True)
    policy_runtime.interface.include_tools = False
    policy_patch = clear_patch.model_copy(update={"runtime": policy_runtime})
    with pytest.raises(ValueError, match=expected_err):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            policy_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=allow_ingress,
            allow_failure_rule_repair=True,
        )

    # 5. Source evidence is still mandatory.
    no_evidence_patch = clear_patch.model_copy(update={"evidence_paths": ()})
    with pytest.raises(ValueError, match="evidence_required"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            no_evidence_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=allow_ingress,
            allow_failure_rule_repair=True,
        )


_STATUS_IN_ONE_PRODUCER = """\
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()


@app.post("/chat")
async def chat(request: dict):
    if not request.get("content"):
        return {"content": "Hello! How can I help you today?"}
    try:
        return {"content": answer(request["content"]), "status": "ok"}
    except Exception as exc:
        return JSONResponse({"status": "error", "message": str(exc)})
"""
_STATUS_ONLY_IN_ERROR_BODY = _STATUS_IN_ONE_PRODUCER.replace(', "status": "ok"', "")
_STATUS_ONLY_IN_UNUSED_HELPER = """\
from fastapi import FastAPI

app = FastAPI()


def audit_record(message):
    return {"status": "error", "message": message}


@app.post("/chat")
async def chat(request: dict):
    return {"content": answer(request["content"])}
"""


@pytest.mark.parametrize(
    ("mode", "allow_ingress"),
    [
        (RuntimeRepairMode.CHAT_INGRESS, True),
        (RuntimeRepairMode.RUNTIME_PLAN, False),
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        pytest.param(_STATUS_IN_ONE_PRODUCER, id="one-producer-omits-status"),
        pytest.param(_STATUS_ONLY_IN_ERROR_BODY, id="only-the-error-body-has-status"),
        pytest.param(_STATUS_ONLY_IN_UNUSED_HELPER, id="only-an-unused-helper-has-status"),
        pytest.param(
            _STATUS_ONLY_IN_ERROR_BODY.replace("str(exc)})", "str(exc)}, status_code=500)"),
            id="status-only-in-a-500-body",
        ),
    ],
)
@pytest.mark.parametrize(
    "repaired_rule",
    [
        pytest.param(None, id="cleared"),
        pytest.param(
            RuntimeHttpFailureRule(status_path="content", failure_values=["error"]),
            id="corrected",
        ),
    ],
)
@pytest.mark.parametrize("status_path_failed", [True, False])
def test_the_failed_2xx_reply_decides_whether_repair_may_change_the_failure_rule(
    tmp_path: Path,
    mode: RuntimeRepairMode,
    allow_ingress: bool,
    source: str,
    repaired_rule: RuntimeHttpFailureRule | None,
    status_path_failed: bool,
) -> None:
    (tmp_path / "app_agent.py").write_text(source, encoding="utf-8")
    contract = _autogen_contract(
        failure_rule=RuntimeHttpFailureRule(
            status_path="status", failure_values=["error"], message_path="message"
        )
    )
    changed = contract.runtime.model_copy(deep=True)
    changed.interface.failure_rule = repaired_rule
    patch = RuntimePlanPatch(
        mode=mode,
        base_contract_hash=_contract_hash(contract),
        runtime=changed,
        evidence_paths=("app_agent.py",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="Repair failure_rule.",
    )

    def validate():
        return validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            allow_ingress_repair=allow_ingress,
            allow_failure_rule_repair=status_path_failed,
        )

    if status_path_failed:
        assert validate().runtime.interface.failure_rule == repaired_rule
    else:
        with pytest.raises(ValueError, match="runtime_repair_.*_changed"):
            validate()


def test_request_runtime_plan_patch_unlocks_broken_failure_rule_repair_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import runtime_repair
    from fi.alk.harness.diagnostics import FAILURE_RULE_STATUS_PATH_EVIDENCE_REF

    (tmp_path / "app_agent.py").write_text(FASTAPI_AUTOGEN_SOURCE, encoding="utf-8")
    contract = _autogen_contract(
        failure_rule=RuntimeHttpFailureRule(
            status_path="detail.type",
            failure_values=["error"],
            message_path="detail.message",
        )
    )
    cleared_runtime = contract.runtime.model_copy(deep=True)
    cleared_runtime.interface.failure_rule = None
    submission = {
        "mode": "chat_ingress",
        "runtime": cleared_runtime.model_dump(mode="json"),
        "evidence_paths": ["app_agent.py"],
        "summary": "Clear bogus failure_rule referencing HTTP 500 detail.type.",
    }

    responses: list[dict] = []
    prompts: list[str] = []

    class FakeStage:
        def __init__(self, spec, **kwargs):
            self.spec = spec
            prompts.append(spec.system_prompt)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def say(self, _briefing, **kwargs):
            submit = next(
                t
                for t in self.spec.servers["runtime_repair"].tools
                if t.name == "submit_runtime_plan_patch"
            )
            responses.append(await submit.handler(submission))

    monkeypatch.setattr(runtime_repair, "Stage", FakeStage)

    # Broken failure_rule.status_path diagnostic -> accepted and prompt mentions failure_rule fix.
    broken_diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="failure_rule.status_path: response_path segment not found: detail",
        evidence_refs=(FAILURE_RULE_STATUS_PATH_EVIDENCE_REF,),
    )
    patch = asyncio.run(
        runtime_repair.request_runtime_plan_patch(
            tmp_path,
            contract,
            (broken_diag,),
            allow_ingress_repair=True,
        )
    )
    assert patch is not None
    assert patch.runtime.interface.failure_rule is None
    assert "failure_rule.status_path" in prompts[-1]
    assert responses[-1].get("is_error") is not True

    contract_path = tmp_path / "contract.json"
    contract_path.write_text(contract.model_dump_json(), encoding="utf-8")
    applied = apply_runtime_plan_patch(
        tmp_path,
        contract_path,
        patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
        allow_ingress_repair=True,
        allow_failure_rule_repair=True,
    )
    assert applied.runtime.interface.failure_rule is None

    # Real application failure diagnostic (no evidence ref) -> rejected with ingress_policy_changed!
    real_diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="chat_ingress_failed",
        message="Upstream model error",
    )
    rejected = asyncio.run(
        runtime_repair.request_runtime_plan_patch(
            tmp_path,
            contract,
            (real_diag,),
            allow_ingress_repair=True,
        )
    )
    assert rejected is None
    assert responses[-1].get("is_error") is True
    assert "runtime_repair_ingress_policy_changed" in responses[-1]["content"][0]["text"]


def test_validate_and_repair_applies_broken_failure_rule_patch_and_rejects_real_failure_removal(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.diagnostics import FAILURE_RULE_STATUS_PATH_EVIDENCE_REF

    source = tmp_path / "source"
    source.mkdir()
    (source / "app_agent.py").write_text(FASTAPI_AUTOGEN_SOURCE, encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = _autogen_contract(
        failure_rule=RuntimeHttpFailureRule(
            status_path="detail.type",
            failure_values=["error"],
            message_path="detail.message",
        )
    )
    (authoring / "contract.json").write_text(
        contract.model_dump_json(), encoding="utf-8"
    )

    attempts = 0

    async def _validate_broken(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            diag = HarnessDiagnostic.create(
                stage=HarnessStage.CONNECTING_AGENT,
                component="chat_ingress",
                code="chat_ingress_failed",
                message="failure_rule.status_path: response_path segment not found: detail",
                evidence_refs=(FAILURE_RULE_STATUS_PATH_EVIDENCE_REF,),
            )
            raise RuntimeValidationError(
                "environment", diag.redacted_message, diagnostics=(diag,)
            )
        return 1

    async def _repair_clear(*_args):
        return _patch_contract(
            authoring,
            mode=RuntimeRepairMode.CHAT_INGRESS,
            evidence_paths=("app_agent.py",),
            summary="Clear bogus failure_rule.",
            mutate=lambda rt: setattr(rt.interface, "failure_rule", None),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate_broken,
            repair=_repair_clear,
            readiness_only=True,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=2, environment_patches=2, held_case_rounds=0
                )
            ),
        )
    )
    assert attempts == 2
    assert _read_contract(authoring).runtime.interface.failure_rule is None


def test_unfillable_wrapper_with_zero_arg_helpers_and_properties_still_fails_fast(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(
        """\
from hayhooks import BasePipelineWrapper


def get_default_model() -> str:
    return "claude"


class PipelineWrapper(BasePipelineWrapper):
    @property
    def ready(self) -> bool:
        return True

    def get_status(self) -> str:
        return "ok"

    def run_api(self, urls: list[str], question: str) -> str:
        return f"{urls}:{question}"

    def run_chat_completion(self, thread_id: str) -> str:
        return thread_id
""",
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper").model_dump_json(),
        encoding="utf-8",
    )

    attempts = 0
    repairs = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        raise _unfillable_error()

    async def _repair(*_args):
        nonlocal repairs
        repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: rt.config_files.__setitem__(
                ".env", RuntimeConfigFile(values={"A": str(repairs)})
            ),
        )

    with pytest.raises(
        RuntimeValidationError,
        match="cannot satisfy required parameters of 'run_api': 'question'",
    ):
        asyncio.run(
            validate_and_repair(
                _local_job(source),
                source,
                authoring,
                validate=_validate,
                repair=_repair,
                controller=RepairController(
                    RepairBudgets(
                        runtime_patches=4, environment_patches=4, held_case_rounds=0
                    )
                ),
            )
        )
    assert attempts == 1
    assert repairs == 0


@pytest.mark.parametrize(
    ("entrypoints", "attempts_expected"),
    [
        (("first:Wrapper", "second:Wrapper", "third:Wrapper"), 3),
        (("first:Wrapper", "second:Wrapper", "first:Wrapper"), 3),
        (("first:Wrapper", "first:Wrapper", "second:Wrapper"), 2),
    ],
)
def test_the_same_signature_repeats_only_on_the_same_entrypoint(
    tmp_path: Path, entrypoints: tuple[str, ...], attempts_expected: int
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "server.py").write_text(FASTAPI_AUTOGEN_SOURCE, encoding="utf-8")
    for name in ("first", "second", "third"):
        (source / f"{name}.py").write_text(
            VARIANT_C_SOURCE.replace("PipelineWrapper", "Wrapper").replace(
                "BaseWrapper", "BasePipelineWrapper"
            ),
            encoding="utf-8",
        )
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract(entrypoints[0]).model_dump_json(), encoding="utf-8"
    )
    attempts = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts > len(entrypoints):
            return 1
        raise _unfillable_error(entrypoint=entrypoints[attempts - 1])

    async def _repair(*_args):
        next_entrypoint = (*entrypoints, "third:Wrapper")[attempts]
        return _patch_contract(
            authoring,
            evidence_paths=("server.py",),
            mutate=lambda rt: (
                setattr(rt.interface, "entrypoint", next_entrypoint),
                rt.config_files.__setitem__(
                    ".env", RuntimeConfigFile(values={"ATTEMPT": str(attempts)})
                ),
            ),
        )

    run = validate_and_repair(
        _local_job(source),
        source,
        authoring,
        validate=_validate,
        repair=_repair,
        controller=RepairController(
            RepairBudgets(runtime_patches=4, environment_patches=4, held_case_rounds=0)
        ),
    )
    if len(set(entrypoints)) == len(entrypoints):
        asyncio.run(run)
        assert attempts == attempts_expected + 1
    else:
        with pytest.raises(RuntimeValidationError):
            asyncio.run(run)
        assert attempts == attempts_expected


def test_a_failed_scan_is_reported_and_the_build_goes_to_repair(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from fi.alk.harness import authoring_runtime_validation

    def _scan(*_args, **_kwargs):
        raise OSError("private/path/in/the/source.py")

    monkeypatch.setattr(
        authoring_runtime_validation,
        "has_alternative_ingress_for_unfillable_callable",
        _scan,
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "pipeline_wrapper.py").write_text(VARIANT_C_SOURCE, encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
        _callable_contract("pipeline_wrapper:PipelineWrapper").model_dump_json(),
        encoding="utf-8",
    )
    attempts = 0
    repairs = 0

    async def _validate(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _unfillable_error()
        return 1

    async def _repair(*_args):
        nonlocal repairs
        repairs += 1
        return _patch_contract(
            authoring,
            mutate=lambda rt: rt.config_files.__setitem__(
                ".env", RuntimeConfigFile(values={"ATTEMPT": str(repairs)})
            ),
        )

    asyncio.run(
        validate_and_repair(
            _local_job(source),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=RepairController(
                RepairBudgets(
                    runtime_patches=4, environment_patches=4, held_case_rounds=0
                )
            ),
        )
    )

    assert (attempts, repairs) == (2, 1)
    assert "private/path" not in capsys.readouterr().out
