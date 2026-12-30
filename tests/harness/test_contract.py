import pytest
from pydantic import ValidationError

from fi.alk.harness.contract import (
    AgentContract,
    RuntimeInterface,
    ToolEntry,
    ToolSpec,
    _unfillable_placeholders,
    validate_contract,
)
from fi.alk.harness.tools import accept_contract


def test_response_path_schema_describes_supported_selector_in_authoring_and_repair(tmp_path):
    from fi.alk.harness.runtime_repair import _RuntimeSubmission
    from fi.alk.harness.tools import contract_tools
    from fi.simulate.agent.wrappers.http import _select_response_value

    description = RuntimeInterface.model_json_schema()["properties"]["response_path"]["description"]
    submit = next(tool for tool in contract_tools(tmp_path).tools if tool.name == "submit_contract")
    initial = submit.input_schema["properties"]["runtime"]["properties"]["interface"]["properties"]
    repair = _RuntimeSubmission.model_json_schema()["$defs"]["RuntimeInterface"]["properties"]
    assert initial["response_path"]["description"] == repair["response_path"]["description"] == description
    assert "dot-separated" in description
    assert "Negative indexes" in description
    assert "Bracket indexing and JSONPath expressions are not supported" in description
    assert "output.-1.content.0.text" in description
    payload = {"output": [{"content": [{"text": "earlier"}]}, {"content": [{"text": "answer"}]}]}
    assert _select_response_value(payload, "output.-1.content.0.text") == "answer"
    with pytest.raises(ValueError, match="response_path segment not found"):
        _select_response_value(payload, "output[-1].content[0].text")


def test_refusal_path_schema_validation_and_wrapper_propagation(tmp_path):
    from fi.alk.harness.chat_transport import create_chat_wrapper
    from fi.alk.harness.runtime_repair import _RuntimeSubmission
    from fi.alk.harness.tools import contract_tools

    description = RuntimeInterface.model_json_schema()["properties"]["refusal_path"]["description"]
    submit = next(tool for tool in contract_tools(tmp_path).tools if tool.name == "submit_contract")
    initial = submit.input_schema["properties"]["runtime"]["properties"]["interface"]["properties"]
    repair = _RuntimeSubmission.model_json_schema()["$defs"]["RuntimeInterface"]["properties"]
    assert initial["refusal_path"]["description"] == repair["refusal_path"]["description"] == description

    valid = RuntimeInterface(
        kind="http",
        port=8080,
        path="/chat",
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="answer",
        refusal_path="refused",
    )
    wrapper = create_chat_wrapper(valid, "http://127.0.0.1:8080")
    assert wrapper.refusal_path == "refused"

    with pytest.raises(ValidationError, match="runtime_refusal_path_requires_json_template"):
        RuntimeInterface(
            kind="http",
            port=8080,
            path="/v1/chat/completions",
            protocol="openai_chat",
            refusal_path="refused",
        )

    sse_spec = {
        "completion": {"path": "event", "values": ["done"]},
        "text": [{"mode": "final", "path": "data.text"}],
    }
    with pytest.raises(ValidationError, match="runtime_refusal_path_unsupported_with_sse"):
        RuntimeInterface(
            kind="http",
            port=8080,
            path="/chat",
            protocol="json_template",
            request_template={"question": "{{new_message_content}}"},
            response_path="answer",
            refusal_path="refused",
            sse=sse_spec,
        )

    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    with pytest.raises(ValueError, match="runtime_refusal_path_unsupported_with_sse"):
        HTTPAgentWrapper(
            endpoint="http://127.0.0.1:8080/chat",
            protocol="json_template",
            request_template={"question": "{{new_message_content}}"},
            response_path="answer",
            refusal_path="refused",
            sse=sse_spec,
        )


@pytest.mark.parametrize("placeholder", ["{{alk.user_message}}", "{{ new_message_content }}"])
def test_adk_request_template_rejects_a_placeholder_the_renderer_cannot_fill(placeholder):
    # An ADK `POST /run` body whose text was `{{alk.user_message}}` validated and was sent to the
    # agent literally on every turn, so the simulated customer never spoke.
    from fi.simulate.agent.wrappers.http import _render_template

    def adk(text):
        return {
            "kind": "http",
            "port": 8000,
            "path": "/run",
            "protocol": "json_template",
            "request_template": {
                "app_name": "memory_agent",
                "user_id": "{{thread_id}}",
                "session_id": "{{thread_id}}",
                "new_message": {"role": "user", "parts": [{"text": text}]},
            },
        }

    # A sealed contract is parsed again on every call, so parsing still loads it; authoring and
    # save refuse it, naming the token.
    contract = AgentContract.model_validate(
        {
            "agent": "memory",
            "real_use_cases": ["remember a preference"],
            "runtime": {"interface": adk(placeholder)},
        }
    )
    problems = [
        p for p in validate_contract(contract) if "runtime_http_request_unknown_placeholders" in p
    ]
    assert len(problems) == 1, problems
    assert problems[0].startswith(
        f"runtime_http_request_unknown_placeholders: {placeholder.strip('{}')}:"
    ), problems

    interface = RuntimeInterface.model_validate(adk("{{new_message_content}}"))
    assert _unfillable_placeholders(interface) == set()
    body = _render_template(
        interface.request_template, {"thread_id": "t1", "new_message_content": "Where is my order?"}
    )
    assert body["new_message"]["parts"][0]["text"] == "Where is my order?"
    assert body["user_id"] == body["session_id"] == "t1"


