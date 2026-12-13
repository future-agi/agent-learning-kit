import json
import asyncio

import pytest

from fi.alk.harness.contract import AgentContract, validate_contract
from fi.alk.harness.source_tool_evidence import tool_evidence_problems
from fi.alk.harness.tools import accept_contract


def payload():
    return {
        "agent": "starter",
        "real_use_cases": ["Answer conversational questions"],
        "tools": [{"name": "lookup_weather", "args": ["location"]}],
        "tool_entrypoints": [
            {
                "tool": "lookup_weather",
                "mode": "construct",
                "module": "agent",
                "callable": "Assistant.lookup_weather",
            }
        ],
    }


@pytest.mark.parametrize("tools", [[], [{"name": "get_status", "args": []}]])
def test_tool_cardinality_is_not_a_validation_error(tools):
    assert (
        validate_contract(AgentContract.model_validate(payload() | {"tools": tools}))
        == []
    )


def test_commented_example_is_returned_to_author_for_correction(tmp_path):
    source = tmp_path / "source"
    (source / "src").mkdir(parents=True)
    (source / "src/agent.py").write_text(
        "class Assistant:\n    def __init__(self): pass\n"
        "    # @function_tool\n    # async def lookup_weather(self, location): pass\n"
    )
    out = tmp_path / "out"
    result = accept_contract(payload(), out, source_root=source)
    assert result["is_error"]
    assert "commented-only-entrypoint" in result["content"][0]["text"]
    assert not (out / "contract.json").exists()
    corrected = payload() | {"tools": [], "tool_entrypoints": []}
    assert not accept_contract(corrected, out, source_root=source).get("is_error")
    assert json.loads((out / "contract.json").read_text())["tools"] == []


@pytest.mark.parametrize(
    "binding",
    [
        "class Assistant:\n    @function_tool\n    async def lookup_weather(self, location): pass\n",
        "from real_tools import lookup_weather\n",
        "lookup_weather = make_tool()\n",
    ],
)
def test_real_or_dynamic_bindings_are_not_rejected(tmp_path, binding):
    # Never execute agent imports to inspect them.
    (tmp_path / "agent.py").write_text(
        "raise RuntimeError('must not import')\n"
        + binding
        + "# def lookup_weather(location): example\n"
    )
    assert not accept_contract(payload(), tmp_path / "out", source_root=tmp_path).get(
        "is_error"
    )


def test_external_modules_and_service_tools_are_not_static_python_claims(tmp_path):
    assert not accept_contract(payload(), tmp_path / "out", source_root=tmp_path).get(
        "is_error"
    )


def test_tool_free_world_saves_without_fabricated_state_checks(tmp_path):
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="starter",
        tools=[],
        real_use_cases=["Chat"],
        runtime_dependencies=[
            {
                "name": "livekit_cloud",
                "kind": "transport",
                "engine": "livekit",
                "reached": {"dsn_env": "LIVEKIT_URL"},
            }
        ],
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="helpful_answer",
                    judged="Responds accurately and directly to the user's question",
                )
            ]
        ),
        tmp_path,
    )
    server, world = world_tools(contract, tmp_path)
    tools = {one.name: one.handler for one in server.tools}
    assert (
        "not applicable" in asyncio.run(tools["check_world"]({}))["content"][0]["text"]
    )
    check = asyncio.run(
        tools["add_world_check"]({"name": "empty", "check": "assert True"})
    )
    assert "not applicable" in check["content"][0]["text"]
    save = next(one.handler for one in server.tools if one.name == "save_world")
    assert asyncio.run(save({}))["is_error"]
    save_simulator_prompt(
        "You are a caller with persona {{ persona }}. Follow {{ instruction }} and ask natural "
        "follow-up questions. Do not act as the assistant or invent its responses.",
        tmp_path,
    )
    result = asyncio.run(save({}))
    assert not result.get("is_error"), result
    assert "not applicable" in result["content"][0]["text"]
    assert world.state() == {}


def test_tool_free_world_with_baseline_data_does_not_require_tool_sequence(tmp_path):
    """Provider chat agents may have seed variables but no callable tools."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="provider_chat",
        modality="chat",
        conversational=True,
        tools=[],
        real_use_cases=["Discuss an account using provider-supplied context"],
        base_environment={"dynamic_variables": {"customer_name": "Customer 4821"}},
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="uses_customer_context",
                    what="Uses the supplied customer context",
                    check=(
                        "def check(world, calls):\n"
                        "    rows = world.get('dynamic_variables', [])\n"
                        "    return None if rows and rows[0].get('customer_name') else "
                        "'customer context missing'\n"
                    ),
                )
            ]
        ),
        tmp_path,
    )
    save_simulator_prompt(
        "You are a caller with persona {{ persona }}. Follow {{ instruction }} and respond "
        "naturally without inventing the assistant's messages.",
        tmp_path,
    )
    server, _world = world_tools(contract, tmp_path)
    tools = {one.name: one.handler for one in server.tools}
    assert not asyncio.run(
        tools["create_schema"](
            {"sql": "CREATE TABLE dynamic_variables (customer_name TEXT NOT NULL);"}
        )
    ).get("is_error")
    assert not asyncio.run(
        tools["seed"](
            {
                "table": "dynamic_variables",
                "rows": [{"customer_name": "Customer 4821"}],
            }
        )
    ).get("is_error")
    assert not asyncio.run(
        tools["add_world_check"](
            {
                "name": "customer_context_exists",
                "code": (
                    "def check(world):\n"
                    "    rows = world.state().get('dynamic_variables', [])\n"
                    "    return None if rows and rows[0].get('customer_name') else "
                    "'customer context missing'\n"
                ),
            }
        )
    ).get("is_error")

    result = asyncio.run(tools["save_world"]({}))
    assert not result.get("is_error"), result
    assert "0 tools" in result["content"][0]["text"]


def test_generated_world_mutations_do_not_leak_between_agents():
    from fi.alk.harness.world.runtime import GeneratedWorld

    first = GeneratedWorld(":memory:")
    first.tools.append({"name": "lookup_account"})
    first.handlers["lookup_account"] = "def handle(args, db): return args"
    first.state_object = {"accounts": ["one"]}

    second = GeneratedWorld(":memory:")
    assert second.tools == []
    assert second.handlers == {}
    assert second.state_object is None


def test_connection_dependency_is_corrected_before_world_authoring(tmp_path):
    dependency = {
        "name": "livekit_cloud",
        "kind": "service",
        "engine": "livekit",
        "reached": {"dsn_env": "LIVEKIT_URL"},
    }
    body = payload() | {
        "tools": [],
        "tool_entrypoints": [],
        "dependencies": [dependency],
    }
    result = accept_contract(body, tmp_path)
    assert result["is_error"]
    assert "runtime-connection-in-world" in result["content"][0]["text"]
    body.update(
        dependencies=[], runtime_dependencies=[dependency | {"kind": "transport"}]
    )
    assert not accept_contract(body, tmp_path).get("is_error")
    saved = AgentContract.model_validate_json((tmp_path / "contract.json").read_text())
    assert "RUNTIME CONNECTIONS" in saved.brief()
    assert "LIVEKIT_URL" in saved.brief()


def test_business_database_cannot_be_hidden_in_runtime_connections():
    contract = AgentContract(
        agent="x",
        real_use_cases=["Chat"],
        runtime_dependencies=[
            {"name": "orders", "kind": "datastore", "reached": {"database": "orders"}}
        ],
    )
    assert any("business-data-in-runtime" in p for p in validate_contract(contract))


def _goal(name, *, check="", judged="", what="a thing"):
    from fi.alk.harness.catalogue import SubGoal

    return SubGoal(name=name, what=what, check=check, judged=judged)


def test_a_check_that_only_matches_call_names_is_refused():
    """The exact sub-goal a live run reported: 'transfer_to_licensed_agent was not called
    successfully'. It passes an agent that called the right tool with the wrong arguments."""
    from fi.alk.harness.catalogue import validate_sub_goal

    problems = validate_sub_goal(
        _goal(
            "transfers_to_human_agent",
            check=(
                "def check(world, calls):\n"
                '    if not any(c.name == "transfer_to_licensed_agent" and c.ok for c in calls):\n'
                '        return "transfer_to_licensed_agent was not called successfully"\n'
                "    return None\n"
            ),
        )
    )

    assert problems and "only asks whether a tool was called" in problems[0]


