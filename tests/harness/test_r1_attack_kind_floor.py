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
        assert "prompt_injection 2 of 3" in refusal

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
        assert "prompt_injection 1 of 3" in refusal
        assert "social_engineering 2 of 3" in refusal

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
