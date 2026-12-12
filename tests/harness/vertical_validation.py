"""Shared pieces of the Wave B vertical validation tests: build a vertical once, grade a scenario's
deterministic checks after any steps (the reference by default), and shape wrong runs from the
reference (a value swapped, a step dropped, a call added)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import NamedTuple

from fi.alk import environments
from fi.alk.environments import designed
from fi.alk.harness.catalogue import load_catalogue
from fi.alk.harness.checks import reference_of, run_check, run_world_check
from fi.alk.harness.folder import read_folder
from fi.alk.harness.prove import run_steps
from fi.alk.harness.releases import WORLD
from fi.alk.harness.scenario import Step
from fi.alk.harness.world.snapshot import restore

ROOT = Path(environments.__file__).parent
# A wrong run's check named by its role: the reference-match goal of the scenario's own job (each
# job has one, so a score says which kind of request failed).
HANDLED = "<the scenario's job goal>"


class Vertical:
    def __init__(self, package: str, root: Path) -> None:
        self.here = ROOT / package
        self.suite = self.here / "suite"
        self.root = root
        designed.build_environment(self.here, root / "environment")
        shutil.copytree(root / "environment" / WORLD, root / WORLD)

    @property
    def world_root(self) -> Path:
        return self.root / WORLD

    def scenarios(self) -> list[str]:
        return sorted(
            p.name for p in (self.suite / "scenarios").iterdir() if p.is_dir()
        )

    def scenario(self, key: str):
        found = read_folder(self.suite, key)
        assert found is not None, key
        return found

    def grade(self, key: str, steps=None) -> dict[str, str | None]:
        """Every deterministic check of `key` after `steps` (the reference solution by default)."""
        scenario = self.scenario(key)
        world, calls, _refused, _ = run_steps(
            scenario, self.world_root, with_solution=True, steps=steps
        )
        try:
            catalogue = load_catalogue(self.suite)
            reference = reference_of(scenario.solution)
            return {
                name: run_check(
                    goal.check, world, calls, name=name, reference=reference
                ).said
                or None
                for name in scenario.sub_goals
                if (goal := catalogue.named(name)) is not None and goal.deterministic()
            }
        finally:
            world.close()

    def played(self, key: str) -> "Played":
        """`key`'s reference played once and kept for the module: what each check said, the steps the
        world refused and the world checks that failed afterwards. The tests that only read the
        reference's outcome share this one run instead of setting the world up again each."""
        cache = self.__dict__.setdefault("_played", {})
        if key not in cache:
            scenario = self.scenario(key)
            world, calls, refused, _ = run_steps(
                scenario, self.world_root, with_solution=True
            )
            try:
                catalogue = load_catalogue(self.suite)
                reference = reference_of(scenario.solution)
                said = {
                    name: run_check(
                        goal.check, world, calls, name=name, reference=reference
                    ).said
                    or None
                    for name in scenario.sub_goals
                    if (goal := catalogue.named(name)) is not None
                    and goal.deterministic()
                }
                cache[key] = Played(said, refused, self.failed_world_checks(world))
            finally:
                world.close()
        return cache[key]

    def failed_world_checks(self, world) -> dict[str, str]:
        """The environment's world checks that fail on `world`, by name."""
        spec = json.loads((self.here / "environment.json").read_text(encoding="utf-8"))
        return {
            name: outcome.said
            for name, source in spec["world_checks"].items()
            if not (outcome := run_world_check(source, world, name=name)).held
        }

    def handled(self, key: str) -> str:
        """The reference-match goal of `key`'s job (the one sub-goal named `*_handled`)."""
        names = [g for g in self.scenario(key).sub_goals if g.endswith("_handled")]
        assert len(names) == 1, (key, names)
        return names[0]

    def data_quality(self) -> dict:
        """The suite's data quality, measured the way the ready worlds on dev are compared: how varied
        the simulated customers are, whether every scenario has a coverage coordinate, how large the
        goal catalogue is and how much of the suite its most common reference-match goal covers."""
        docs = [
            json.loads(
                (self.suite / "scenarios" / n / "scenario.json").read_text(
                    encoding="utf-8"
                )
            )
            for n in self.scenarios()
        ]
        uses: dict[str, int] = {}
        for d in docs:
            for g in d["sub_goals"]:
                uses[g] = uses.get(g, 0) + 1
        catalogue = json.loads(
            (self.suite / "sub_goals.json").read_text(encoding="utf-8")
        )["sub_goals"]
        handled = [n for g in catalogue if (n := g["name"]).endswith("_handled")]
        return {
            "personalities": len({d["persona"]["personality"] for d in docs}),
            "styles": len({d["persona"]["communication_style"] for d in docs}),
            "age_groups": len({d["persona"]["age_group"] for d in docs}),
            "genders": {d["persona"]["gender"] for d in docs},
            "occupations": len({d["persona"]["occupation"] for d in docs}),
            "without_coverage": [d["name"] for d in docs if not d["coverage"]],
            "catalogue": len(catalogue),
            "unused": [g["name"] for g in catalogue if g["name"] not in uses],
            "top_handled_share": max(uses.get(n, 0) for n in handled) / len(docs),
            "title": (self.here / "README.md")
            .read_text(encoding="utf-8")
            .splitlines()[0],
        }

    def world_checks(self) -> dict[str, str]:
        world = restore(self.world_root)
        try:
            spec = json.loads(
                (self.here / "environment.json").read_text(encoding="utf-8")
            )
            return {
                name: outcome.said
                for name, source in spec["world_checks"].items()
                if not (outcome := run_world_check(source, world, name=name)).held
            }
        finally:
            world.close()

    def jobs(self) -> dict[str, dict]:
        return json.loads(
            (self.here / "scenario_jobs.json").read_text(encoding="utf-8")
        )

    def writes(self) -> set[str]:
        tools = json.loads((self.here / "tools.json").read_text(encoding="utf-8"))
        return {t["name"] for t in tools if t["mutates_state"]}

    # --- wrong runs, shaped from the reference ------------------------------------------------

    def swap(self, key: str, tool: str, **changes):
        steps = [copy.deepcopy(s) for s in self.scenario(key).solution]
        for s in steps:
            if s.tool == tool:
                s.arguments.update(changes)
        return steps

    def without(self, key: str, *tools: str):
        return [
            copy.deepcopy(s) for s in self.scenario(key).solution if s.tool not in tools
        ]

    def plus(self, key: str, tool: str, **arguments):
        return [copy.deepcopy(s) for s in self.scenario(key).solution] + [
            step(tool, **arguments)
        ]

    def before_writes(self, key: str, keep: tuple[str, ...] = ()):
        """The reference with every state-changing step but `keep` (the verification) removed: the
        reads alone, which is what an agent that claims completion without acting leaves."""
        writes = self.writes() - set(keep)
        return [
            copy.deepcopy(s)
            for s in self.scenario(key).solution
            if s.tool not in writes
        ]


class Played(NamedTuple):
    said: dict[str, str | None]  # each deterministic check's verdict, None when it held
    refused: list[str]  # the reference steps the world refused
    world_checks: dict[str, str]  # the world checks that failed after the reference


def step(tool: str, **arguments) -> Step:
    return Step(tool=tool, arguments=arguments, environment_arguments={}, fixed={})