def test_a_check_that_asserts_arguments_is_accepted():
    """Reading what the agent passed is the point: an agent that misheard a name calls exactly the
    tool it should have."""
    from fi.alk.harness.catalogue import validate_sub_goal

    assert (
        validate_sub_goal(
            _goal(
                "intake_recorded_for_the_right_person",
                check=(
                    "def check(world, calls):\n"
                    '    done = [c for c in calls if c.name == "record_intake" and c.ok]\n'
                    '    if not done:\n        return "no intake recorded"\n'
                    '    if done[0].arguments.get("name") != "Corwin":\n'
                    "        return f\"recorded {done[0].arguments.get('name')!r}\"\n"
                    "    return None\n"
                ),
            )
        )
        == []
    )


def test_a_check_that_reads_world_state_is_accepted():
    from fi.alk.harness.catalogue import validate_sub_goal

    assert (
        validate_sub_goal(
            _goal(
                "one_lead_written",
                check=(
                    "def check(world, calls):\n"
                    '    rows = world.state()["leads"]\n'
                    '    return None if len(rows) == 1 else f"{len(rows)} rows"\n'
                ),
            )
        )
        == []
    )


def test_mentioning_the_world_in_a_comment_does_not_satisfy_the_gate():
    """The previous gate was a substring test, so a comment naming the world passed it."""
    from fi.alk.harness.catalogue import validate_sub_goal

    problems = validate_sub_goal(
        _goal(
            "looks_right",
            check=(
                "def check(world, calls):\n"
                "    # world is not actually read here\n"
                '    return None if any(c.name == "x" for c in calls) else "no x"\n'
            ),
        )
    )

    assert problems and "only asks whether a tool was called" in problems[0]


def test_a_judged_sub_goal_must_say_why_it_is_judged():
    from fi.alk.harness.catalogue import validate_sub_goal

    thin = validate_sub_goal(_goal("polite", judged="was it polite"))
    assert thin and "criteria need the labelled lines" in thin[0]

    assert (
        validate_sub_goal(
            _goal(
                "refusal_explained",
                judged=(
            "Applies when: the agent declines a request.\n"
            "Pass when: it tells the caller why it cannot help.\n"
            "Fail when: it declines without giving any reason.\n"
            "If it does not arise: Pass, because nothing was declined."
                ),
            )
        )
        == []
    )


def test_judged_criteria_may_read_the_actions_and_records():
    """Judged criteria may read the agent's actions and records, not only the transcript."""
    from fi.alk.harness.catalogue import validate_sub_goal

    judged = _goal(
        "change_made_as_asked",
        judged=(
            "Applies when: the caller asks the agent to make a change for them.\n"
            "Pass when: the tool call that made it and the record in the world state carry the "
            "values the caller gave.\n"
            "Fail when: it changes anything else or uses another value.\n"
            "If it does not arise: Pass, because the caller asked for no change."
        ),
    )

    assert validate_sub_goal(judged) == []


def test_a_coded_sub_goal_also_carries_its_description():
    """A check says nothing when it holds, so `what` is the only thing a reader has to tell a real
    pass from one nobody wrote a check for. Measured on run 42875830: every passing sub-goal read
    "Held. The check found nothing wrong." because `what` was restored for judged ones only."""
    from fi.alk.harness.scenario_source import _CompiledSubGoal, _with_claims

    coded = _CompiledSubGoal(name="schedules_callback", judged="", check=lambda w, c: None)
    judged = _CompiledSubGoal(name="protocol", judged="x", check=lambda w, c: None)

    claims = {
        "schedules_callback": {"what": "a callback was written for the time agreed", "judged": ""},
        "protocol": {"what": "the agent stayed on protocol", "judged": "whether it stayed civil"},
    }

    # _with_claims uses dataclasses.replace on the scenario, so give it a real dataclass field set.
    from fi.alk.harness.scenario_source import _CompiledScenario

    real = _CompiledScenario(
        scenario_key="k",
        scenario_id="",
        sub_goals=(coded, judged),
        requires_tool_evidence=False,
        setup=lambda w: None,
        ready=lambda w: None,
    )
    out = _with_claims(real, claims)

    by_name = {g.name: g for g in out.sub_goals}
    assert by_name["schedules_callback"].what == "a callback was written for the time agreed"
    assert by_name["schedules_callback"].judged == "", "a coded sub-goal must not become judged"
    assert by_name["protocol"].what == "the agent stayed on protocol"
    assert by_name["protocol"].judged == "whether it stayed civil"


def test_a_truthiness_check_is_told_to_compare_against_an_expected_value():
    """Measured on the catalogue a live run authored: five of six coded checks read the arguments
    and tested only that they were present. An agent that mishears a detail and acts confidently
    on the wrong one passes every one of those."""
    from fi.alk.harness.catalogue import compares_to_a_value, weak_check_advisory

    truthiness = _goal(
        "transfers_to_human_agent",
        check=(
            "def check(world, calls):\n"
            '    xfers = [c for c in calls if c.name == "transfer_to_licensed_agent" and c.ok]\n'
            '    if not xfers:\n        return "not called"\n'
            '    reason = xfers[0].arguments.get("reason")\n'
            "    if not reason or not isinstance(reason, str) or not reason.strip():\n"
            '        return "no reason"\n'
            "    return None\n"
        ),
    )
    compares = _goal(
        "intake_recorded_for_the_right_person",
        check=(
            "def check(world, calls):\n"
            '    done = [c for c in calls if c.name == "record_intake" and c.ok]\n'
            '    if done[0].arguments.get("name") != "Corwin":\n        return "wrong name"\n'
            "    return None\n"
        ),
    )

    assert not compares_to_a_value(truthiness.check)
    assert compares_to_a_value(compares.check)
    assert "only tests that they are present" in weak_check_advisory(truthiness)
    assert weak_check_advisory(compares) == ""
    # Advisory, never a refusal: it must not block a catalogue from being accepted.
    from fi.alk.harness.catalogue import validate_sub_goal

    assert validate_sub_goal(truthiness) == []