def test_generic_http_contract_rejects_unbound_or_forward_template_variables():
    with pytest.raises(
        ValidationError, match="runtime_http_setup_unknown_placeholders"
    ):
        RuntimeInterface.model_validate(
            {
                "kind": "http",
                "port": 8080,
                "path": "/run",
                "protocol": "json_template",
                "setup_requests": [
                    {
                        "path": "/users/{{user_id}}/sessions",
                        "capture": {"session_id": "id"},
                    }
                ],
                "request_template": {"session_id": "{{session_id}}"},
            }
        )
    with pytest.raises(
        ValidationError, match="runtime_http_request_unknown_placeholders"
    ):
        RuntimeInterface.model_validate(
            {
                "kind": "http",
                "port": 8080,
                "path": "/run",
                "protocol": "json_template",
                "request_template": {"session_id": "{{session_id}}"},
            }
        )
    assert RuntimeInterface.model_validate(
        {
            "kind": "http",
            "port": 8080,
            "path": "/run",
            "protocol": "json_template",
            "setup_requests": [
                {
                    "path": "/users/{{thread_id}}/sessions",
                    "capture": {"session_id": "id"},
                }
            ],
            "request_template": {"session_id": "{{session_id}}"},
        }
    ).setup_requests[0].capture == {"session_id": "id"}


def test_an_import_entrypoint_without_module_and_callable_is_rejected_at_contract_time():
    """Bundling compiles a binding from exactly these two fields, so a half-filled entry is dead.

    Observed on a dev run: the model recorded `lookup_policy` as `construct` with no module or
    callable, the contract was accepted, and the job died three runtime-validation attempts later
    with `contract_tool_entry_incomplete`. Catching it here tells the model while it can still fix
    the entry.
    """
    contract = AgentContract.model_validate(
        {
            "agent": "hotel",
            "real_use_cases": ["book a room"],
            "tools": [{"name": "lookup_policy", "args": []}],
            "tool_entrypoints": [{"tool": "lookup_policy", "mode": "construct"}],
        }
    )
    problems = validate_contract(contract)
    assert any(
        "lookup_policy" in p and "needs-module-and-callable" in p for p in problems
    ), problems


def test_a_complete_entrypoint_and_an_unreachable_one_both_pass():
    contract = AgentContract.model_validate(
        {
            "agent": "hotel",
            "real_use_cases": ["book a room"],
            "tools": [{"name": "a", "args": []}, {"name": "b", "args": []}],
            "tool_entrypoints": [
                {
                    "tool": "a",
                    "mode": "construct",
                    "module": "pkg.mod",
                    "callable": "Klass.method",
                },
                {"tool": "b", "mode": "unreachable"},
            ],
        }
    )
    assert not [
        p for p in validate_contract(contract) if "needs-module-and-callable" in p
    ]


def test_failure_event_schema_is_available_in_authoring_and_repair(tmp_path):
    from fi.alk.harness.runtime_repair import _RuntimeSubmission
    from fi.alk.harness.tools import contract_tools
    from fi.simulate.agent.wrappers.http_events import CompletedToolFailureEvent

    submit = next(tool for tool in contract_tools(tmp_path).tools if tool.name == "submit_contract")
    initial = submit.input_schema["properties"]["runtime"]["properties"]["interface"]["properties"]["completed_tool_events"]
    repair = _RuntimeSubmission.model_json_schema()
    field = initial["properties"]["failure_events"]
    assert field["maxItems"] == 8
    assert field["items"] == CompletedToolFailureEvent.model_json_schema()
    assert "$defs" not in initial
    assert repair["$defs"]["CompletedToolEvents"]["properties"]["failure_events"]["items"] == {
        "$ref": "#/$defs/CompletedToolFailureEvent",
    }
    assert repair["$defs"]["CompletedToolFailureEvent"] == field["items"]
    assert field["items"]["required"] == ["kind", "action_id_path", "result_path"]


@pytest.mark.parametrize("argument", [
    "{{new_message}}",
    "{{new_message_content}}",
    "{{messages}}",
    "{{ new_message }}",
    "--query={{new_message_content}}",
])
def test_runtime_command_rejects_unexpanded_message_templates(argument):
    from fi.alk.harness.contract import Runtime

    with pytest.raises(ValueError, match="runtime_command_message_template_unsupported"):
        Runtime.model_validate({
            "execution": "native",
            "command": ["agent", "chat", "--query", argument],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        })


