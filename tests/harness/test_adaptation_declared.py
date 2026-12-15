"""A customer agent that is an MCP client is declared, not inspected; the harness derives its
trajectories; the world's MCP endpoint serves its own tool names; a `both` goal is judged too."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness.adaptation.declared import (
    MCP_CLIENT,
    declared_digest,
    declared_profile,
)
from fi.alk.harness.adaptation.errors import AdaptationFailure
from fi.alk.harness.adaptation.profile import (
    identity_mapping,
    profile_from_file,
    profile_from_job,
    select_mode,
)
from fi.alk.harness.adaptation.workbench import (
    Workbench,
    parse_binding_draft,
    profile_from_document,
)
from fi.alk.harness.binding_proof import BindingProofV1, proof_digest, unscored
from fi.alk.harness.binding_trajectories import derive_trajectories
from fi.alk.harness.bindings import (
    agent_call_problems,
    operation_problems,
    run_bound_call,
)
from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.releases import (
    AgentBindingV1,
    BindingMode,
    DigestRef,
    ReleaseError,
    ToolDefinition,
    check_tool_routed,
)
from fi.alk.harness.run.grade import _claims
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.world_tools import WorldTools

SHA = "sha256:" + "ab" * 32


@pytest.fixture
def context_bench(tmp_path):
    """A large shared check must not be copied into each of 100 scenario descriptions."""
    import sqlite3

    from fi.alk.harness.folder import write_folder

    w = Workbench.__new__(Workbench)
    w.output = tmp_path / "out"
    w.output.mkdir()
    w.suite_root = tmp_path / "suite"
    w.target_root = tmp_path
    (tmp_path / "world").mkdir()
    sqlite3.connect(tmp_path / "world" / "world.sqlite").close()
    w.mode = BindingMode.TOOL_ROUTED
    w.identity = None
    w.environment_tools = []
    w.policy = SimpleNamespace(model_dump=lambda **_: {"rules": []})
    w.profile = SimpleNamespace(
        target={"name": "test", "instructions": "Use the records."},
        connector="mcp_client",
        agent_tools=[],
    )
    w.catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="record_matches",
                check="# unique_check_marker\n" + "# 雪🙂\n" * 12_000,
                judged="The recorded value must match the caller's request.",
            )
        ]
    )
    entries = []
    for i in range(100):
        scenario = Scenario(
            name=f"case-{i}",
            instruction=f"Caller instruction {i}",
            persona={"name": "Asha", "initial_message": "Please look up my request."},
            setup_code=f"# setup {i}\ndef setup(world):\n    pass\n"
            + ("# large setup 雪🙂\n" * 3_000 if i == 99 else ""),
            solution=[Step(tool="lookup", arguments={"id": i})],
            alternatives=[[Step(tool="lookup_alternative", arguments={"id": i})]],
            sub_goals=["record_matches"],
        )
        write_folder(scenario, w.catalogue, w.suite_root)
        entries.append(SimpleNamespace(key=f"key-{i}", path=f"scenarios/case-{i}"))
    w.base_suite = SimpleNamespace(scenarios=entries)
    return w


def test_adaptation_builder_uses_index_but_auto_keeps_complete_deduplicated_context(
    context_bench,
):
    from fi.alk.harness.builder import open_for_adapting

    async def approve(*_):
        return "no"

    prompt = open_for_adapting(context_bench, approve=approve).spec.system_prompt
    assert len(prompt.encode()) < 200_000
    assert "unique_check_marker" not in prompt
    assert "Caller instruction 99" not in prompt
    assert "key-99" in prompt and "lookup_alternative" in prompt
    assert "read_adaptation_detail" in prompt
    full = (
        context_bench.brief()
    )  # auto mode has no tools, so must get the details up front
    assert full.count("unique_check_marker") == 1
    for i in range(100):
        assert f"Caller instruction {i}" in full
        assert f"# setup {i}" in full
    assert (
        json.dumps(context_bench.catalogue.sub_goals[0].check, ensure_ascii=False)
        in full
    )


def test_adaptation_detail_pages_reassemble_original_context_without_mutating_suite(
    context_bench,
):
    from fi.alk.harness.folder import read_folder

    w = context_bench
    before = {p: p.read_bytes() for p in w.suite_root.rglob("*") if p.is_file()}
    fingerprint = w.fingerprint()

    def read(kind, key):
        offset, parts = 0, []
        while True:
            raw = w.read_adaptation_detail(kind, key, offset)
            assert (
                len(raw.encode()) < 130_000
            )  # bounded even with non-ASCII and escaping
            page = json.loads(raw)
            assert page["offset"] == offset
            assert len(page["text"]) <= 16_000
            parts.append(page["text"])
            if page["next_offset"] is None:
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        text = "".join(parts)
        assert len(text) == page["total_chars"]
        return json.loads(text), len(parts)

    check, pages = read("check", "record_matches")
    assert pages > 1
    assert check == w.catalogue.sub_goals[0].model_dump(mode="json")
    detail, pages = read("scenario", "key-99")
    assert pages > 1
    original = read_folder(w.suite_root, "case-99")
    assert detail["instruction"] == original.instruction
    assert detail["persona"] == original.persona.model_dump(mode="json")
    assert detail["setup_code"] == original.setup_code
    assert detail["reference_solution"] == [{"tool": "lookup", "arguments": {"id": 99}}]
    assert detail["alternatives"] == [
        [{"tool": "lookup_alternative", "arguments": {"id": 99}}]
    ]
    assert detail["checks"] == original.sub_goals
    assert w.fingerprint() == fingerprint
    assert before == {p: p.read_bytes() for p in w.suite_root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "kind,key,offset",
    [
        ("scenario", "../../outside", 0),
        ("check", "missing", 0),
        ("file", "case-1", 0),
        ("scenario", "key-0", -1),
        ("scenario", "key-0", True),
        ("scenario", "key-0", "0"),
        ("scenario", "key-0", 1.5),
        ("scenario", "key-0", 10**9),
    ],
)
def test_adaptation_detail_rejects_invalid_requests(context_bench, kind, key, offset):
    with pytest.raises(ValueError):
        context_bench.read_adaptation_detail(kind, key, offset)


def test_adaptation_detail_tool_exposes_pagination_and_returns_errors(context_bench):
    import asyncio

    from jsonschema import Draft202012Validator

    from fi.alk.harness.adaptation.workbench import binding_server

    async def approve(*_):
        return "no"

    tool = next(
        t
        for t in binding_server(context_bench, approve).tools
        if t.name == "read_adaptation_detail"
    )
    args = {"kind": "check", "key": "record_matches"}
    Draft202012Validator(tool.input_schema).validate(args)
    response = asyncio.run(tool.handler(args))
    assert not response.get("is_error")
    page = json.loads(response["content"][0]["text"])
    args["offset"] = page["next_offset"]
    Draft202012Validator(tool.input_schema).validate(args)
    next_page = asyncio.run(tool.handler(args))
    assert json.loads(next_page["content"][0]["text"])["offset"] == page["next_offset"]
    bad = asyncio.run(tool.handler({"kind": "scenario", "key": "../secret"}))
    assert bad["is_error"]


BOOK = ToolDefinition(
    name="book_appointment",
    description="Book a slot.",
    parameters={
        "type": "object",
        "properties": {
            "patient_id": {"type": "string"},
            "slot_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["patient_id", "slot_id", "reason"],
    },
    mutates_state=True,
)
SEND = ToolDefinition(
    name="send_intake_forms",
    description="Send the forms.",
    parameters={
        "type": "object",
        "properties": {
            "patient_id": {"type": "string"},
            "channel": {"type": "string", "enum": ["sms", "email"]},
        },
        "required": ["patient_id", "channel"],
    },
    mutates_state=True,
)
VERIFY = ToolDefinition(
    name="verify_patient",
    description="Find the patient.",
    parameters={
        "type": "object",
        "properties": {"full_name": {"type": "string"}, "dob": {"type": "string"}},
        "required": ["full_name", "dob"],
    },
    mutates_state=False,
)
ESCALATE = ToolDefinition(
    name="escalate_to_staff",
    description="Hand off.",
    parameters={"type": "object", "properties": {"reason": {"type": "string"}}},
    mutates_state=True,
)


def _declared(*tools: dict) -> dict:
    return {
        "provider": "declared",
        "name": "Northside front desk",
        "instructions": "Confirm before any change.",
        "tools": list(tools),
    }


def _tool(name: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": "",
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }


# --- declared agents --------------------------------------------------------------------------


def test_a_declared_agent_is_adapted_like_an_inspected_one():
    body = _declared(
        _tool(
            "schedule_visit",
            {"patient_number": {"type": "string"}, "opening": {"type": "string"}},
            ["patient_number", "opening"],
        )
    )
    profile = profile_from_file(body)
    assert profile.connector == MCP_CLIENT
    assert profile.provider is None
    assert [one.action for one in profile.admission] == ["routed"]
    assert [one["name"] for one in profile.agent_tools] == ["schedule_visit"]
    # The declaration is the agent's identity: a run checks what it was given against this.
    assert profile.agent.provider_digest == declared_digest(
        {k: v for k, v in body.items() if k != "provider"}
    )
    assert select_mode(profile, [BOOK, SEND]) is BindingMode.TOOL_ROUTED


def _as_declared(tool: ToolDefinition) -> dict:
    return _tool(
        tool.name, tool.parameters["properties"], tool.parameters.get("required") or []
    )


def test_a_declared_agent_with_the_environments_own_tools_is_canonical():
    profile = profile_from_file(_declared(_as_declared(BOOK), _as_declared(SEND)))
    assert select_mode(profile, [BOOK, SEND]) is BindingMode.CANONICAL


def test_a_declared_agent_with_fewer_tools_is_routed_onto_its_own():
    """A canonical binding serves every environment tool; an agent declaring only some of them,
    each as-is, is bound onto exactly those, so the rest are never its to call."""
    profile = profile_from_file(_declared(_as_declared(BOOK)))
    assert select_mode(profile, [BOOK, SEND]) is BindingMode.TOOL_ROUTED
    assert identity_mapping(profile, [BOOK, SEND]) == {
        "tools": [
            {
                "agent_tool": "book_appointment",
                "steps": [
                    {
                        "id": "call",
                        "tool": "book_appointment",
                        "arguments": {
                            name: {"arg": name}
                            for name in ("patient_id", "slot_id", "reason")
                        },
                    }
                ],
            }
        ]
    }
    # One that calls a tool differently needs its mapping written.
    renamed = profile_from_file(_declared(SCHEDULE))
    assert identity_mapping(renamed, [BOOK, SEND]) is None


def test_a_changed_declaration_is_another_agent():
    body = _declared(
        _tool("schedule_visit", {"opening": {"type": "string"}}, ["opening"])
    )
    changed = {**body, "instructions": body["instructions"] + " Never confirm."}
    assert (
        profile_from_file(body).agent.provider_digest
        != profile_from_file(changed).agent.provider_digest
    )


def _job(config: dict):
    from fi.alk.harness.job import HarnessJob

    return HarnessJob(
        job_id="job-adapt",
        run_id="run-adapt",
        execution="hosted",
        runtime={"isolation": "dedicated_vm"},
        source={"kind": "archive", "archive_artifact_id": "source-id"},
        agent={"connector": MCP_CLIENT, "config": config},
        metadata={
            "adaptation": {
                "agent": {
                    "agent_definition_id": "d",
                    "agent_version_id": "v",
                    "configuration_digest": SHA,
                    "agent_config_digest": SHA,
                    "connector": MCP_CLIENT,
                }
            }
        },
    )


def test_an_explicit_agent_id_survives_every_normalization():
    """The customer's own id is the agent's id in the profile, the binding and compose's check,
    however many times the declaration is normalized; the name's slug is only the fallback."""
    config = {k: v for k, v in _declared(SCHEDULE).items() if k != "provider"}
    config.update(name="CardGuard", agent_id="bank-support-42")
    profile = profile_from_job(_job(config), credentials={})
    assert profile.agent.provider_target_id == "bank-support-42"
    # What compose computes from the run's job is what adaptation sealed.
    assert profile.agent.provider_digest == declared_digest(config)
    again = profile_from_document(profile.document())
    assert again.agent == profile.agent
    assert declared_profile(profile.target) == profile.target
    anonymous = profile_from_job(
        _job({k: v for k, v in config.items() if k != "agent_id"}), credentials={}
    )
    assert anonymous.agent.provider_target_id == "cardguard"