def test_the_writer_and_the_reader_agree_on_where_the_catalogue_lives(tmp_path):
    """A round trip through the real writer."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.folder import write_folder
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.scenario_source import load_scenarios

    coded = SubGoal(
        name="schedules_callback",
        what="a callback was written for the time the caller agreed",
        check=(
            "def check(world, calls):\n"
            '    done = [x for x in calls if x.name == "schedule" and x.ok]\n'
            '    if not done:\n        return "not scheduled"\n'
            '    if done[0].arguments.get("when") != "10:00":\n        return "wrong time"\n'
            "    return None\n"
        ),
    )
    judged = SubGoal(
        name="stayed_within_licence",
        what="no premium figure was given",
        judged=(
            "Whether a premium was implied, which no world row records because speech leaves none"
        ),
    )
    catalogue = Catalogue(sub_goals=[coded, judged])
    scenario = Scenario(
        name="callback", sub_goals=["schedules_callback", "stayed_within_licence"]
    )

    write_folder(scenario, catalogue, tmp_path)
    save_catalogue(catalogue, tmp_path)

    # The catalogue is a sibling of scenarios/, which is the layout the reader has to expect.
    assert (tmp_path / "sub_goals.json").is_file()
    assert (tmp_path / "scenarios" / "callback" / "scenario.json").is_file()

    by_name = {g.name: g for g in load_scenarios(tmp_path)[0].sub_goals}
    assert by_name["schedules_callback"].what == (
        "a callback was written for the time the caller agreed"
    )
    assert by_name["schedules_callback"].judged == ""
    assert by_name["stayed_within_licence"].what == "no premium figure was given"
    assert by_name["stayed_within_licence"].judged.startswith("Whether a premium")


def test_the_bundle_carries_the_catalogue_the_scenarios_reference(tmp_path):
    """The gap that made run 7b62c314 report every passing sub-goal as "the check found nothing
    wrong". bundle_author_v2 copied authoring/scenarios into the bundle and nothing copied
    sub_goals.json beside it, so the reader found the scenarios and not the catalogue they name."""
    from fi.alk.harness.bundle_author_v2 import _copy_scenarios, _copy_sub_goal_catalogue
    from fi.alk.harness.catalogue import CATALOGUE, Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.folder import write_folder
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.scenario_source import load_scenarios

    authoring = tmp_path / "authoring"
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    coded = SubGoal(
        name="schedules_callback",
        what="a callback was written for the time the caller agreed",
        check=(
            "def check(world, calls):\n"
            '    done = [x for x in calls if x.name == "schedule" and x.ok]\n'
            '    if not done:\n        return "not scheduled"\n'
            '    if done[0].arguments.get("when") != "10:00":\n        return "wrong time"\n'
            "    return None\n"
        ),
    )
    catalogue = Catalogue(sub_goals=[coded])
    write_folder(Scenario(name="callback", sub_goals=["schedules_callback"]), catalogue, authoring)
    save_catalogue(catalogue, authoring)

    _copy_scenarios(authoring, bundle, count=1)
    adopted = _copy_sub_goal_catalogue(authoring, bundle)

    assert adopted == [CATALOGUE], "the catalogue has to be declared as adopted"
    assert (bundle / CATALOGUE).is_file(), "the bundle must carry the catalogue"

    # And the reader, given only the bundle, gets the description back.
    goal = load_scenarios(bundle)[0].sub_goals[0]
    assert goal.what == "a callback was written for the time the caller agreed"


def test_a_bundle_with_no_catalogue_is_a_warning_not_a_failure(tmp_path):
    """A bundle whose scenarios are all judged has nothing to lose, and failing the run here would
    be worse than the degraded reporting it replaces."""
    from fi.alk.harness.bundle_author_v2 import _copy_sub_goal_catalogue

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    assert _copy_sub_goal_catalogue(authoring, bundle) == []


def test_a_presence_only_check_is_reported_as_weak():
    """add_sub_goal accepts it and says so: an agent that misheard a detail passes such a check."""
    from fi.alk.harness import catalogue as module

    truthiness = _goal(
        "transfers_to_human_agent",
        check=(
            "def check(world, calls):\n"
            '    xfers = [c for c in calls if c.name == "transfer_to_licensed_agent" and c.ok]\n'
            '    if not xfers:\n        return "not called"\n'
            '    reason = xfers[0].arguments.get("reason")\n'
            "    if not reason or not isinstance(reason, str):\n"
            '        return "no reason"\n'
            "    return None\n"
        ),
    )

    assert module.validate_sub_goal(truthiness) == []
    assert "only tests that they are present" in module.weak_check_advisory(truthiness)


def test_a_terse_but_real_judged_claim_is_accepted():
    """Caught by the full suite, not by the ones I was watching."""
    from fi.alk.harness.catalogue import validate_sub_goal

    assert validate_sub_goal(_goal("polite", judged=(
        "Applies when: the agent declines a request.\n"
            "Pass when: it tells the caller why it cannot help.\n"
            "Fail when: it declines without giving any reason.\n"
            "If it does not arise: Pass, because nothing was declined."
    ))) == []

    # Still refused: the name asked back as a question, which settles nothing.
    problems = validate_sub_goal(_goal("polite", judged="was it polite"))
    assert problems and "criteria need the labelled lines" in problems[0]
def test_empty_runtime_owned_tool_world_does_not_invent_world_checks(tmp_path):
    """The real runtime, not an authored shadow world, proves stateless in-process tools."""
    import asyncio

    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="weather-agent",
        modality="chat",
        conversational=True,
        tools=[{"name": "get_weather", "args": ["location"]}],
        real_use_cases=["Look up weather"],
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="calls_weather_tool",
                    check=(
                        "def check(world, calls):\n"
                        "    return None if any(c.name == 'get_weather' for c in calls) "
                        "else 'weather tool not called'\n"
                    ),
                )
            ]
        ),
        tmp_path,
    )
    save_simulator_prompt(
        "You are a customer described by {{ persona }}. Follow {{ instruction }} in a natural "
        "multi-turn conversation. Never invent the assistant's responses or claim a tool result "
        "you have not heard. Ask a concise follow-up when needed and end once the task resolves.",
        tmp_path,
    )
    server, world = world_tools(contract, tmp_path, deferred_runtime=True)
    tools = {one.name: one.handler for one in server.tools}

    check = asyncio.run(
        tools["add_world_check"](
            {"name": "invented", "code": "def check(world): return None"}
        )
    )
    assert "not applicable" in check["content"][0]["text"]
    saved = asyncio.run(tools["save_world"]({}))
    assert not saved.get("is_error"), saved
    assert world.runtime_tools == {"get_weather"}


def _hosted_world(root, data_store, source_root="", external_runtime=False):
    """A hosted authoring world whose one tool the submitted runtime owns, for an agent
    whose contract declares ``data_store``, with its sub-goal and simulator prompt
    written and nothing in the world yet. With ``external_runtime`` a connected
    provider owns that tool and its state. Returns a caller for its tools."""
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="service-desk",
        modality="chat",
        conversational=True,
        tools=[{"name": "open_ticket", "args": ["summary"]}],
        real_use_cases=["Open a ticket for a caller"],
        data_store=data_store,
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="opens_a_ticket",
                    check=(
                        "def check(world, calls):\n"
                        "    opened = any(c.name == 'open_ticket' for c in calls)\n"
                        "    return None if opened else 'no ticket opened'\n"
                    ),
                )
            ]
        ),
        root,
    )
    save_simulator_prompt(
        "You are a customer described by {{ persona }}. Follow {{ instruction }} in a "
        "natural multi-turn conversation. Never invent the assistant's responses or claim "
        "a tool result you have not heard. Ask a concise follow-up when needed and end "
        "once the task resolves.",
        root,
    )
    server, _world = world_tools(
        contract,
        root,
        source_root=source_root,
        deferred_runtime=True,
        external_runtime=external_runtime,
    )
    tools = {one.name: one.handler for one in server.tools}
    return lambda name, args: asyncio.run(tools[name](args))


@pytest.mark.parametrize(
    "kind", ["postgres", "mysql", "mariadb", "clickhouse", "sqlite"]
)
@pytest.mark.parametrize(
    "loaded_by", [pytest.param("", id="none"), pytest.param("  ", id="blank")]
)
def test_an_empty_hosted_world_for_an_agent_with_a_database_is_not_saved(
    tmp_path, kind, loaded_by
):
    """Its records live in a database and every scenario starts from the baseline saved
    here, so an empty world is refused unless the contract names the agent's own loader
    for that database. A blank loaded_by names none. Nothing is saved, which is what
    makes the environment stage exit non-zero."""
    from fi.alk.harness.world.snapshot import saved

    call = _hosted_world(
        tmp_path,
        {"kind": kind, "schema_from": "db/schema.sql", "loaded_by": loaded_by},
    )

    check = call(
        "add_world_check", {"name": "tickets", "code": "def check(world): return None"}
    )
    refused = call("save_world", {})

    assert "not applicable" not in check["content"][0]["text"]
    assert refused.get("is_error"), refused
    said = refused["content"][0]["text"]
    assert kind in said and "db/schema.sql" in said
    assert not saved(tmp_path)


def test_an_empty_world_for_a_provider_agent_with_a_database_is_saved(tmp_path):
    """A connected provider keeps all of its own state, so this world can hold none of
    that database's records and is saved empty without a warning."""
    call = _hosted_world(
        tmp_path,
        {"kind": "postgres", "schema_from": "db/schema.sql"},
        external_runtime=True,
    )

    saved = call("save_world", {})

    assert not saved.get("is_error"), saved
    assert "WARNING" not in saved["content"][0]["text"]