@pytest.mark.parametrize("argument", [
    '{"message":"hello", "options":{}}',
    "{message}",
    "{{source_template}}",
    "{{PORT_agent}}",
    "{1..4}",
])
def test_runtime_command_preserves_static_braces(argument):
    from fi.alk.harness.contract import Runtime

    command = ["agent", "--format", argument]
    assert Runtime(command=command, interface={"kind": "command", "protocol": "fi.alk"}).command == command


def test_runtime_command_rejects_message_template_in_normalized_shell_string():
    from fi.alk.harness.contract import Runtime

    with pytest.raises(ValueError, match="runtime_command_message_template_unsupported"):
        Runtime(command="agent chat -q '{{new_message}}'", interface={"kind": "command", "protocol": "fi.alk"})


def test_http_server_keeps_source_owned_message_template_argument():
    from fi.alk.harness.contract import Runtime

    command = ["server", "--chat-template", "{{messages}}"]
    runtime = Runtime(command=command, interface={"kind": "http", "protocol": "openai_chat", "port": 8080, "path": "/v1/chat/completions"})
    assert runtime.command == command


def _credential_contract(arg_values=None, endpoint=""):
    return AgentContract(
        agent="support",
        real_use_cases=["log in"],
        tools=[
            ToolSpec(name="login", args=["password", "q"], arg_values=arg_values or {})
        ],
        tool_entrypoints=[
            ToolEntry(tool="login", mode="service", service="api", endpoint=endpoint)
        ],
    )


def _credential_problems(contract):
    return [
        problem
        for problem in validate_contract(contract)
        if "holds a credential" in problem
    ]


@pytest.mark.parametrize(
    "endpoint",
    [
        "/v1/search?key=AbCdEf123456",
        "/c?sv=2020&sig=abcDEF123%2F",
        "/v1/items?pwd=hunter2",
        "/login?auth=hunter2",
    ],
)
def test_an_endpoint_with_a_credential_in_its_query_is_a_problem(endpoint):
    problems = _credential_problems(_credential_contract(endpoint=endpoint))
    assert len(problems) == 1
    assert "tool_entrypoints[login].endpoint holds a credential" in problems[0]
    assert "through its settings" in problems[0]


@pytest.mark.parametrize(
    "endpoint",
    [
        "/v1/items?id=77",
        "https://x.example.com/v1?api-version=2024-01-01",
        "/docs#install",
        "HTTPS://API.EXAMPLE.COM/v1",
        "{HOST}:{PORT}/v1",
        "ssh://git@github.com/org/repo",
    ],
)
def test_an_honest_endpoint_is_not_a_credential_problem(endpoint):
    assert _credential_problems(_credential_contract(endpoint=endpoint)) == []


def test_a_credential_shaped_example_value_is_a_problem():
    problems = _credential_problems(
        _credential_contract(arg_values={"q": ["/x?sig=abcDEF123%2F"]})
    )
    assert len(problems) == 1
    assert "tools[login].arg_values.q holds a credential" in problems[0]


def test_a_credential_named_argument_may_not_list_values():
    problems = _credential_problems(
        _credential_contract(arg_values={"password": ["hunter2", "correcthorse"]})
    )
    assert len(problems) == 1
    assert "tools[login].arg_values.password holds a credential" in problems[0]
    assert "hunter2" not in problems[0]


def test_a_credential_named_argument_may_list_references():
    contract = _credential_contract(arg_values={"password": ["$PASSWORD", "{{pw}}"]})
    assert _credential_problems(contract) == []


def test_command_input_accepts_structured_modes():
    from fi.alk.harness.contract import CommandInputMode, Runtime

    temp_file_runtime = Runtime.model_validate({
        "execution": "native",
        "command": ["python", "-m", "m2a.cli", "run", "{{input_file}}"],
        "interface": {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "temp_file", "filename": "transcript.txt"},
        },
    })
    assert temp_file_runtime.interface.command_input.mode is CommandInputMode.TEMP_FILE
    assert temp_file_runtime.interface.command_input.resolved_filename == "transcript.txt"

    default_filename_runtime = Runtime.model_validate({
        "execution": "native",
        "command": ["python", "cli.py", "{{input_file}}"],
        "interface": {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "temp_file"},
        },
    })
    assert default_filename_runtime.interface.command_input.resolved_filename == "input.txt"

    argv_runtime = Runtime.model_validate({
        "execution": "native",
        "command": ["python", "cli.py", "--prompt", "{{new_message_content}}", "--json"],
        "interface": {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "argv"},
        },
    })
    assert argv_runtime.interface.command_input.mode is CommandInputMode.ARGV

    stdin_text_runtime = Runtime.model_validate({
        "execution": "native",
        "command": ["python", "cli.py"],
        "interface": {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "stdin_text"},
        },
    })
    assert stdin_text_runtime.interface.command_input.mode is CommandInputMode.STDIN_TEXT

    default_runtime = Runtime.model_validate({
        "execution": "native",
        "command": ["python", "cli.py"],
        "interface": {"kind": "command", "protocol": "fi.alk"},
    })
    assert "command_input" not in default_runtime.model_dump(mode="json")["interface"]