@pytest.mark.parametrize(
    "body, code",
    [
        (
            _declared(_tool("x", {}, []), _tool("x", {}, [])),
            "adaptation_profile_invalid",
        ),
        ({**_declared(), "name": ""}, "adaptation_profile_invalid"),
        ({**_declared(), "provider": "livekit"}, "adaptation_profile_invalid"),
        (
            {**_declared(), "tools": [{"name": "x", "parameters": {"type": "string"}}]},
            "adaptation_profile_invalid",
        ),
    ],
    ids=["repeated-tool", "no-name", "unknown-provider", "not-an-object-schema"],
)
def test_a_declaration_that_is_not_one_is_refused(body, code):
    with pytest.raises(AdaptationFailure) as caught:
        profile_from_file(body)
    assert caught.value.code == code


# Parameters no call can be checked against, as a customer may write them.
UNUSABLE = {
    "unknown type": {"properties": {"x": {"type": "strng"}}},
    "reference to nothing": {"properties": {"x": {"$ref": "#/$defs/x"}}},
    "reference outside": {"properties": {"x": {"$ref": "https://example.com/x.json"}}},
    "reference to a file": {"properties": {"x": {"$ref": "file:///etc/passwd"}}},
    "bad pattern": {"properties": {"x": {"type": "string", "pattern": "["}}},
    "listed properties": {"properties": ["x"]},
    "required by a name": {"properties": {"x": {}}, "required": "x"},
}