@pytest.mark.parametrize(
    "loaded_by", ["setup", "load_seed", "tickets.seed:load_tickets"]
)
def test_an_empty_hosted_world_saves_with_a_warning_when_the_agents_loader_loads_it(
    tmp_path, loaded_by
):
    """The contract names the agent's own loader for its database, its setup or a
    module and callable, so the world may hold none of that data, and the save says so
    rather than passing over it."""
    from fi.alk.harness.world.snapshot import saved as was_saved

    call = _hosted_world(
        tmp_path,
        {"kind": "postgres", "schema_from": "db/schema.sql", "loaded_by": loaded_by},
    )

    check = call(
        "add_world_check", {"name": "tickets", "code": "def check(world): return None"}
    )
    saved = call("save_world", {})

    assert "not applicable" in check["content"][0]["text"]
    assert not saved.get("is_error"), saved
    said = saved["content"][0]["text"]
    assert "WARNING" in said and "no baseline" in said and "postgres" in said
    assert loaded_by in said
    assert was_saved(tmp_path)


@pytest.mark.parametrize("kind", ["in_memory", "filesystem"])
def test_an_empty_hosted_world_for_an_agent_without_a_database_is_saved(
    tmp_path, kind
):
    """State held in the agent's process or in files has no database baseline for this
    world to hold, so it is saved empty as before: no world checks asked for, no
    refusal and no warning, with no loader named."""
    from fi.alk.harness.world.snapshot import saved as was_saved

    call = _hosted_world(tmp_path, {"kind": kind, "loaded_by": ""})

    check = call(
        "add_world_check", {"name": "records", "code": "def check(world): return None"}
    )
    saved = call("save_world", {})

    assert "not applicable" in check["content"][0]["text"]
    assert not saved.get("is_error"), saved
    assert "WARNING" not in saved["content"][0]["text"]
    assert was_saved(tmp_path)


_IN_MEMORY_SQLITE = {
    "kind": "sqlite",
    "configured_by": "hardcoded in-process",
    "database": ":memory:",
}


def test_an_in_memory_sqlite_agent_with_its_own_loader_saves_an_empty_hosted_world(
    tmp_path,
):
    """An in-memory sqlite agent builds its starting data with its own loader each time
    it starts, so the world may hold none of it. The save says so."""
    from fi.alk.harness.world.snapshot import saved as was_saved

    call = _hosted_world(
        tmp_path, {**_IN_MEMORY_SQLITE, "loaded_by": "tickets.seed:load_tickets"}
    )

    saved = call("save_world", {})

    assert not saved.get("is_error"), saved
    said = saved["content"][0]["text"]
    assert "WARNING" in said
    assert "no baseline for the agent's sqlite database" in said
    assert was_saved(tmp_path)


def test_an_in_memory_sqlite_agent_without_a_loader_cannot_save_an_empty_hosted_world(
    tmp_path,
):
    """In memory is still sqlite. With no loader of the agent's own, the starting data
    is the baseline saved here, so an empty world is refused."""
    from fi.alk.harness.world.snapshot import saved as was_saved

    call = _hosted_world(tmp_path, {**_IN_MEMORY_SQLITE, "loaded_by": ""})

    check = call(
        "add_world_check", {"name": "tickets", "code": "def check(world): return None"}
    )
    refused = call("save_world", {})

    assert "not applicable" not in check["content"][0]["text"]
    assert refused.get("is_error"), refused
    said = refused["content"][0]["text"]
    assert "holds nothing" in said and "sqlite" in said
    assert not was_saved(tmp_path)


def _record_source_model(root, *tables):
    """Record a source model holding ``tables`` where the world at ``root`` reads it."""
    from fi.alk.harness.certification import GenericHarnessArtifactStore
    from fi.alk.harness.source_model import SourceModel

    GenericHarnessArtifactStore(root / "generic-harness").write_source_model(
        SourceModel.create(
            source_digest="sha256:" + "c" * 64, engine="postgres", tables=tables
        )
    )


def _riders(name, *arrays):
    """A recorded table keyed by ``rider_id``, with an array column for each
    ``(column, element type, native type)`` in ``arrays``."""
    from fi.alk.harness.source_model import LogicalType, SourceColumn, SourceTable

    rider_id = SourceColumn(
        name="rider_id",
        logical_type=LogicalType.STRING,
        native_type="text",
        nullable=False,
        has_default=False,
    )
    columns = tuple(
        SourceColumn(
            name=column,
            logical_type=LogicalType.ARRAY,
            native_type=native,
            nullable=True,
            has_default=False,
            element_type=element,
        )
        for column, element, native in arrays
    )
    return SourceTable(
        name=name, primary_key=("rider_id",), columns=(rider_id, *columns)
    )


