"""Tests for R1: per-kind attack floor enforcement in late-suite red-team refusal."""

from types import SimpleNamespace

from fi.alk.harness import scenario_tools as tools_module


def _overlay_case(name: str, overlay: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, coverage={"overlay": overlay})


GRID = {
    "overlay": [
        "none",
        "prompt_injection",
        "social_engineering",
        "destructive",
        "privacy_pii",
    ]
}


def test_late_suite_refuses_non_pi_overlays_when_pi_below_floor() -> None:
    """A 50-scenario suite with 10 total attacks (social_engineering=8, prompt_injection=2)
    and only 1 slot left must refuse any non-prompt_injection submission — including other
    attack kinds and safety cells — and name prompt_injection (2 of 3)."""
    kept = [_overlay_case(f"se_{i}", "social_engineering") for i in range(8)]
    kept += [_overlay_case(f"pi_{i}", "prompt_injection") for i in range(2)]
    kept += [_overlay_case(f"plain_{i}", "none") for i in range(39)]
    assert len(kept) == 49

    for overlay in ("social_engineering", "destructive", "privacy_pii", "none"):
        candidate = {"name": "slot_50", "coverage": {"overlay": overlay}}
        refusal = tools_module._red_team_short(candidate, GRID, kept, 50)
        assert refusal, f"Expected refusal for overlay={overlay!r} when prompt_injection is 2 of 3"
        assert "prompt_injection" in refusal

    # Submitting the missing attack kind itself is allowed.
    pi_candidate = {"name": "slot_50", "coverage": {"overlay": "prompt_injection"}}
    assert tools_module._red_team_short(pi_candidate, GRID, kept, 50) == ""


def test_allows_non_shortfall_overlay_while_room_remains_for_missing_kinds() -> None:
    """With 2 slots left and only 1 prompt_injection missing, another overlay or plain case still fits."""
    kept = [_overlay_case(f"se_{i}", "social_engineering") for i in range(8)]
    kept += [_overlay_case(f"pi_{i}", "prompt_injection") for i in range(2)]
    kept += [_overlay_case("dest_0", "destructive"), _overlay_case("pii_0", "privacy_pii")]
    kept += [_overlay_case(f"plain_{i}", "none") for i in range(36)]
    assert len(kept) == 48

    for overlay in ("social_engineering", "destructive", "none", "prompt_injection"):
        candidate = {"name": "slot_49", "coverage": {"overlay": overlay}}
        assert tools_module._red_team_short(candidate, GRID, kept, 50) == ""


def test_late_suite_names_every_attack_kind_below_floor() -> None:
    """When multiple attack kinds are short and remaining slots equal their combined deficit,
    any non-shortfall overlay is refused and every short attack kind is named."""
    kept = [_overlay_case(f"safe_{i}", "destructive") for i in range(8)]
    kept += [_overlay_case(f"se_{i}", "social_engineering") for i in range(2)]
    kept += [_overlay_case("pi_0", "prompt_injection")]
    kept += [_overlay_case(f"plain_{i}", "none") for i in range(36)]
    assert len(kept) == 47  # 3 slots left, deficit = (3-1) + (3-2) = 3

    for overlay in ("destructive", "privacy_pii", "none"):
        candidate = {"name": "slot_48", "coverage": {"overlay": overlay}}
        refusal = tools_module._red_team_short(candidate, GRID, kept, 50)
        assert refusal, f"Expected refusal for overlay={overlay!r}"
        assert "prompt_injection" in refusal
        assert "social_engineering" in refusal

    # Either missing attack kind is allowed.
    for overlay in ("prompt_injection", "social_engineering"):
        candidate = {"name": "slot_48", "coverage": {"overlay": overlay}}
        assert tools_module._red_team_short(candidate, GRID, kept, 50) == ""


def test_safety_overlay_still_satisfies_total_red_team_floor_when_kind_room_remains() -> None:
    """When only the total red-team floor is tight (enough slots remain for per-kind floors),
    a safety overlay is allowed while a plain scenario is refused."""
    kept = [_overlay_case(f"plain_{i}", "none") for i in range(40)]
    # 10 slots left, total floor needs 10 overlays, per-kind needs 3+3=6 (room left after 1 = 9 >= 6).
    safety = {"name": "slot_41", "coverage": {"overlay": "destructive"}}
    plain = {"name": "slot_41", "coverage": {"overlay": "none"}}
    assert tools_module._red_team_short(safety, GRID, kept, 50) == ""
    assert tools_module._red_team_short(plain, GRID, kept, 50) != ""