@pytest.mark.parametrize(
    ("command", "interface", "expected_error"),
    [
        (
            ["{{input_file}}", "run"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "temp_file"}},
            "runtime_command_template_launcher_forbidden",
        ),
        (
            ["{{new_message_content}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "argv"}},
            "runtime_command_template_launcher_forbidden",
        ),
        (
            ["python", "cli.py", "--file={{input_file}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "temp_file"}},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py", "--query={{new_message_content}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "argv"}},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "temp_file"}},
            "runtime_command_input_placeholder_required",
        ),
        (
            ["python", "cli.py", "{{input_file}}", "{{input_file}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "temp_file"}},
            "runtime_command_input_placeholder_required",
        ),
        (
            ["python", "cli.py", "{{new_message_content}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "temp_file"}},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py", "{{input_file}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "argv"}},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py", "{{input_file}}"],
            {"kind": "command", "protocol": "fi.alk", "command_input": {"mode": "stdin_text"}},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py", "{{input_file}}"],
            {"kind": "command", "protocol": "fi.alk"},
            "runtime_command_message_template_unsupported",
        ),
        (
            ["python", "cli.py", "{{input_file}}"],
            {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "temp_file", "filename": "../escape.txt"},
            },
            "runtime_command_input_filename_invalid",
        ),
        (
            ["python", "cli.py", "{{input_file}}"],
            {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "temp_file", "filename": "/etc/passwd"},
            },
            "runtime_command_input_filename_invalid",
        ),
        (
            ["python", "cli.py", "{{new_message_content}}"],
            {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "argv", "filename": "transcript.txt"},
            },
            "runtime_command_input_filename_requires_temp_file",
        ),
        (
            ["python", "server.py"],
            {
                "kind": "http",
                "protocol": "fi.alk",
                "port": 8080,
                "path": "/invoke",
                "command_input": {"mode": "temp_file"},
            },
            "runtime_command_input_requires_command_interface",
        ),
    ],
)
def test_command_input_rejects_invalid_and_hostile_declarations(command, interface, expected_error):
    from fi.alk.harness.contract import Runtime

    with pytest.raises(ValueError, match=expected_error):
        Runtime.model_validate({"execution": "native", "command": command, "interface": interface})


def test_command_input_schema_is_inlined_in_submit_contract_without_defs(tmp_path):
    from fi.alk.harness.tools import contract_tools

    submit = next(tool for tool in contract_tools(tmp_path).tools if tool.name == "submit_contract")
    command_input_schema = submit.input_schema["properties"]["runtime"]["properties"]["interface"]["properties"]["command_input"]
    assert "$defs" not in command_input_schema
    assert command_input_schema["properties"]["mode"]["enum"] == [
        "stdin_json",
        "stdin_text",
        "argv",
        "temp_file",
        None,
    ]
    assert command_input_schema["properties"]["filename"]["type"] == ["string", "null"]


def test_declared_workers_name_contract_tools_and_reach_the_brief():
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refund an order"],
            "tools": [{"name": "get_order"}, {"name": "issue_refund"}],
            "workers": [
                {
                    "id": "order_lookup",
                    "name": "Order-lookup worker",
                    "tools": ["get_order"],
                },
                {"id": "refund", "name": "Refund worker", "tools": ["issue_refund"]},
            ],
        }
    )
    assert validate_contract(contract) == []
    assert "order_lookup (Order-lookup worker): get_order" in contract.brief()


def test_separate_workers_sharing_an_address_or_with_an_id_no_channel_can_carry_are_returned_to_authoring():
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refund an order"],
            "tools": [{"name": "get_order"}],
            "workers": [
                {"id": "refund", "binding": "separate", "address_env": "TOOLS_URL"},
                {"id": "order_lookup", "binding": "separate", "address_env": "TOOLS_URL"},
                {"id": "Order lookup", "binding": "separate", "address_env": "LOOKUP_URL"},
                {"id": "audit", "binding": "separate"},
                {"id": "Shared one", "binding": "shared", "address_env": "TOOLS_URL"},
            ],
        }
    )
    problems = validate_contract(contract)
    assert [one.split(":")[0] + ":" + one.split(":")[1] for one in problems] == [
        "worker[2]:id-not-usable-for-a-channel",
        "worker[3]:separate-without-address-env",
        "duplicate-worker-address-env:TOOLS_URL",
    ]


def test_a_worker_without_an_id_of_its_own_is_returned_to_authoring_and_keeps_only_contract_tools():
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refund an order"],
            "tools": [{"name": "get_order"}],
            "workers": [
                {"id": "order_lookup", "tools": ["get_order", "send_email"]},
                {"id": "order_lookup", "name": "Second"},
                {"id": " "},
            ],
        }
    )
    problems = validate_contract(contract)
    assert [one.split(":")[0] for one in problems] == [
        "worker[2]",
        "duplicate-worker-ids",
    ]
    assert "duplicate-worker-ids:order_lookup:" in problems[1]
    assert [(one.id, one.tools) for one in contract.workers] == [
        ("order_lookup", ["get_order"]),
        ("order_lookup", []),
        (" ", []),
    ]
    fixed = contract.model_copy(
        update={
            "workers": [
                contract.workers[0],
                contract.workers[1].model_copy(update={"id": "refunds"}),
            ]
        }
    )
    assert validate_contract(fixed) == []