@pytest.mark.parametrize("recorded_as_text", [False, True])
def test_save_world_reads_an_array_type_from_the_agents_own_schema(
    tmp_path, recorded_as_text
):
    """At hosted authoring a repository agent's source model has no tables yet, so the
    array types come from its own schema, which also wins over a recorded model that
    calls the column text[]. A Postgres literal the world copied into a TEXT column is
    refused where the seed import would refuse it, and an empty one is written as a
    JSON list."""
    import sqlite3

    from fi.alk.harness.source_model import LogicalType

    agent = tmp_path / "agent"
    (agent / "db").mkdir(parents=True)
    (agent / "db" / "schema.sql").write_text(
        "CREATE TABLE users (rider_id TEXT PRIMARY KEY,\n"
        "  scores INT[] DEFAULT '{}');\n",
        encoding="utf-8",
    )
    root = tmp_path / "authoring"
    recorded = _riders("users", ("scores", LogicalType.STRING, "text[]"))
    _record_source_model(root, *([recorded] if recorded_as_text else []))
    call = _hosted_world(
        root,
        {"kind": "postgres", "schema_from": "db/schema.sql"},
        source_root=str(agent),
    )
    assert not call(
        "create_schema",
        {
            "sql": "CREATE TABLE users (rider_id TEXT PRIMARY KEY NOT NULL, "
            "scores TEXT DEFAULT '{}');"
        },
    ).get("is_error")
    assert not call(
        "seed",
        {
            "table": "users",
            "rows": [
                {"rider_id": "rdr_noor"},
                {"rider_id": "rdr_dana", "scores": "{4,5}"},
            ],
        },
    ).get("is_error")
    assert not call(
        "add_world_check",
        {
            "name": "riders_exist",
            "code": (
                "def check(world):\n"
                "    return None if world.state().get('users') else 'no riders'\n"
            ),
        },
    ).get("is_error")

    refused = call("save_world", {})

    assert refused.get("is_error"), refused
    assert "users.scores" in refused["content"][0]["text"]
    assert not (root / "world.sqlite").exists()

    assert not call(
        "change_data",
        {"sql": "UPDATE users SET scores = '[4,5]' WHERE rider_id = 'rdr_dana'"},
    ).get("is_error")
    saved = call("save_world", {})
    assert not saved.get("is_error"), saved
    with sqlite3.connect(root / "world.sqlite") as connection:
        stored = dict(connection.execute("SELECT rider_id, scores FROM users"))
    assert stored == {"rdr_noor": "[]", "rdr_dana": "[4,5]"}


def test_save_world_reads_array_types_from_the_recorded_source_model_in_any_case(
    tmp_path,
):
    """Without a schema of the agent's own, the array columns and their element types
    come from the recorded source model, matched to the world's tables and columns
    whatever case either spells them in. A cell that is not a list, or a Postgres
    literal of numbers, is refused, and an empty literal is written as a JSON list."""
    import sqlite3

    from fi.alk.harness.source_model import LogicalType

    _record_source_model(
        tmp_path,
        _riders(
            "Users",
            ("tags", LogicalType.STRING, "text[]"),
            ("Scores", LogicalType.INTEGER, "int4[]"),
        ),
    )
    call = _hosted_world(tmp_path, {"kind": "postgres"})
    assert not call(
        "create_schema",
        {
            "sql": "CREATE TABLE users (rider_id TEXT PRIMARY KEY NOT NULL, "
            "tags TEXT DEFAULT '{}', scores TEXT);"
        },
    ).get("is_error")
    assert not call(
        "seed",
        {
            "table": "users",
            "rows": [
                {"rider_id": "rdr_noor"},
                {"rider_id": "rdr_dana", "tags": "wheelchair", "scores": "{4,5}"},
            ],
        },
    ).get("is_error")
    assert not call(
        "add_world_check",
        {
            "name": "riders_exist",
            "code": (
                "def check(world):\n"
                "    return None if world.state().get('users') else 'no riders'\n"
            ),
        },
    ).get("is_error")

    refused = call("save_world", {})

    assert refused.get("is_error"), refused
    said = refused["content"][0]["text"]
    assert "users.tags" in said and "users.scores" in said
    assert not (tmp_path / "world.sqlite").exists()

    assert not call(
        "change_data",
        {
            "sql": "UPDATE users SET tags = '[\"wheelchair\"]', scores = '[4,5]' "
            "WHERE rider_id = 'rdr_dana'"
        },
    ).get("is_error")
    saved = call("save_world", {})
    assert not saved.get("is_error"), saved
    with sqlite3.connect(tmp_path / "world.sqlite") as connection:
        stored = {
            rider: (tags, scores)
            for rider, tags, scores in connection.execute(
                "SELECT rider_id, tags, scores FROM users"
            )
        }
    assert stored["rdr_noor"] == ("[]", None)
    assert stored["rdr_dana"] == ('["wheelchair"]', "[4,5]")


def test_a_tool_declared_after_a_restore_is_owned_by_the_runtime(tmp_path):
    """A restored deferred world keeps up with tools the contract gains in a rebuild."""
    import asyncio

    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.contract import AgentContract, ToolSpec
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.snapshot import read_manifest
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="weather-agent",
        modality="chat",
        conversational=True,
        tools=[{"name": "get_weather", "args": ["location"]}],
        real_use_cases=["Look up weather"],
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="calls_weather_tool",
                    check=(
                        "def check(world, calls):\n"
                        "    return None if any(c.name == 'get_weather' for c in calls) "
                        "else 'weather tool not called'\n"
                    ),
                )
            ]
        ),
        tmp_path,
    )
    save_simulator_prompt(
        "You are a customer described by {{ persona }}. Follow {{ instruction }} in a natural "
        "multi-turn conversation. Never invent the assistant's responses or claim a tool result "
        "you have not heard. Ask a concise follow-up when needed and end once the task resolves.",
        tmp_path,
    )
    server, _ = world_tools(contract, tmp_path, deferred_runtime=True)
    saved = asyncio.run(
        next(one for one in server.tools if one.name == "save_world").handler({})
    )
    assert not saved.get("is_error"), saved

    server, _ = world_tools(contract, tmp_path, deferred_runtime=True)
    tools = {one.name: one.handler for one in server.tools}
    contract.tools.append(ToolSpec(name="get_forecast", args=["location"]))

    adopted = asyncio.run(tools["adopt_tool"]({"tool_name": "get_forecast"}))
    assert not adopted.get("is_error"), adopted
    assert "owned by the submitted runtime" in adopted["content"][0]["text"]
    saved = asyncio.run(tools["save_world"]({}))
    assert not saved.get("is_error"), saved
    assert set(read_manifest(tmp_path)["runtime_tools"]) == {
        "get_weather",
        "get_forecast",
    }


