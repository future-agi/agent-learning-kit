"""The Wave A vertical packages: each is named after its vertical, carries its workbook cases
under their IDs, documents them in its README's coverage map, and still seals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk import environments
from fi.alk.environments import designed

ROOT = Path(environments.__file__).parent
# Package -> phase-1 workbook entry whose five acceptance cases it must carry.
VERTICALS = {
    "banking": "v01",
    "clinic_scheduling": "v02",
    "internal_knowledge": "v11",
    "service_scheduling": "v12",
    "sales_intake": "v17",
    "hr": "v13",
    "retail": "v15",
    "saas_subscriptions": "v16",
    "internal_it": "v20",
    "telecommunications": "v03",
    "utilities": "v04",
    "insurance": "v05",
    "automotive_services": "v08",
    "hospitality": "v07",
    "property_management": "v09",
    "logistics_delivery": "v14",
    "finance_operations": "v18",
    "procurement": "v19",
    "travel_aviation": "v06",
    "education_administration": "v10",
}


@pytest.mark.parametrize("package", sorted(VERTICALS))
def test_vertical_package_is_documented(package: str) -> None:
    here = ROOT / package
    spec = json.loads((here / "environment.json").read_text(encoding="utf-8"))
    assert spec["name"] == package
    assert (here / "sample_agent.md").read_text(encoding="utf-8").strip()
    readme = (here / "README.md").read_text(encoding="utf-8")
    entry = VERTICALS[package]
    for case in range(1, 6):
        prefix = f"{entry}_s{case:02d}_"
        folders = [
            path.name
            for path in (here / "suite" / "scenarios").iterdir()
            if path.name.startswith(prefix)
        ]
        assert len(folders) == 1, (package, prefix, folders)
        scenario = json.loads(
            (here / "suite" / "scenarios" / folders[0] / "scenario.json").read_text(
                encoding="utf-8"
            )
        )
        assert scenario["name"] == folders[0]
        assert scenario["scenario_key"] == folders[0].replace("_", "-")
        assert f"`{folders[0]}`" in readme, (package, folders[0])


def test_inventory_lists_every_package() -> None:
    inventory = (ROOT / "README.md").read_text(encoding="utf-8")
    packages = sorted(
        path.name for path in ROOT.iterdir() if (path / "environment.json").is_file()
    )
    assert packages, "no designed packages"
    for package in packages + ["appointment_booking"]:
        assert f"`{package}`" in inventory, package


@pytest.mark.parametrize("package", sorted(set(VERTICALS) - {"banking"}))
def test_every_policy_parameter_is_read_by_a_handler(package: str) -> None:
    """A parameter nothing reads is a setting that changes nothing."""
    rules = json.loads((ROOT / package / "policy.json").read_text(encoding="utf-8"))["rules"]
    handlers = "".join(path.read_text(encoding="utf-8") for path in (ROOT / package / "handlers").glob("*.py"))
    unread = [name for rule in rules for name in rule.get("parameters", {}) if name not in handlers]
    assert not unread, unread


def test_renamed_scenarios_seal(tmp_path: Path) -> None:
    here = ROOT / "saas_subscriptions"
    environment = designed.build_environment(here, tmp_path / "environment")
    suite = designed.build_suite(here, tmp_path / "suite", tmp_path / "environment")
    assert environment.startswith("sha256:") and suite.startswith("sha256:")
    sealed = json.loads((tmp_path / "suite" / "suite.json").read_text(encoding="utf-8"))
    keys = {entry["key"] for entry in sealed["scenarios"]}
    assert {f"v16-s{case:02d}" for case in range(1, 6)} <= {key[:7] for key in keys}


def test_no_scenario_setup_moves_the_world_clock() -> None:
    """The trainer adapter reads an environment's agent brief, with the world's date, once per environment
    (`trl.environment_factory`), while the sandbox serves it per episode. The two agree only while every task of
    an environment starts on the same clock, so each packaged scenario's setup is played on a fresh world, built
    with the environment's handlers and tools as the seal builds it, and the `clock` table is compared with the
    base world's."""
    from fi.alk.harness.folder import _run
    from fi.alk.harness.releases import world_tool_specs
    from fi.alk.harness.world.runtime import GeneratedWorld

    parts: dict[Path, tuple[str, dict[str, str], list[dict]]] = {}

    def fresh(here: Path) -> GeneratedWorld:
        if here not in parts:  # read once per environment, the worlds are made per scenario
            handlers = {one.stem: one.read_text(encoding="utf-8") for one in sorted((here / "handlers").glob("*.py"))}
            parts[here] = ((here / "world.sql").read_text(encoding="utf-8"), handlers, world_tool_specs(here))
        sql, handlers, tools = parts[here]
        world = GeneratedWorld(":memory:", kind="sqlite")
        world.store.apply(sql)
        world.handlers = dict(handlers)
        world.tools = [dict(one) for one in tools]
        return world

    def clock_after(here: Path, setup: str, name: str) -> list[dict] | None:
        """The world's clock rows after this setup; None for a world that keeps no clock."""
        world = fresh(here)
        try:
            if not world.store.query("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'clock'"):
                return None
            done = _run(setup, name, "setup", world)
            assert done.ok, f"{name}: {done.said}"
            return world.store.query("SELECT * FROM clock ORDER BY 1")
        finally:
            world.close()

    played, clocked, moved = 0, 0, []
    for here in sorted(one for one in ROOT.iterdir() if (one / "world.sql").is_file() and (one / "tools.json").is_file()):
        base = clock_after(here, "def setup(world):\n    pass\n", f"{here.name}/base")
        if base is None:
            continue  # no clock, no date to serve
        clocked += 1
        if here.name == "retail":
            # A setup's tool calls reach the handlers here, as in a sealed world; a world with no handlers refuses them.
            probe = fresh(here)
            assert "no such tool" not in str(probe.call("get_product", {}).error)
            probe.close()
            # The check sees a setup that does move the clock, also one that only adds a second row to it.
            later = 'def setup(world):\n    world.put("clock", {"now": "2027-01-02T03:04:05Z"})\n'
            assert clock_after(here, later, "retail/moved") != base
        for setup in sorted(here.glob("suite/scenarios/*/setup.py")):
            played += 1
            if clock_after(here, setup.read_text(encoding="utf-8"), str(setup.relative_to(ROOT))) != base:
                moved.append(str(setup.relative_to(ROOT)))
    assert played > 2000 and clocked >= 20
    assert moved == []
