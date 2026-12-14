"""Every ready suite commits the split its seal decides (`suite/splits.json`), and a re-seal with
new scenarios moves no existing split."""

from __future__ import annotations

import importlib
import json
import shutil
from pathlib import Path

import pytest

from fi.alk.environments import designed, ready
from fi.alk.harness.releases import SPLITS, load_suite_release, seal_suite_release

REGENERATE = "python -m fi.alk.environments.ready --write-splits --world {world}"


def _declared(suite: Path) -> dict[str, str]:
    return json.loads((suite / SPLITS).read_text())["splits"]


@pytest.mark.parametrize("world", ready.READY_ENVIRONMENTS)
def test_the_committed_split_is_current_and_a_reseal_moves_nothing(world, tmp_path):
    here = Path(importlib.import_module(f"fi.alk.environments.{world}").__file__).parent
    committed = here / "suite" / SPLITS
    regenerate = f"regenerate it: {REGENERATE.format(world=world)}"
    assert committed.is_file(), f"{world} commits no {SPLITS}; {regenerate}"
    designed.build_environment(here, tmp_path / "environment")
    designed.build_suite(here, tmp_path / "suite", tmp_path / "environment")
    assert (tmp_path / "suite" / SPLITS).read_bytes() == committed.read_bytes(), (
        f"{world}'s committed {SPLITS} is not what sealing its suite writes; {regenerate}"
    )

    before = _declared(tmp_path / "suite")
    release = load_suite_release(tmp_path / "suite")
    by_key = {entry.key: entry.path for entry in release.scenarios}
    # Up to ten different scenarios copied under new keys, so growth spreads over the categories.
    extras = sorted(before)[:: max(1, len(before) // 10)][:10]
    for n, key in enumerate(extras):
        copy = tmp_path / "suite" / "scenarios" / f"extra_{n}"
        shutil.copytree(tmp_path / "suite" / by_key[key], copy)
        data = json.loads((copy / "scenario.json").read_text())
        data.update(scenario_key=f"extra_{n}", name=f"extra_{n}")
        (copy / "scenario.json").write_text(json.dumps(data))
    for stale in ("suite.json", "proofs.json"):
        (tmp_path / "suite" / stale).unlink()
    seal_suite_release(
        tmp_path / "suite",
        name=release.name,
        environment_root=tmp_path / "environment",
        policy_profile=release.policy_profile,
    )
    after = _declared(tmp_path / "suite")
    moved = sorted(key for key in before if after.get(key) != before[key])
    assert moved == [], f"a re-seal moved {moved}"
    assert set(after) - set(before) == {f"extra_{n}" for n in range(len(extras))}