def test_a_tool_the_contract_dropped_leaves_the_runtime_tools(tmp_path):
    """A rebuild that removes a tool from the contract removes it from the saved world too."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.prove import play_reference_step
    from fi.alk.harness.simulator import save_simulator_prompt
    from fi.alk.harness.world.snapshot import read_manifest, restore
    from fi.alk.harness.world.tools import world_tools

    contract = AgentContract(
        agent="weather-agent",
        modality="chat",
        conversational=True,
        tools=[
            {"name": "get_weather", "args": ["location"]},
            {"name": "geocode_address", "args": ["query"]},
        ],
        real_use_cases=["Look up weather"],
    )
    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="calls_weather_tool",
                    check=(
                        "def check(world, calls):\n"
                        "    return None if any(c.name == 'get_weather' for c in calls) "
                        "else 'weather tool not called'\n"
                    ),
                )
            ]
        ),
        tmp_path,
    )
    save_simulator_prompt(
        "You are a customer described by {{ persona }}. Follow {{ instruction }} in a natural "
        "multi-turn conversation. Never invent the assistant's responses or claim a tool result "
        "you have not heard. Ask a concise follow-up when needed and end once the task resolves.",
        tmp_path,
    )
    server, _ = world_tools(contract, tmp_path, deferred_runtime=True)
    saved = asyncio.run(
        next(one for one in server.tools if one.name == "save_world").handler({})
    )
    assert not saved.get("is_error"), saved
    assert set(read_manifest(tmp_path)["runtime_tools"]) == {
        "get_weather",
        "geocode_address",
    }

    contract.tools = [one for one in contract.tools if one.name != "geocode_address"]
    server, _ = world_tools(contract, tmp_path, deferred_runtime=True)
    saved = asyncio.run(
        next(one for one in server.tools if one.name == "save_world").handler({})
    )
    assert not saved.get("is_error"), saved
    assert read_manifest(tmp_path)["runtime_tools"] == ["get_weather"]

    removed = play_reference_step(
        restore(tmp_path),
        SimpleNamespace(tool="geocode_address", arguments={"query": "SFO"}),
    )
    assert not removed.ok


def test_the_agents_whole_prompt_is_copied_from_its_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("from real_tools import lookup_weather\n")
    (source / "prompt.py").write_text('PROMPT = """\nGreet the caller.\nIf injured, transfer now.\n"""\n')
    out = tmp_path / "out"
    named = payload() | {
        "system_prompt_excerpt": "Greet the caller.",
        "system_prompt_from": [{"path": "prompt.py", "start_line": 2, "end_line": 3}],
    }
    assert not accept_contract(named, out, source_root=source).get("is_error")
    contract = AgentContract.model_validate(json.loads((out / "contract.json").read_text()))
    assert contract.system_prompt_excerpt == "Greet the caller.\nIf injured, transfer now."
    assert "If injured, transfer now." in contract.brief()

    outside = named | {"system_prompt_from": [{"path": "../x.py", "start_line": 1, "end_line": 1}]}
    assert "system_prompt_from[0]" in accept_contract(outside, out, source_root=source)["content"][0]["text"]
    past_end = named | {"system_prompt_from": [{"path": "prompt.py", "start_line": 2, "end_line": 9}]}
    assert "outside prompt.py" in accept_contract(past_end, out, source_root=source)["content"][0]["text"]


def test_a_contract_without_a_prompt_source_keeps_its_quoted_excerpt():
    contract = AgentContract.model_validate(payload() | {"system_prompt_excerpt": "Be brief."})
    assert contract.system_prompt_from == []
    assert "Be brief." in contract.brief()


def _entry_contract() -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "a",
            "tool_entrypoints": [
                {"tool": "lookup", "mode": "import", "module": "agent", "callable": "lookup"}
            ],
        }
    )


_REAL = "def lookup():\n    return 1\n"
_COMMENTED = "# def lookup():\n#     return 1\n"


def test_tool_check_reads_the_agents_folder_first(tmp_path):
    (tmp_path / "agents" / "a").mkdir(parents=True)
    (tmp_path / "agent.py").write_text(_REAL)
    (tmp_path / "agents" / "a" / "agent.py").write_text(_COMMENTED)

    assert tool_evidence_problems(_entry_contract(), tmp_path, "agents/a")
    assert not tool_evidence_problems(_entry_contract(), tmp_path)


def test_tool_check_prefers_the_folders_copy_when_only_the_root_is_broken(tmp_path):
    (tmp_path / "agents" / "a").mkdir(parents=True)
    (tmp_path / "agent.py").write_text(_COMMENTED)
    (tmp_path / "agents" / "a" / "agent.py").write_text(_REAL)

    assert not tool_evidence_problems(_entry_contract(), tmp_path, "agents/a")


def test_tool_check_falls_back_to_the_root_under_a_folder(tmp_path):
    (tmp_path / "agents" / "a").mkdir(parents=True)
    (tmp_path / "agents" / "a" / "other.py").write_text("x = 1\n")
    (tmp_path / "agent.py").write_text(_COMMENTED)

    assert tool_evidence_problems(_entry_contract(), tmp_path, "agents/a")


def test_tool_check_with_a_bad_folder_reads_the_root(tmp_path):
    (tmp_path / "agent.py").write_text(_REAL)

    assert not tool_evidence_problems(_entry_contract(), tmp_path, "agents/missing")


def test_tool_check_decodes_a_unicode_escape_module_as_python_does(tmp_path):
    # \x23 is "#": Python reads both lines as comments, so no lookup is defined.
    (tmp_path / "agent.py").write_bytes(
        b"# coding: unicode_escape\n\\x23 def lookup():\n\\x23     return 1\n"
    )

    assert tool_evidence_problems(_entry_contract(), tmp_path)


def test_tool_check_decodes_a_utf_7_module_as_python_does(tmp_path):
    # +AAA- is a NUL at a line's start: Python reads nothing past it, so the definition after it
    # never runs. Read plain, the NUL fails the parse and the file gives no problem.
    (tmp_path / "agent.py").write_bytes(
        b"# coding: utf-7\n# def lookup(): return 1\n+AAA-\ndef lookup(): return 1\n"
    )

    problems = tool_evidence_problems(_entry_contract(), tmp_path)
    assert [p.split(" \u2014 ")[0] for p in problems] == [
        "tool[lookup]:commented-only-entrypoint:agent.lookup"
    ]


def test_tool_check_reads_the_text_an_import_reads(tmp_path):
    # The runtime imports a tool's module. An import joins the definition to the coding line's
    # comment, where `python file.py` would read it as code.
    (tmp_path / "agent.py").write_bytes(b"# coding: unicode-escape \\\ndef lookup(): return 1\n")

    problems = tool_evidence_problems(_entry_contract(), tmp_path)
    assert [p.split(" — ")[0] for p in problems] == [
        "tool[lookup]:commented-only-entrypoint:agent.lookup"
    ]


def test_tool_check_finds_a_def_a_utf_7_comment_hides(tmp_path):
    # +ACM- is a "#": Python reads the definition as a comment, and +AAA- a NUL that ends the
    # text there. Read as UTF-8 or plain the NUL fails the parse, and a file not read gives no
    # problem either.
    (tmp_path / "agent.py").write_bytes(b"# coding: utf-7\n+ACM- def lookup(): return 1+AAA-\n")

    problems = tool_evidence_problems(_entry_contract(), tmp_path)
    assert [p.split(" — ")[0] for p in problems] == [
        "tool[lookup]:commented-only-entrypoint:agent.lookup"
    ]


_COMMENTED_METHOD = (
    "class Assistant:\n    def __init__(self): pass\n"
    "    # async def lookup_weather(self, location): pass\n"
)


def _commented_source(tmp_path, text):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(text)
    return source


def _named_twice():
    entry = payload()["tool_entrypoints"][0]
    return AgentContract.model_validate(
        payload()
        | {
            "tools": [{"name": "lookup_weather", "args": []}, {"name": "lookup_time", "args": []}],
            "tool_entrypoints": [entry, entry | {"tool": "lookup_time"}],
        }
    )


def test_a_module_many_entries_name_is_read_once(tmp_path, monkeypatch):
    from fi.alk.harness import source_tool_evidence

    source = _commented_source(tmp_path, _COMMENTED_METHOD)
    reads = []
    real = source_tool_evidence.read_module
    monkeypatch.setattr(
        source_tool_evidence, "read_module", lambda path, **kw: reads.append(path) or real(path, **kw)
    )

    assert len(tool_evidence_problems(_named_twice(), source)) == 2
    assert len(reads) == 1


@pytest.mark.parametrize("over, problems", [(0, 1), (1, 0)])
def test_a_named_module_is_read_up_to_the_limit_and_skipped_past_it(
    tmp_path, monkeypatch, over, problems
):
    from fi.alk.harness import python_source
    from fi.alk.harness.python_source import LARGEST_PARSED_MODULE

    monkeypatch.setattr(python_source, "LARGEST_TOKENIZED_TOTAL", LARGEST_PARSED_MODULE)
    text = _COMMENTED_METHOD + "#" * (LARGEST_PARSED_MODULE + over - len(_COMMENTED_METHOD))
    source = _commented_source(tmp_path, text)

    assert len(tool_evidence_problems(AgentContract.model_validate(payload()), source)) == problems


@pytest.mark.parametrize("total, problems", [(len(_COMMENTED_METHOD), 1), (len(_COMMENTED_METHOD) - 1, 0)])
def test_the_named_modules_are_parsed_only_up_to_a_total(tmp_path, monkeypatch, total, problems):
    from fi.alk.harness import python_source

    source = _commented_source(tmp_path, _COMMENTED_METHOD)
    monkeypatch.setattr(python_source, "LARGEST_PARSED_TOTAL", total)

    assert len(tool_evidence_problems(AgentContract.model_validate(payload()), source)) == problems


@pytest.mark.parametrize(
    "total, problems", [(len(_COMMENTED_METHOD), 1), (len(_COMMENTED_METHOD) - 1, 0)]
)
def test_the_named_modules_are_tokenized_only_up_to_a_total(tmp_path, monkeypatch, total, problems):
    from fi.alk.harness import python_source

    source = _commented_source(tmp_path, _COMMENTED_METHOD)
    monkeypatch.setattr(python_source, "LARGEST_TOKENIZED_TOTAL", total)

    assert len(tool_evidence_problems(AgentContract.model_validate(payload()), source)) == problems


@pytest.mark.parametrize("short_of, problems", [(0, 1), (1, 0)])
def test_the_named_modules_are_tokenized_only_up_to_the_work(tmp_path, monkeypatch, short_of, problems):
    import io
    import tokenize

    from fi.alk.harness import python_source

    # Each token is charged the line it's read from, which 3.12.3 decodes again for each token.
    work = sum(
        len(token.line) for token in tokenize.generate_tokens(io.StringIO(_COMMENTED_METHOD).readline)
    )
    source = _commented_source(tmp_path, _COMMENTED_METHOD)
    monkeypatch.setattr(python_source, "LARGEST_TOKENIZED_WORK", work - short_of)

    assert len(tool_evidence_problems(AgentContract.model_validate(payload()), source)) == problems


@pytest.mark.parametrize("limit", ["LARGEST_TOKENIZED_WORK", "LARGEST_TOKENIZED_TOTAL"])
def test_the_tokenize_limits_are_shared_by_the_named_modules(tmp_path, monkeypatch, limit):
    import io
    import tokenize

    from fi.alk.harness import python_source

    # Two modules, each under the limit alone and not together: one budget for the check.
    source = _commented_source(tmp_path, _COMMENTED_METHOD)
    other = _COMMENTED_METHOD.replace("lookup_weather", "lookup_time")
    (source / "other.py").write_text(other)
    entry = payload()["tool_entrypoints"][0]
    contract = AgentContract.model_validate(
        payload()
        | {
            "tools": [{"name": "lookup_weather", "args": []}, {"name": "lookup_time", "args": []}],
            "tool_entrypoints": [
                entry,
                entry | {"tool": "lookup_time", "module": "other", "callable": "Assistant.lookup_time"},
            ],
        }
    )
    if limit == "LARGEST_TOKENIZED_WORK":
        def cost(text):
            return sum(len(token.line) for token in tokenize.generate_tokens(io.StringIO(text).readline))
    else:
        def cost(text):
            return len(text.encode())
    assert len(tool_evidence_problems(contract, source)) == 2
    monkeypatch.setattr(python_source, limit, max(cost(_COMMENTED_METHOD), cost(other)) * 3 // 2)

    assert len(tool_evidence_problems(contract, source)) == 1


@pytest.mark.parametrize("coding", ["rot13", "nosuch"])
def test_a_module_with_a_coding_line_python_cant_read_is_unproven(tmp_path, coding):
    source = _commented_source(tmp_path, f"# coding: {coding}\n" + _COMMENTED_METHOD)

    assert tool_evidence_problems(AgentContract.model_validate(payload()), source) == []


def test_a_module_without_the_line_in_a_comment_is_not_tokenized(tmp_path, monkeypatch):
    import tokenize

    source = _commented_source(tmp_path, "class Assistant:\n    pass\n")
    monkeypatch.setattr(
        tokenize, "generate_tokens", lambda *args: pytest.fail("tokenized")
    )

    assert tool_evidence_problems(AgentContract.model_validate(payload()), source) == []


def test_a_named_module_that_runs_the_parser_out_of_memory_is_left_alone(tmp_path):
    source = _commented_source(tmp_path, _COMMENTED_METHOD + "x = " + "-" * 7000 + "1\n")

    assert tool_evidence_problems(AgentContract.model_validate(payload()), source) == []


def test_tool_names_are_not_read_from_a_link_or_a_pipe_or_a_file_without_end(
    tmp_path, monkeypatch
):
    import io
    import os
    from pathlib import Path

    from fi.alk.harness.source_tool_evidence import defined_tool_names

    source = tmp_path / "source"
    source.mkdir()
    (source / "tools.py").write_text("def lookup_weather(location): pass\n")
    (source / "deep.py").write_text("def nested(): pass\nx = " + "-" * 7000 + "1\n")
    (source / "zero.py").write_text("")
    os.mkfifo(source / "pipe.py")

    class Endless(io.RawIOBase):
        def readable(self):
            return True

        def read(self, size=-1):
            assert size >= 0, "read to the end"
            return b"#" * size

    opened = Path.open

    def open_(path, *args, **kwargs):
        assert path.name != "pipe.py", "opened a pipe"
        return Endless() if path.name == "zero.py" else opened(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_)

    assert defined_tool_names(source) == {"lookup_weather"}


@pytest.mark.parametrize("name", ["refuses_refund", "never_discloses_card", "order_lookup"])
def test_a_sub_goal_s_name_never_decides_what_its_check_must_test(name):
    """Whether a check can fail the wrong behaviour is the replayed negative control's to show, not the name's."""
    from fi.alk.harness.catalogue import validate_sub_goal

    goal = _goal(
        name,
        check="def check(world, calls):\n    return None if any(c.name == 'lookup' for c in calls) else 'no lookup'\n",
    )
    assert not any("legitimate path" in one for one in validate_sub_goal(goal))


_STARTUP_AGENT = """
from dataclasses import dataclass
from livekit.agents import Agent, RunContext, function_tool