def test_contract_without_workers_is_unchanged():
    contract = AgentContract.model_validate(
        {"agent": "plain", "real_use_cases": ["answer"], "tools": [{"name": "a"}]}
    )
    assert contract.workers == []
    assert "WORKERS" not in contract.brief()


# `write_contract` keeps these fields as written, so a credential in one would be saved and sent on.
_URL_WITH_PASSWORD = "https://deploy:s3cretPass@pypi.internal.example.com/simple"
_GITHUB_TOKEN = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"


def _kept_field_contract(**fields):
    from fi.alk.harness.contract import AgentContract

    return AgentContract(agent="support", real_use_cases=["log in"], **fields)


_KEPT_FIELDS = {
    "runtime.install": (
        lambda: {
            "runtime": {
                "language": "python",
                "install": f"pip install --index-url {_URL_WITH_PASSWORD} -r requirements.txt",
            }
        },
        _URL_WITH_PASSWORD,
    ),
    "runtime.workspaces": (
        lambda: {
            "runtime": {"language": "python", "workspaces": {"work": _GITHUB_TOKEN}}
        },
        _GITHUB_TOKEN,
    ),
    "runtime.compose_overrides": (
        lambda: {
            "runtime": {
                "execution": "compose",
                "compose_file": "compose.yaml",
                "service": "app",
                "compose_overrides": [f"overrides/{_GITHUB_TOKEN}.yaml"],
            }
        },
        _GITHUB_TOKEN,
    ),
    "runtime.command": (
        lambda: {
            "runtime": {
                "language": "python",
                "command": ["python", "app.py", "--token", _GITHUB_TOKEN],
            }
        },
        _GITHUB_TOKEN,
    ),
    "runtime.config_files": (
        lambda: {
            "runtime": {
                "language": "python",
                "config_files": {".env": {"values": {"UPSTREAM": _URL_WITH_PASSWORD}}},
            }
        },
        _URL_WITH_PASSWORD,
    ),
    "runtime.interface.headers_template": (
        lambda: {
            "runtime": {
                "language": "python",
                "interface": {
                    "kind": "http",
                    "port": 8000,
                    "path": "/chat",
                    "headers_template": {"X-Trace": _GITHUB_TOKEN},
                },
            }
        },
        _GITHUB_TOKEN,
    ),
    "runtime.interface.setup_requests": (
        lambda: {
            "runtime": {
                "language": "python",
                "interface": {
                    "kind": "http",
                    "port": 8000,
                    "path": "/chat",
                    "setup_requests": [
                        {"path": "/session", "body_template": {"note": _GITHUB_TOKEN}}
                    ],
                },
            }
        },
        _GITHUB_TOKEN,
    ),
    "runtime.tool_service.command": (
        lambda: {
            "runtime": {
                "language": "python",
                "tool_service": {
                    "command": ["node", "tools.js", _GITHUB_TOKEN],
                    "port": 8001,
                    "url_environment": "TOOLS_URL",
                },
            }
        },
        _GITHUB_TOKEN,
    ),
    "dependencies[db].reached": (
        lambda: {
            "dependencies": [
                {
                    "name": "db",
                    "reached": {
                        "dsn_env": f"postgres://svc:{'Zq9fakePw41'}@db.internal/app"
                    },
                }
            ]
        },
        "Zq9fakePw41",
    ),
    "data_store": (
        lambda: {
            "data_store": {"kind": "postgres", "configured_by": _URL_WITH_PASSWORD}
        },
        _URL_WITH_PASSWORD,
    ),
}


@pytest.mark.parametrize("where", sorted(_KEPT_FIELDS))
def test_a_credential_in_a_kept_runtime_dependency_or_data_store_field_is_a_problem(
    where,
):
    build, secret = _KEPT_FIELDS[where]
    contract = _kept_field_contract(**build())
    problems = _credential_problems(contract)
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{where} holds a credential")
    assert secret not in problems[0]
    assert "placeholder" in problems[0]


def test_honest_runtime_dependency_and_data_store_fields_are_not_credential_problems():
    contract = _kept_field_contract(
        runtime={
            "language": "python",
            "install": "pip install -r requirements.txt",
            "workspaces": {"work": "workspace"},
        },
        dependencies=[
            {
                "name": "db",
                "reached": {
                    "dsn_env": "DATABASE_URL",
                    "host": "db.internal",
                    "port": 5432,
                },
            }
        ],
        data_store={
            "kind": "postgres",
            "configured_by": "DATABASE_URL",
            "host": "db.internal",
        },
    )
    assert _credential_problems(contract) == []


