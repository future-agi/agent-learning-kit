"""Shared pieces of the Wave B vertical validation tests: build a vertical once, grade a scenario's
deterministic checks after any steps (the reference by default), and shape wrong runs from the
reference (a value swapped, a step dropped, a call added)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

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


def step(tool: str, **arguments) -> Step:
    return Step(tool=tool, arguments=arguments, environment_arguments={}, fixed={})