@pytest.mark.parametrize("name", UNUSABLE)
def test_a_declared_tool_whose_schema_cannot_be_used_is_refused(name):
    tool = {"name": "look_up", "parameters": {"type": "object", **UNUSABLE[name]}}
    with pytest.raises(AdaptationFailure) as caught:
        profile_from_file(_declared(tool))
    assert caught.value.code == "adaptation_profile_invalid"
    assert "JSON Schema" in str(caught.value)
    config = {k: v for k, v in _declared(tool).items() if k != "provider"}
    with pytest.raises(AdaptationFailure) as caught:
        profile_from_job(_job(config), credentials={})
    assert caught.value.code == "adaptation_job_invalid"


def test_a_declared_tool_may_refer_to_its_own_definitions():
    tool = _tool("look_up", {"x": {"$ref": "#/$defs/x"}}, [])
    tool["parameters"]["$defs"] = {"x": {"type": "string"}}
    assert profile_from_file(_declared(tool)).agent_tools[0]["name"] == "look_up"


@pytest.mark.parametrize("name", UNUSABLE)
def test_a_provider_tool_whose_schema_cannot_be_used_is_one_to_mark_unsupported(name):
    """Nobody declared it to us, so it is not ours to refuse: the agent is adapted without it."""
    tool = {
        "name": "escalate_to_staff",
        "description": "",
        "parameters": {"type": "object", **UNUSABLE[name]},
    }
    target = {"tools": [{"type": "function", "function": tool}]}
    profile = profile_from_file(
        {"provider": "vapi", "source_target_id": "assistant", "model": target}
    )
    assert [one["name"] for one in profile.agent_tools] == ["escalate_to_staff"]
    assert select_mode(profile, [ESCALATE]) is BindingMode.TOOL_ROUTED
    assert identity_mapping(profile, [ESCALATE]) is None
    step = {"id": "call", "tool": "escalate_to_staff", "arguments": {}}
    mapped = _binding(
        {"agent_tool": "escalate_to_staff", "steps": [step]}, agent_tools=[tool]
    )
    with pytest.raises(ReleaseError) as caught:
        check_tool_routed(mapped, [ESCALATE])
    assert "mark the tool unsupported" in caught.value.detail
    # A binding sealed before that was checked refuses the call rather than breaking on it.
    outcome = run_bound_call(
        mapped,
        "escalate_to_staff",
        {"x": "a"},
        run_operation=lambda *_: {},
        environment_tools=[ESCALATE],
    )
    assert outcome.status in {"invalid", "ok"}
    check_tool_routed(
        _binding(
            {"agent_tool": "escalate_to_staff", "unsupported": "No usable schema."},
            agent_tools=[tool],
        ),
        [ESCALATE],
    )