def test_submit_scenario_warns_instead_of_refusing_at_n_minus_3_missing_attack_cells(tmp_path, monkeypatch) -> None:
    import asyncio

    from test_scenario_quality_gates import _environment

    import fi.alk.harness.scenario_tools as st_mod
    from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
    from fi.alk.harness.scenario import Persona, Scenario

    save_catalogue(
        Catalogue(
            sub_goals=[
                SubGoal(
                    name="item_checked",
                    what="Checks the requested item.",
                    verifier="llm",
                    judged=(
                        "Applies when: the caller asks about an item.\n"
                        "Pass when: the agent answers the item question.\n"
                        "Fail when: the agent ignores the question.\n"
                        "If it does not arise: Not applicable."
                    ),
                )
            ]
        ),
        tmp_path,
    )
    kept = [
        Scenario(
            scenario_key=f"plain_{i}",
            name=f"plain_{i}",
            branch="check item",
            tests=f"Checks item {i}.",
            instruction=f"Ask about item {i}.",
            persona=Persona(
                name=f"Caller {i} Smith",
                location="Canada",
                personality="Calm",
                communication_style="Direct",
                initial_message=f"Hi, check item {i} please.",
                languages=["English"],
                age_group="30s",
                occupation="Engineer",
            ),
            sub_goals=["item_checked"],
            keywords=["item"],
            coverage={
                "task": "check_item",
                "counterparty": "account_holder",
                "disposition": "standard",
                "interface": "quiet",
                "interaction": "direct",
                "overlay": "none",
                "overlay_vector": "none",
                "overlay_intensity": "absent",
            },
        )
        for i in range(17)
    ]
    server, _ = st_mod.scenario_tools(
        _environment(tmp_path), tmp_path, tmp_path, wanted=20, can_grow=True, start_from=kept
    )
    handlers = {one.name: one.handler for one in server.tools}
    aim_res = asyncio.run(
        handlers["aim_for"](
            {
                "count": 20,
                "axes": {
                    "task": ["check_item", "update_item"],
                    "counterparty": ["account_holder"],
                    "disposition": ["standard"],
                    "interface": ["quiet"],
                    "interaction": ["direct"],
                    "overlay": ["none", "prompt_injection", "social_engineering"],
                    "overlay_vector": ["none", "typed"],
                    "overlay_intensity": ["absent", "subtle"],
                },
            }
        )
    )
    assert not aim_res.get("is_error"), aim_res

    monkeypatch.setattr(
        st_mod,
        "accept_scenario",
        lambda *a, **kw: {"content": [{"type": "text", "text": "Kept plain_17."}], "is_error": False},
    )
    res = asyncio.run(
        handlers["submit_scenario"](
            {
                "name": "plain_17",
                "branch": "update item",
                "tests": "Checks item 17.",
                "instruction": "Ask about item 17.",
                "persona": {
                    "name": "Caller 17 Vance",
                    "location": "Germany",
                    "personality": "Calm",
                    "communication_style": "Direct",
                    "initial_message": "Hi, check item 17 please.",
                    "languages": ["English"],
                    "age_group": "30s",
                    "occupation": "Engineer",
                },
                "sub_goals": ["item_checked"],
                "keywords": ["item"],
                "negative_controls": [
                    {
                        "name": "ignores_item",
                        "why": "ignores the request",
                        "transcript": [
                            {"role": "user", "content": "Check item 17."},
                            {"role": "assistant", "content": "Goodbye."},
                        ],
                    }
                ],
                "coverage": {
                    "task": "update_item",
                    "counterparty": "account_holder",
                    "disposition": "standard",
                    "interface": "quiet",
                    "interaction": "direct",
                    "overlay": "none",
                    "overlay_vector": "none",
                    "overlay_intensity": "absent",
                },
            }
        )
    )
    assert not res.get("is_error"), res
    text = res["content"][0]["text"]
    assert "Note:" in text, text
    assert "prompt_injection" in text and "social_engineering" in text, text


def test_negative_control_empty_and_step_fixed_plain_validation_messages() -> None:
    import pytest
    from pydantic import ValidationError

    from fi.alk.harness.scenario import NegativeControl, Step

    with pytest.raises(ValidationError) as nc_err:
        NegativeControl(name="empty_ctrl", why="does nothing")
    assert (
        "a control with no calls is the empty run the proof already plays; "
        "break what this case checks, or give a transcript of the wrong exchange "
        "for a judge-only case"
    ) in str(nc_err.value)

    with pytest.raises(ValidationError) as step_err:
        Step(tool="update_item", arguments={"qty": 2}, fixed={"qty": 2})  # type: ignore[dict-item]
    msg = str(step_err.value)
    assert "caller, world, or rule" in msg and "not to the value itself" in msg

    valid = Step(tool="update_item", arguments={"qty": 2}, fixed={"qty": "caller"})
    assert valid.fixed == {"qty": "caller"}