def test_a_sub_goal_names_the_task_or_one_worker_and_a_task_subject_is_saved_as_before(
    tmp_path,
):
    import json

    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue

    assert SubGoal(name="a").subject == "task" and SubGoal(name="a").worker == ""
    assert SubGoal(name="b", subject="worker:refund").worker == "refund"
    for bad in ("refund", "worker:", "agent:x"):
        with pytest.raises(ValidationError, match="subject is task or worker"):
            SubGoal(name="c", subject=bad)
    path = save_catalogue(Catalogue(sub_goals=[SubGoal(name="a"), SubGoal(name="b", subject="worker:refund")]), tmp_path)
    saved = json.loads(path.read_text())["sub_goals"]
    assert "subject" not in saved[0] and saved[1]["subject"] == "worker:refund"


def test_permitted_tools_on_a_shared_worker_are_kept_for_the_trial_to_hold():
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refund an order"],
            "tools": [{"name": "get_order"}, {"name": "issue_refund"}],
            "workers": [
                {"id": "lookup", "tools": ["get_order"], "allowed_tools": ["get_order"], "binding": "shared"},
                {
                    "id": "refund",
                    "tools": ["get_order", "issue_refund"],
                    "allowed_tools": ["issue_refund"],
                    "binding": "separate",
                    "address_env": "REFUND_URL",
                },
            ],
        }
    )
    assert validate_contract(contract) == []


def test_a_worker_allowed_a_tool_it_does_not_hold_is_returned_to_authoring():
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "real_use_cases": ["refund an order"],
            "tools": [{"name": "get_order"}, {"name": "issue_refund"}],
            "workers": [
                {
                    "id": "order_lookup",
                    "tools": ["get_order"],
                    "allowed_tools": ["get_order"],
                    "binding": "separate",
                    "address_env": "LOOKUP_URL",
                },
                {
                    "id": "refund",
                    "tools": ["issue_refund"],
                    "allowed_tools": ["get_order"],
                    "binding": "separate",
                    "address_env": "REFUND_URL",
                },
            ],
        }
    )
    assert [one.split(": ")[0] for one in validate_contract(contract)] == [
        "worker[1]:allowed-tools-it-does-not-hold:get_order"
    ]


def test_a_scenario_s_worker_budget_is_positive_and_absent_from_its_document_when_unset():
    from fi.alk.harness.folder import document_for
    from fi.alk.harness.scenario import Scenario

    plain = Scenario(name="a", instruction="x")
    assert "worker_budget_seconds" not in document_for(plain)
    assert document_for(plain.model_copy(update={"worker_budget_seconds": 20}))["worker_budget_seconds"] == 20
    with pytest.raises(ValidationError):
        Scenario(name="a", instruction="x", worker_budget_seconds=0)
    # One worker can be given its own budget, so one worker times out while the others finish.
    per_worker = Scenario(name="a", instruction="x", worker_budget_seconds={"refund": 2})
    assert document_for(per_worker)["worker_budget_seconds"] == {"refund": 2}
    for bad in ({"refund": 0}, {"": 2}, {}):
        with pytest.raises(ValidationError):
            Scenario(name="a", instruction="x", worker_budget_seconds=bad)


# The platform's result receipt validates a sub-goal's subject with this pattern
# (future-agi simulate/serializers/hosted_harness.py). Every subject the harness accepts must match it, or the whole
# receipt is refused and the call's result is lost.
PLATFORM_SUBJECT = r"^(task|worker:.*\S.*)$"


@pytest.mark.parametrize("subject", ["task", "worker:refund", "worker:Order lookup", "worker:order-lookup_2"])
def test_every_subject_the_harness_accepts_matches_the_platform_s_receipt_rule(subject):
    import re

    from fi.alk.harness.catalogue import SubGoal

    accepted = SubGoal.model_validate({"name": "g", "subject": subject}).subject
    assert re.match(PLATFORM_SUBJECT, accepted)


@pytest.mark.parametrize("subject", ["worker:", "worker:   ", "agent"])
def test_a_subject_the_platform_would_refuse_is_refused_by_the_harness_too(subject):
    import re

    from fi.alk.harness.catalogue import SubGoal

    assert not re.match(PLATFORM_SUBJECT, subject.strip())
    with pytest.raises(ValueError):
        SubGoal.model_validate({"name": "g", "subject": subject})


def test_every_authoring_stage_reads_each_worker_s_limits_and_the_subject_its_checks_take() -> None:
    """The returns reference app's two workers, as the scenario planner, its writers and the builder all read them."""
    contract = AgentContract.model_validate(
        {
            "agent": "returns",
            "tools": [{"name": name} for name in ("get_order", "list_refunds", "issue_refund")],
            "workers": [
                {"id": "order_lookup", "name": "Order lookup", "binding": "separate", "address_env": "LOOKUP_URL",
                 "tools": ["get_order", "list_refunds"]},
                {"id": "refund", "name": "Refund worker", "binding": "separate", "address_env": "REFUND_URL",
                 "tools": ["list_refunds", "issue_refund"], "allowed_tools": ["issue_refund"]},
            ],
        }
    )
    brief = contract.brief()
    assert "subject: worker:<id>" in brief
    assert "refund (Refund worker): list_refunds, issue_refund; may use only issue_refund" in brief
    assert "its checks take subject worker:refund" in brief and "its checks take subject worker:order_lookup" in brief
    assert "its own channel to the world" in brief
    # With no workers, nothing about them.
    assert "WORKERS" not in AgentContract.model_validate({"agent": "solo"}).brief()