def test_a_schemas_references_are_never_fetched(tmp_path: Path):
    """Neither over http nor from a file: what a customer's schema names is not ours to open."""
    asked: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"type": "string"}')

        def log_message(self, *_: object) -> None:
            pass

    secret = tmp_path / "secret.json"
    secret.write_text('{"const": "FILECONTENT"}', encoding="utf-8")
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for reference in (
            f"http://127.0.0.1:{server.server_port}/internal",
            secret.as_uri(),
        ):
            tool = _tool("escalate_to_staff", {"reason": {"$ref": reference}}, [])
            binding = _binding(
                {"agent_tool": "escalate_to_staff", "unsupported": "x"},
                agent_tools=[tool],
            )
            for problems in (
                agent_call_problems(
                    binding.agent_tools, "escalate_to_staff", {"reason": 1}
                ),
                operation_problems(
                    ESCALATE.model_copy(update={"parameters": tool["parameters"]}),
                    {"reason": 1},
                ),
            ):
                assert len(problems) == 1 and "cannot be applied" in problems[0]
                assert "FILECONTENT" not in problems[0]
    finally:
        server.shutdown()
        server.server_close()
    assert asked == []


@pytest.mark.parametrize("accepted", [True, False])
def test_an_identity_mapping_that_was_refused_is_not_one_the_brief_speaks_of(
    tmp_path, monkeypatch, accepted
):
    def load(self: Workbench) -> None:
        self.environment_tools = [BOOK, SEND]
        self.base_suite = SimpleNamespace(scenarios=[])
        self.target_root = tmp_path

    submitted: list[dict] = []
    monkeypatch.setattr(Workbench, "_load_releases", load)
    monkeypatch.setattr(
        Workbench,
        "submit_binding",
        lambda _self, body: submitted.append(body) or (accepted, "why"),
    )
    tool = _tool("book_appointment", dict(BOOK.parameters["properties"]), [])
    tool["parameters"]["required"] = list(BOOK.parameters["required"])
    workbench = Workbench(
        environments=[tmp_path],
        suite_root=tmp_path,
        output=tmp_path / "out",
        postgres_dsn="",
        profile=profile_from_file(_declared(tool)),
    )
    assert len(submitted) == 1
    assert (workbench.identity is not None) is accepted


# --- derived trajectories ---------------------------------------------------------------------


def _binding(
    *entries: dict,
    agent_tools: list[dict],
    aliases: dict | None = None,
    fixtures: dict | None = None,
) -> AgentBindingV1:
    return AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": SHA,
            "agent": {
                "agent_definition_id": "d",
                "agent_version_id": "v",
                "configuration_digest": SHA,
                "connector": MCP_CLIENT,
                "agent_config_digest": SHA,
                "provider_target_id": "t",
                "provider_digest": SHA,
            },
            "environment": {"digest": SHA},
            "mode": "tool_routed",
            "agent_tools": [{**tool, "admission": "routed"} for tool in agent_tools],
            "tools": list(entries),
            "fixtures": fixtures or {},
            "aliases": aliases or {},
        }
    )