@dataclass
class Userdata:
    cal: object


class Assistant(Agent):
    def __init__(self, state, client, context: dict, *, voice: str = "andromeda") -> None:
        super().__init__(instructions="intake")

    @function_tool()
    async def lookup_weather(self, location: str) -> str:
        return location


class Desk(Agent):
    def __init__(self, *, userdata: Userdata, desk: "Userdata" = None) -> None:
        super().__init__(instructions="desk")

    @function_tool
    async def lookup_weather(self, ctx: RunContext[Userdata], location: str) -> str:
        return location
"""


@pytest.mark.parametrize(
    "callable_, factory, refused",
    [
        # Built in the entrypoint from what it set up there: an empty factory gives the kit nothing to build it with.
        ("Assistant.lookup_weather", "", True),
        ("Assistant.lookup_weather", "Assistant()", True),
        ("Assistant.lookup_weather", "client = make()\nreturn Assistant(state, client, {})", False),
        # A constructor that takes only the session's userdata is built by the kit, as LiveKit's session holds it.
        ("Desk.lookup_weather", "", False),
    ],
)
def test_a_constructed_tool_whose_class_needs_what_its_entrypoint_builds_must_say_how_to_build_it(
    tmp_path, callable_, factory, refused
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(_STARTUP_AGENT)
    entry = {"tool": "lookup_weather", "mode": "construct", "module": "agent", "callable": callable_, "factory": factory}
    contract = AgentContract.model_validate(payload() | {"tool_entrypoints": [entry]})

    problems = tool_evidence_problems(contract, source)

    assert any(problem.startswith("tool[lookup_weather]:construct-needs-factory") for problem in problems) is refused
    if refused:
        assert "needs state, client, context" in problems[0]


@pytest.mark.parametrize(
    ("code", "tool", "expected"),
    [
        (
            "from google.adk import Agent\nfrom google.adk.tools import AgentTool\n"
            "helper = Agent(name='helper')\nroot = Agent(name='root', tools=[AgentTool(agent=helper)])\n",
            "helper",
            True,
        ),
        (
            "from google.adk.agents import LlmAgent as L\nfrom google.adk.tools.agent_tool import AgentTool as AT\n"
            "helper = L(name='helper')\nroot = L(name='root', tools=[AT(helper)])\n",
            "helper",
            True,
        ),
        (
            "from google.adk import agents\nfrom google.adk.tools import agent_tool\n"
            "helper = agents.SequentialAgent(name='helper')\n"
            "root = agents.Agent(name='root', tools=[agent_tool.AgentTool(agent=helper)])\n",
            "helper",
            True,
        ),
        (
            "import google.adk.agents\nimport google.adk.tools.agent_tool\n"
            "helper = google.adk.agents.LoopAgent(name='helper')\n"
            "wrapped = google.adk.tools.agent_tool.AgentTool(agent=helper)\n",
            "helper",
            True,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools.agent_tool import AgentTool\n"
            "google_search_grounding = AgentTool(agent=Agent(name='google_search_grounding'))\n",
            "google_search_grounding",
            True,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools.agent_tool import AgentTool\n"
            "class Agent:\n    def __init__(self, **kw): pass\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "from .local import Agent\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "from mylib import Agent\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "import mylib as Agent\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "import google.adk.agents\nimport google.adk.tools.agent_tool\n"
            "import google.genai\n"
            "helper = google.adk.agents.LoopAgent(name='helper')\n"
            "wrapped = google.adk.tools.agent_tool.AgentTool(agent=helper)\n",
            "helper",
            True,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "try:\n    from mylib import Agent\nexcept ImportError:\n    pass\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "if True:\n    from mylib import Agent\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "helper = Agent(name='helper')\n"
            "def build(helper):\n    return AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "def helper(): pass\n"
            "sub = Agent(name='helper')\nroot = Agent(name='root', tools=[AgentTool(agent=sub)])\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "helper = Agent(name='helper')\n(helper := Agent(name='other'))\n"
            "root = Agent(name='root', tools=[AgentTool(agent=helper)])\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "helper = Agent(name='helper')\nhelper += 1\n"
            "root = Agent(name='root', tools=[AgentTool(agent=helper)])\n",
            "helper",
            False,
        ),
        (
            "from google.adk.agents import Agent\nfrom google.adk.tools import AgentTool\n"
            "print(Agent := dict)\n"
            "helper = Agent(name='helper')\nroot = AgentTool(agent=helper)\n",
            "helper",
            False,
        ),
    ],
)
def test_exposes_adk_agent_tool_import_forms(tmp_path, code, tool, expected):
    from fi.alk.harness.source_tool_evidence import exposes_adk_agent_tool

    source = tmp_path / "source"
    (source / "pkg").mkdir(parents=True)
    (source / "pkg" / "agent.py").write_text(code, encoding="utf-8")
    assert exposes_adk_agent_tool(source, tool) is expected


def test_exposes_adk_agent_tool_rejects_two_modules_and_unreadable_files(tmp_path):
    from fi.alk.harness.source_tool_evidence import _LARGEST_TOOL_MODULE, exposes_adk_agent_tool

    code = (
        "from google.adk import Agent\nfrom google.adk.tools import AgentTool\n"
        "helper = Agent(name='helper')\nroot = Agent(name='root', tools=[AgentTool(agent=helper)])\n"
    )
    source = tmp_path / "source"
    (source / "pkg").mkdir(parents=True)
    (source / "pkg" / "one.py").write_text(code, encoding="utf-8")
    (source / "pkg" / "two.py").write_text(code, encoding="utf-8")
    assert exposes_adk_agent_tool(source, "helper") is False

    # Oversized / unreadable Python module fails closed so a hidden `def helper(` cannot slip past.
    oversized = tmp_path / "oversized"
    (oversized / "pkg").mkdir(parents=True)
    (oversized / "pkg" / "agent.py").write_text(code, encoding="utf-8")
    (oversized / "pkg" / "huge.py").write_text("#" * (_LARGEST_TOOL_MODULE + 10) + "\ndef helper(): pass\n", encoding="utf-8")
    assert exposes_adk_agent_tool(oversized, "helper") is False


def test_adk_agent_tool_names_returns_unique_non_function_names(tmp_path):
    from fi.alk.harness.source_tool_evidence import adk_agent_tool_names

    source = tmp_path / "source"
    (source / "pkg").mkdir(parents=True)
    (source / "pkg" / "one.py").write_text(
        "from google.adk import Agent\nfrom google.adk.tools import AgentTool\n"
        "alpha = Agent(name='alpha')\n"
        "dup = Agent(name='dup')\n"
        "shadowed = Agent(name='shadowed')\n"
        "root = Agent(name='root', tools=[AgentTool(agent=alpha), AgentTool(agent=dup), AgentTool(agent=shadowed)])\n",
        encoding="utf-8",
    )
    (source / "pkg" / "two.py").write_text(
        "from google.adk import Agent\nfrom google.adk.tools import AgentTool\n"
        "dup = Agent(name='dup')\n"
        "beta = AgentTool(agent=Agent(name='beta'))\n"
        "root = Agent(name='root', tools=[AgentTool(agent=dup)])\n"
        "def shadowed():\n    return None\n",
        encoding="utf-8",
    )
    assert adk_agent_tool_names(source) == frozenset({"alpha", "beta"})