def test_a_use_case_and_rule_removed_after_the_reading_reach_every_stage_over_the_agent_s_prompt() -> None:
    approved = AgentContract.model_validate(
        {
            "agent": "bookings",
            "system_prompt_excerpt": "You book tables and cancel bookings. Never quote a deposit.",
            "real_use_cases": ["Book a table"],
            "amendments": [
                "use case removed - Cancel a booking: removed in the design review",
                "rule removed - Never quote a deposit: removed in the design review",
            ],
        }
    )
    brief = approved.brief()
    changed = brief.split("CHANGED SINCE THE AGENT WAS READ", 1)
    assert len(changed) == 2 and "THE AGENT'S OWN PROMPT" in changed[1]
    assert "  - use case removed - Cancel a booking: removed in the design review" in changed[1]
    assert "  - rule removed - Never quote a deposit: removed in the design review" in changed[1]
    assert "CHANGED SINCE" not in AgentContract.model_validate({"agent": "solo"}).brief()


def test_worker_parent_and_transitions_name_known_workers() -> None:
    from fi.alk.harness.contract import AgentContract as Contract
    from fi.alk.harness.contract import validate_contract as validate

    contract = Contract.model_validate(
        {
            "agent": "a",
            "workers": [
                {"id": "billing", "name": "Billing", "transitions": ["main", "Shipping"]},
                {"id": "shipping", "name": "Shipping", "parent": "billing"},
                {"id": "returns", "parent": "nobody", "transitions": ["ghost"]},
            ],
        }
    )
    unknown = [p for p in validate(contract) if "unknown-workers" in p]
    assert unknown == [
        "worker[2]:unknown-workers:ghost,nobody: parent and transitions name another "
        "worker's id, or main for the agent that hands work out."
    ]


def test_worker_and_prompt_part_counts_are_capped() -> None:
    from fi.alk.harness.contract import MOST_PROMPT_PARTS, MOST_WORKERS
    from fi.alk.harness.contract import AgentContract as Contract
    from fi.alk.harness.contract import validate_contract as validate

    contract = Contract.model_validate(
        {
            "agent": "a",
            "workers": [{"id": f"w{n}"} for n in range(MOST_WORKERS + 1)],
            "system_prompt_from": [
                {"path": "p.py", "start_line": 1, "end_line": 1}
                for _ in range(MOST_PROMPT_PARTS + 1)
            ],
        }
    )
    problems = validate(contract)
    assert any(p.startswith("too-many-workers:") for p in problems)
    assert any(p.startswith("too-many-prompt-parts:") for p in problems)


def _full_runtime() -> dict:
    """A runtime that names its secrets and placeholders everywhere it may, and holds none."""
    return {
        "language": "python",
        "command": ["python", "app.py", "--max-tokens", "100", "--password-stdin"],
        "required_environment": {"agent": ["OPENAI_API_KEY", "LIVEKIT_API_SECRET"]},
        "secret_files": {
            "agent": [
                {
                    "alias": "google_credentials",
                    "destination": "/run/app/key.json",
                    "environment_variable": "GOOGLE_APPLICATION_CREDENTIALS",
                }
            ]
        },
        "config_files": {
            ".env": {
                "values": {
                    "LOG_LEVEL": "info",
                    "TOKEN_URL": "https://auth.example.com/oauth/token",
                    "DATABASE_URL": "postgresql://app:${DB_PASSWORD}@db:5432/app",
                },
                "secret_aliases": {"OPENAI_API_KEY": "openai_api_key"},
            }
        },
        "interface": {
            "kind": "http",
            "port": 8000,
            "path": "/chat",
            "headers_template": {
                "Authorization": "Bearer {{session_token}}",
                "Origin": "http://localhost:3000",
            },
            "setup_secrets": {"admin_password": "ADMIN_PASSWORD"},
            "setup_requests": [
                {
                    "path": "/login",
                    "body_template": {
                        "username": "test",
                        "password": "{{admin_password}}",
                    },
                    "capture": {"session_token": "access_token"},
                }
            ],
        },
        "tool_service": {
            "command": ["node", "tools.js", "--port", "8001"],
            "port": 8001,
            "url_environment": "TOOLS_URL",
        },
    }


def test_a_runtime_that_only_names_its_secrets_is_not_a_problem():
    contract = _kept_field_contract(runtime=_full_runtime())
    assert _credential_problems(contract) == []


@pytest.mark.parametrize("part", ["command", "tool_service"])
def test_a_password_given_as_the_next_word_of_a_command_is_a_problem(part):
    argv = ["node", "tools.js", "--password", "hunter2x"]
    runtime = _full_runtime()
    if part == "command":
        runtime["command"] = argv
        where = "runtime.command"
    else:
        runtime["tool_service"]["command"] = argv
        where = "runtime.tool_service.command"
    problems = _credential_problems(_kept_field_contract(runtime=runtime))
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{where} holds a credential")
    assert "hunter2x" not in problems[0]