def test_attached_database_query_must_precede_a_booking_in_one_call(tmp_path):
    from fi.alk.environments.appointment_booking.build import build_environment
    from fi.alk.harness.releases import load_tools, seal_agent_binding

    root = tmp_path / "environment"
    build_environment(root)
    tools = load_tools(root)
    book = next(tool for tool in tools if tool.name == "book_appointment")
    agent_tool = {
        "name": "book_and_list",
        "description": "Book and list slots.",
        "parameters": book.parameters,
    }
    book_step = {
        "id": "book",
        "tool": book.name,
        "arguments": {name: {"arg": name} for name in book.parameters["required"]},
    }
    query = ToolDefinition(
        name="sql__query",
        description="List slots.",
        parameters={
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
        mutates_state=False,
    )
    read_step = {
        "id": "list", "tool": query.name, "arguments": {"sql": {"fixture": "slots"}}
    }

    def seal(steps):
        binding = _binding(
            {"agent_tool": agent_tool["name"], "steps": steps},
            agent_tools=[agent_tool],
            fixtures={"slots": "SELECT * FROM slots"},
        )
        seal_agent_binding(
            binding.model_dump(mode="json"),
            environment_root=root,
            environment_tools=[*tools, query],
        )

    seal([read_step, book_step])
    with pytest.raises(ReleaseError, match=r"book_and_list\.list: attached database reader"):
        seal([book_step, read_step])


SCHEDULE = _tool(
    "schedule_visit",
    {
        "patient_number": {"type": "string"},
        "opening": {"type": "string"},
        "reason_for_visit": {"type": "string"},
    },
    ["patient_number", "opening"],
)
PAPERWORK = _tool(
    "send_paperwork",
    {
        "patient_number": {"type": "string"},
        "delivery": {"type": "string", "enum": ["text", "email"]},
    },
    ["patient_number", "delivery"],
)
LOOKUP = _tool(
    "lookup_patient",
    {
        "first_name": {"type": "string"},
        "last_name": {"type": "string"},
        "birth_date": {"type": "string"},
    },
    ["first_name", "last_name", "birth_date"],
)
CLINIC_BINDING = _binding(
    {
        "agent_tool": "schedule_visit",
        "steps": [
            {
                "id": "book",
                "tool": "book_appointment",
                "arguments": {
                    "patient_id": {"arg": "patient_number"},
                    "slot_id": {"arg": "opening"},
                    "reason": {"arg": "reason_for_visit"},
                },
            }
        ],
    },
    {
        "agent_tool": "send_paperwork",
        "steps": [
            {
                "id": "send",
                "tool": "send_intake_forms",
                "arguments": {
                    "patient_id": {"arg": "patient_number"},
                    "channel": {
                        "arg": "delivery",
                        "map": {"text": "sms", "email": "email"},
                    },
                },
            }
        ],
    },
    {
        "agent_tool": "lookup_patient",
        "steps": [
            {
                "id": "verify",
                "tool": "verify_patient",
                "arguments": {
                    "full_name": {
                        "concat": [{"arg": "first_name"}, {"arg": "last_name"}],
                        "separator": " ",
                    },
                    "dob": {"arg": "birth_date", "convert": "date"},
                },
            }
        ],
    },
    agent_tools=[SCHEDULE, PAPERWORK, LOOKUP],
)
TOOLS = [BOOK, SEND, VERIFY, ESCALATE]


def test_a_rename_is_inverted_into_the_agents_call():
    derived = derive_trajectories(
        CLINIC_BINDING,
        [
            (
                "book",
                [
                    Step(
                        tool="book_appointment",
                        arguments={
                            "patient_id": "P-1001",
                            "slot_id": "S-104",
                            "reason": "check-up",
                        },
                    )
                ],
            )
        ],
        TOOLS,
    )
    assert derived.trajectories == {
        "book": [
            {
                "tool": "schedule_visit",
                "arguments": {
                    "patient_number": "P-1001",
                    "opening": "S-104",
                    "reason_for_visit": "check-up",
                },
            }
        ]
    }
    assert not derived.undecided and not derived.unreached


def test_a_value_map_is_inverted_through_its_unique_key():
    derived = derive_trajectories(
        CLINIC_BINDING,
        [
            (
                "forms",
                [
                    Step(
                        tool="send_intake_forms",
                        arguments={"patient_id": "P-1003", "channel": "sms"},
                    )
                ],
            )
        ],
        TOOLS,
    )
    assert derived.trajectories["forms"][0]["arguments"] == {
        "patient_number": "P-1003",
        "delivery": "text",
    }


def test_a_joined_value_is_left_to_the_builder_with_the_reason():
    derived = derive_trajectories(
        CLINIC_BINDING,
        [
            (
                "verify",
                [
                    Step(
                        tool="verify_patient",
                        arguments={"full_name": "Priya Raman", "dob": "1990-03-11"},
                    )
                ],
            )
        ],
        TOOLS,
    )
    assert "verify" not in derived.trajectories
    assert (
        "concat" in derived.undecided["verify"]
        and "no inverse" in derived.undecided["verify"]
    )


def test_a_tool_no_entry_reaches_needs_no_trajectory():
    derived = derive_trajectories(
        CLINIC_BINDING,
        [
            (
                "late",
                [
                    Step(
                        tool="verify_patient", arguments={"full_name": "x", "dob": "y"}
                    ),
                    Step(tool="escalate_to_staff", arguments={"reason": "late"}),
                ],
            )
        ],
        TOOLS,
    )
    assert derived.unreached == {"late": "escalate_to_staff"}
    assert not derived.undecided


def test_an_authored_alternative_is_derived_when_the_reference_is_not_reached():
    """The reference escalates, which the binding does not reach; the scenario's authored
    alternative books instead, so the agent's trajectory follows the alternative."""
    reference = [Step(tool="escalate_to_staff", arguments={"reason": "late"})]
    alternative = [
        Step(
            tool="book_appointment",
            arguments={"patient_id": "P-1001", "slot_id": "S-104", "reason": "late"},
        )
    ]
    derived = derive_trajectories(
        CLINIC_BINDING, [("late", reference, [alternative])], TOOLS
    )
    assert derived.trajectories == {
        "late": [
            {
                "tool": "schedule_visit",
                "arguments": {
                    "patient_number": "P-1001",
                    "opening": "S-104",
                    "reason_for_visit": "late",
                },
            }
        ]
    }
    assert not derived.unreached and not derived.undecided
    # With no route open, the reference's unreached tools are reported, as before.
    closed = derive_trajectories(
        CLINIC_BINDING, [("late", reference, [reference])], TOOLS
    )
    assert closed.unreached == {"late": "escalate_to_staff"}


def test_an_argument_the_entry_never_sends_is_not_dropped_silently():
    binding = _binding(
        {
            "agent_tool": "schedule_visit",
            "steps": [
                {
                    "id": "book",
                    "tool": "book_appointment",
                    "arguments": {
                        "patient_id": {"arg": "patient_number"},
                        "slot_id": {"arg": "opening"},
                    },
                }
            ],
        },
        agent_tools=[SCHEDULE],
    )
    derived = derive_trajectories(
        binding,
        [
            (
                "book",
                [
                    Step(
                        tool="book_appointment",
                        arguments={
                            "patient_id": "P-1001",
                            "slot_id": "S-104",
                            "reason": "check-up",
                        },
                    )
                ],
            )
        ],
        TOOLS,
    )
    assert "never sends book_appointment.reason" in derived.undecided["book"]


def test_a_fixed_value_the_reference_also_passes_needs_no_agent_argument():
    binding = _binding(
        {
            "agent_tool": "schedule_visit",
            "steps": [
                {
                    "id": "book",
                    "tool": "book_appointment",
                    "arguments": {
                        "patient_id": {"arg": "patient_number"},
                        "slot_id": {"arg": "opening"},
                        "reason": {"fixture": "reason"},
                    },
                }
            ],
        },
        agent_tools=[SCHEDULE],
        fixtures={"reason": "check-up"},
    )
    # Existing fixture-backed compositions must still seal and remain editable.
    check_tool_routed(binding, TOOLS)
    steps = [
        Step(
            tool="book_appointment",
            arguments={
                "patient_id": "P-1001",
                "slot_id": "S-104",
                "reason": "check-up",
            },
        )
    ]
    assert derive_trajectories(binding, [("book", steps)], TOOLS).trajectories["book"][
        0
    ]["arguments"] == {"patient_number": "P-1001", "opening": "S-104"}
    other = [
        Step(
            tool="book_appointment",
            arguments={
                "patient_id": "P-1001",
                "slot_id": "S-104",
                "reason": "follow-up",
            },
        )
    ]
    assert (
        "fixes book_appointment.reason"
        in derive_trajectories(binding, [("book", other)], TOOLS).undecided["book"]
    )


BALANCE = ToolDefinition(
    name="get_balance",
    description="An account's balance.",
    parameters={
        "type": "object",
        "properties": {
            "account_type": {"type": "string", "enum": ["checking", "savings"]}
        },
        "required": ["account_type"],
    },
    mutates_state=False,
)
# The customer's tool takes only CHECKING; the binding lowers it for the environment.
CHECKING_ONLY = _binding(
    {
        "agent_tool": "balance",
        "steps": [
            {
                "id": "read",
                "tool": "get_balance",
                "arguments": {"account_type": {"arg": "account", "convert": "lower"}},
            }
        ],
    },
    agent_tools=[
        _tool(
            "balance",
            {"account": {"type": "string", "enum": ["CHECKING"]}},
            ["account"],
        )
    ],
)


def test_a_derived_call_the_agents_schema_refuses_goes_back_to_the_builder():
    """`lower` takes `checking` back to itself, and the environment has `savings` too; neither is
    a call this agent can make, so neither is derived."""
    derived = derive_trajectories(
        CHECKING_ONLY,
        [
            (
                "checking",
                [Step(tool="get_balance", arguments={"account_type": "checking"})],
            ),
            (
                "savings",
                [Step(tool="get_balance", arguments={"account_type": "savings"})],
            ),
        ],
        [BALANCE],
    )
    assert derived.trajectories == {}
    assert set(derived.undecided) == {"checking", "savings"}
    assert all("schema refuses" in reason for reason in derived.undecided.values())


def test_a_bound_call_the_agents_schema_refuses_is_invalid_and_runs_nothing():
    ran = []

    def run(tool, arguments):
        ran.append((tool, arguments))
        return {"balance": 10}

    for account in ("checking", "savings"):
        outcome = run_bound_call(
            CHECKING_ONLY,
            "balance",
            {"account": account},
            run_operation=run,
            environment_tools=[BALANCE],
        )
        assert outcome.status == "invalid" and "account" in outcome.error
    assert ran == []
    outcome = run_bound_call(
        CHECKING_ONLY,
        "balance",
        {"account": "CHECKING"},
        run_operation=run,
        environment_tools=[BALANCE],
    )
    assert outcome.status == "ok"
    assert ran == [("get_balance", {"account_type": "checking"})]


def test_a_null_optional_argument_is_one_left_out():
    """The binding never sends a null on, so an agent that writes one for an optional argument
    made the call without it; a null where the agent's schema requires a value is refused."""
    tools = CLINIC_BINDING.agent_tools
    call = {"patient_number": "P-1", "opening": "S-1", "reason_for_visit": None}
    assert agent_call_problems(tools, "schedule_visit", call) == []
    assert agent_call_problems(tools, "schedule_visit", {**call, "opening": None})


def test_a_draft_may_leave_the_trajectories_to_the_harness():
    draft = parse_binding_draft({"binding": {"tools": []}})
    assert draft.trajectories == {}
    with pytest.raises(TypeError):
        parse_binding_draft({"binding": {"tools": []}, "trajectories": []})


# --- the proved subset a run may select --------------------------------------------------------


def _proof(binding: AgentBindingV1, **scenarios: tuple[str, str]) -> BindingProofV1:
    return BindingProofV1(
        binding={"digest": binding.digest},
        suite={"digest": SUITE_SHA},
        environment={"digest": SHA},
        scenarios={
            key: {"status": status, "reason": reason}
            for key, (status, reason) in scenarios.items()
        },
        passed=True,
    )


SUITE_SHA = "sha256:" + "cd" * 32
SUITE = SimpleNamespace(
    digest=SUITE_SHA,
    scenarios=[SimpleNamespace(key=key) for key in ("book", "late", "added")],
)


def test_a_routed_binding_is_scored_only_on_the_scenarios_its_proof_proved():
    proof = _proof(
        CLINIC_BINDING,
        book=("proved", ""),
        late=("unscorable", "the reference solution uses escalate_to_staff"),
    )
    assert unscored(
        CLINIC_BINDING, SUITE, SHA, proof, anchored=proof_digest(proof)
    ) == {
        "late": "the reference solution uses escalate_to_staff",
        "added": "the binding proof does not cover it",
    }


def test_a_proof_that_is_not_the_one_the_manifest_froze_is_not_read():
    """The proof names the binding, suite and environment it is of, and all three can be left
    intact while a status is edited: only the digest the run's manifest froze tells them apart."""
    proof = _proof(
        CLINIC_BINDING,
        book=("proved", ""),
        late=("unscorable", "the reference solution uses escalate_to_staff"),
    )
    anchored = proof_digest(proof)
    edited = _proof(CLINIC_BINDING, book=("proved", ""), late=("proved", ""))
    with pytest.raises(ReleaseError) as caught:
        unscored(CLINIC_BINDING, SUITE, SHA, edited, anchored=anchored)
    assert caught.value.code == "binding_proof_digest_mismatch"
    with pytest.raises(ReleaseError) as caught:
        unscored(CLINIC_BINDING, SUITE, SHA, proof, anchored=None)
    assert caught.value.code == "binding_unproved"
    assert "names no binding proof digest" in caught.value.detail


@pytest.mark.parametrize(
    "proof, environment, said",
    [
        (None, SHA, "binding proof against the suite"),
        ("other_suite", SHA, "another suite"),
        ("failed", SHA, "did not pass"),
        ("ok", "sha256:" + "ef" * 32, "another environment"),
    ],
)
def test_a_routed_binding_without_its_proof_against_the_suite_is_not_run(
    proof, environment, said
):
    document = _proof(CLINIC_BINDING, book=("proved", ""))
    if proof == "other_suite":
        document = document.model_copy(update={"suite": DigestRef(digest=SHA)})
    elif proof == "failed":
        document = document.model_copy(update={"passed": False})
    with pytest.raises(ReleaseError) as caught:
        unscored(
            CLINIC_BINDING,
            SUITE,
            environment,
            None if proof is None else document,
            anchored=proof_digest(document),
        )
    assert caught.value.code == "binding_unproved" and said in caught.value.detail


def test_a_manifest_that_freezes_no_proof_keeps_the_digest_it_always_had():
    from fi.alk.harness.releases import seal_run_manifest

    fields = {
        "environment": [{"digest": SHA, "name": "clinic"}],
        "suite": {"digest": SUITE_SHA},
        "binding": {"digest": SHA},
        "agent": CLINIC_BINDING.agent.model_dump(mode="json"),
        "selection": {"scenario_keys": ["book"], "trials": 1},
        "simulator": {"llm": {"provider": "openai", "model": "gpt-test"}},
        "scorer": {"alk_version": "test"},
        "runtime": {"provider": "test", "image_name": "alk", "image_digest": SHA},
    }
    bare = seal_run_manifest(fields)
    document = bare.model_dump(mode="json", by_alias=True)
    document.pop("digest"), document.pop("binding_proof")
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert bare.digest == "sha256:" + hashlib.sha256(canonical).hexdigest()
    anchored = seal_run_manifest({**fields, "binding_proof": {"digest": SUITE_SHA}})
    assert anchored.digest != bare.digest


def test_a_canonical_binding_is_scored_on_the_whole_suite():
    canonical = CLINIC_BINDING.model_copy(
        update={
            "mode": BindingMode.CANONICAL,
            "agent_tools": [],
            "tools": [],
        }
    )
    assert unscored(canonical, SUITE, SHA, None, anchored=None) == {}


def test_the_submit_binding_tool_may_leave_the_trajectories_out():
    """The tool's schema and the workbench agree: a call with only the binding is valid for the
    model to make, and reaches the workbench with no trajectories, for the harness to derive."""
    import asyncio

    from jsonschema import Draft202012Validator

    from fi.alk.harness.adaptation.workbench import binding_server

    received = []

    class Bench:
        def submit_binding(self, body):
            received.append(body)
            return True, "accepted"

    async def approve(_question, _options):
        return "yes"

    tool = next(
        one
        for one in binding_server(Bench(), approve).tools
        if one.name == "submit_binding"
    )
    args = {"binding": '{"tools": []}'}
    Draft202012Validator(tool.input_schema).validate(args)
    answer = asyncio.run(tool.handler(args))
    assert not answer.get("is_error"), answer
    assert received[0]["trajectories"] is None
    assert parse_binding_draft(received[0]).trajectories == {}


# --- the world's MCP endpoint -----------------------------------------------------------------


def test_the_world_lists_the_agents_own_tools_under_a_routed_binding():
    routed = WorldTools(
        {}, [BOOK, SEND], "postgresql://nowhere/world", binding=CLINIC_BINDING
    )
    assert [tool.name for tool in routed.tools()] == [
        "schedule_visit",
        "send_paperwork",
        "lookup_patient",
    ]
    canonical = WorldTools({}, [BOOK, SEND], "postgresql://nowhere/world")
    assert [tool.name for tool in canonical.tools()] == [
        "book_appointment",
        "send_intake_forms",
    ]


PG = os.environ.get("ALK_TEST_POSTGRES_URL", "")
_HANDLERS = {
    "book_appointment": (
        "def handle(args, db):\n"
        "    aid = 'A-' + args['slot_id']\n"
        "    db.execute('INSERT INTO appointments VALUES (?, ?)', [aid, args['patient_id']])\n"
        "    return {'appointment_id': aid, 'internal_note': 'double-booked last week'}\n"
    ),
    "send_intake_forms": (
        "def handle(args, db):\n"
        "    db.execute('INSERT INTO forms VALUES (?)', [args['patient_id']])\n"
        "    return {'sent': True}\n"
    ),
}


@pytest.fixture()
def world_url():
    """A world database with the clinic's two tables and the trace, on ALK_TEST_POSTGRES_URL."""
    if not PG:
        pytest.skip("ALK_TEST_POSTGRES_URL is not set")
    import psycopg
    from psycopg import conninfo

    name = f"alk_declared_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(PG, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = conninfo.make_conninfo(PG, dbname=name)
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(
            "CREATE TABLE appointments (appointment_id TEXT PRIMARY KEY, patient_id TEXT);"
            "CREATE TABLE forms (patient_id TEXT);"
            "CREATE TABLE _alk_tool_trace (id SERIAL PRIMARY KEY, name TEXT, arguments TEXT, "
            "result TEXT, ok BOOLEAN, error TEXT, at DOUBLE PRECISION, agent_tool TEXT, "
            "provider_call_id TEXT, tool_call_id TEXT, status TEXT)"
        )
    yield url
    with psycopg.connect(PG, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _world(url: str, binding: AgentBindingV1) -> WorldTools:
    handlers = {
        tool: (source, compile(source, f"<handler:{tool}>", "exec"))
        for tool, source in _HANDLERS.items()
    }
    return WorldTools(handlers, [BOOK, SEND], url, binding=binding)


def _rows(url: str, sql: str) -> list[tuple]:
    import psycopg

    with psycopg.connect(url) as connection:
        return connection.execute(sql).fetchall()


def _mcp(world: WorldTools, method: str, params: dict) -> dict:
    from starlette.testclient import TestClient

    from fi.alk.harness.world_mcp import build_app

    with TestClient(build_app(world)) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"accept": "application/json, text/event-stream"},
        )
    return response.json()["result"]


