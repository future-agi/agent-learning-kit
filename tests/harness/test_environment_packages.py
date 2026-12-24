"""The Wave A vertical packages: each is named after its vertical, carries its workbook cases
under their IDs, documents them in its README's coverage map, and still seals."""

from __future__ import annotations

import json
import re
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


_CLOCK_WRITE = re.compile(r"""["']clock["']|\b(?:update|into|from)\s+clock\b""", re.IGNORECASE)


def test_no_scenario_setup_moves_the_world_clock() -> None:
    """The trainer adapter reads an environment's agent brief, with the world's date, once per environment
    (`trl.environment_factory`), while the sandbox serves it per episode. The two agree only while every task of
    an environment starts on the same clock, so a scenario setup that writes the `clock` table fails here."""
    assert _CLOCK_WRITE.search('world.put("clock", {"now": "2027-01-01T00:00:00Z"})')
    assert _CLOCK_WRITE.search("world.store.apply(\"UPDATE clock SET now = '2027-01-01T00:00:00Z'\")")
    assert not _CLOCK_WRITE.search("# on 1 November the clocks go back; 'clock_in' rows")
    root = Path(environments.__file__).parent
    setups = sorted(root.glob("*/suite/scenarios/*/setup.py"))
    assert len(setups) > 1000
    moved = [str(one.relative_to(root)) for one in setups if _CLOCK_WRITE.search(one.read_text(encoding="utf-8"))]
    assert moved == []