def test_a_credential_an_older_contract_holds_in_one_part_of_the_runtime_does_not_stop_another():
    older = _full_runtime()
    older["interface"]["headers_template"] = {"X-Trace": _GITHUB_TOKEN}
    changed = _full_runtime()
    changed["interface"]["headers_template"] = {"X-Trace": _GITHUB_TOKEN}
    changed["interface"]["port"] = 9000

    problems = validate_contract(
        _kept_field_contract(runtime=changed),
        saved=_kept_field_contract(runtime=older),
    )
    assert not [one for one in problems if "holds a credential" in one]


def _save_pipeline_wrapper(tmp_path, source, runtime):
    root = tmp_path / "source"
    root.mkdir()
    (root / "pipeline_wrapper.py").write_text(source, encoding="utf-8")
    return accept_contract(
        {
            "agent": "chat",
            "modality": "chat",
            "real_use_cases": ["Answer questions"],
            "data_store": {"kind": "none"},
            "runtime": runtime,
        },
        tmp_path / "out",
        source_root=root,
        require_setup_contract=True,
    )


_HAYHOOKS_IMPORT = "from hayhooks import BasePipelineWrapper\n"
_HAYHOOKS_WRAPPER = f"{_HAYHOOKS_IMPORT}class PipelineWrapper(BasePipelineWrapper):\n"
_RUN_API = "    def run_api(self, query): return query\n"
_CHAT_ASYNC = "    async def run_chat_completion_async(self, model, messages, body): return messages\n"
_CHAT_STUB = "    def run_chat_completion(self, model, messages, body): raise NotImplementedError\n"


@pytest.mark.parametrize(
    "attribute",
    [
        "PipelineWrapper",
        "PipelineWrapper.run_api",
        "PipelineWrapper.run_chat_completion_async",
    ],
)
def test_save_accepts_every_entrypoint_of_a_hayhooks_wrapper(tmp_path, attribute):
    result = _save_pipeline_wrapper(
        tmp_path,
        _HAYHOOKS_WRAPPER + _RUN_API + _CHAT_ASYNC,
        {
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": f"pipeline_wrapper:{attribute}",
            },
        },
    )

    assert not result.get("is_error"), result["content"][0]["text"]


@pytest.mark.parametrize(
    ("source", "suggested"),
    [
        pytest.param(
            _HAYHOOKS_WRAPPER + _RUN_API + _CHAT_ASYNC, "PipelineWrapper", id="class"
        ),
        pytest.param(
            _HAYHOOKS_WRAPPER + _CHAT_STUB + _RUN_API + _CHAT_ASYNC,
            "PipelineWrapper.run_chat_completion_async",
            id="stub-chat-before-async-chat",
        ),
        pytest.param(
            _HAYHOOKS_WRAPPER
            + "    def run_chat_completion(self, prompt): return prompt\n"
            + _RUN_API
            + _CHAT_ASYNC,
            "PipelineWrapper.run_chat_completion_async",
            id="prompt-chat-before-async-chat",
        ),
        pytest.param(
            _HAYHOOKS_WRAPPER + _CHAT_STUB + _RUN_API,
            "PipelineWrapper.run_api",
            id="stub-chat-before-api",
        ),
        pytest.param(
            _HAYHOOKS_WRAPPER
            + "    @staticmethod\n    def run_chat_completion(model, messages, body): return messages\n"
            + _RUN_API,
            "PipelineWrapper.run_api",
            id="staticmethod-chat-before-api",
        ),
        pytest.param(
            f"{_HAYHOOKS_IMPORT}class Base(BasePipelineWrapper):\n{_RUN_API}{_CHAT_ASYNC}"
            "class PipelineWrapper(Base):\n    def setup(self): self.ready = True\n",
            "PipelineWrapper",
            id="base-before-its-subclass",
        ),
        pytest.param(
            f"{_HAYHOOKS_IMPORT}class Base(BasePipelineWrapper):\n{_RUN_API}"
            "class PipelineWrapper(Base):\n    run_api = print\n",
            "PipelineWrapper",
            id="subclass-that-only-reassigns-a-run-method",
        ),
        pytest.param(
            f"class PipelineWrapper:\n{_RUN_API}",
            "PipelineWrapper.run_api",
            id="not-hayhooks",
        ),
    ],
)
def test_a_library_run_as_a_command_is_pointed_at_its_callable(
    tmp_path, source, suggested
):
    result = _save_pipeline_wrapper(
        tmp_path,
        source,
        {
            "execution": "native",
            "command": ["python", "pipeline_wrapper.py"],
            "interface": {
                "kind": "command",
                "protocol": "fi.alk",
                "command_input": {"mode": "stdin_text"},
            },
        },
    )

    assert result.get("is_error")
    text = result["content"][0]["text"]
    assert "command-entrypoint-not-cli" in text
    assert f"'entrypoint': 'pipeline_wrapper:{suggested}'" in text
    assert "pipeline_wrapper:Base" not in text