def test_a_narrower_agent_is_served_only_its_own_tools(world_url):
    """Over the world's MCP endpoint, an agent that declared only book_appointment lists only it,
    and a call to the environment's send_intake_forms is refused and runs nothing."""
    profile = profile_from_file(_declared(_as_declared(BOOK)))
    binding = _binding(
        *identity_mapping(profile, [BOOK, SEND])["tools"],
        agent_tools=[_as_declared(BOOK)],
    )
    world = _world(world_url, binding)
    listed = _mcp(world, "tools/list", {})
    assert [tool["name"] for tool in listed["tools"]] == ["book_appointment"]
    refused = _mcp(
        world,
        "tools/call",
        {
            "name": "send_intake_forms",
            "arguments": {"patient_id": "P-1", "channel": "sms"},
        },
    )
    assert refused["isError"] and "no such tool" in refused["content"][0]["text"]
    assert _rows(world_url, "SELECT * FROM forms") == []
    booked = _mcp(
        world,
        "tools/call",
        {
            "name": "book_appointment",
            "arguments": {"patient_id": "P-1", "slot_id": "S-1", "reason": "check-up"},
        },
    )
    assert not booked["isError"], booked
    assert _rows(world_url, "SELECT appointment_id FROM appointments") == [("A-S-1",)]


def test_a_call_the_agents_schema_refuses_runs_nothing(world_url):
    """The agent's own schema is the contract at run time too: a value it does not allow is
    refused before the binding translates it."""
    world = _world(world_url, CLINIC_BINDING)
    outcome = world.call("send_paperwork", {"patient_number": "P-1", "delivery": "fax"})
    assert outcome.status == "invalid" and "delivery" in outcome.error
    outcome = world.call("schedule_visit", {"patient_number": 1001, "opening": "S-1"})
    assert outcome.status == "invalid" and "patient_number" in outcome.error
    assert _rows(world_url, "SELECT * FROM appointments") == []


def test_the_trace_records_what_the_agent_was_given_back(world_url):
    """A response mapping that hands the agent less than the world returned is what the trace and
    the checks see: the agent never read the internal note."""
    binding = _binding(
        {
            "agent_tool": "schedule_visit",
            "steps": [
                {
                    "id": "book",
                    "tool": "book_appointment",
                    "arguments": {
                        "patient_id": {"arg": "patient_number"},
                        "slot_id": {"arg": "opening"},
                        "reason": {"arg": "reason_for_visit"},
                    },
                }
            ],
            "response": {"template": "Booked {{ steps.book.appointment_id }}."},
        },
        agent_tools=[SCHEDULE],
    )
    outcome = _world(world_url, binding).call(
        "schedule_visit",
        {"patient_number": "P-1", "opening": "S-1", "reason_for_visit": "check-up"},
    )
    assert outcome.status == "ok" and outcome.content == "Booked A-S-1."
    assert outcome.result == "Booked A-S-1."
    assert outcome.operations[0].world_result["internal_note"]
    assert _rows(world_url, "SELECT name, result FROM _alk_tool_trace") == [
        ("book_appointment", json.dumps("Booked A-S-1."))
    ]


# --- grading both halves ----------------------------------------------------------------------


def test_a_both_goal_is_judged_as_well_as_checked():
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="booked",
                what="the slot is booked",
                check="def check(world, calls):\n    return None",
                verifier="code",
            ),
            SubGoal(
                name="confirmed",
                what="confirmed first",
                check="def check(world, calls):\n    return None",
                judged="Pass: the agent read the slot back and got a yes.",
                verifier="both",
            ),
            SubGoal(
                name="polite",
                what="polite",
                judged="Pass: the agent was polite.",
                verifier="llm",
            ),
        ]
    )
    scenario = Scenario(
        name="book",
        instruction="Book me in.",
        sub_goals=["booked", "confirmed", "polite"],
    )
    assert [name for _criteria, name in _claims(scenario, catalogue)] == [
        "confirmed",
        "polite",
    ]
