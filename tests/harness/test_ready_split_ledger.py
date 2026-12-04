"""Published assignments survive edits and are sealed as reviewed source data."""

import copy
import json
from pathlib import Path

import pytest

from fi.alk.environments import splits
from fi.alk.environments.ready import READY_ENVIRONMENTS


def tasks(count=100):
    return [splits.Task(f"case-{i}", f"category-{i % 5}") for i in range(count)]


def test_plan_is_order_independent_and_stratified():
    first = splits.plan_splits(tasks(), {}, seed="retail_base")
    assert (
        first.splits
        == splits.plan_splits(reversed(tasks()), {}, seed="retail_base").splits
    )
    assert (first.counts["train"], first.counts["test"]) == (70, 30)
    for category in range(5):
        assert (
            sum(
                first.splits[t.key] == "test"
                for t in tasks()
                if t.category == f"category-{category}"
            )
            == 6
        )


def test_added_removed_and_returning_tasks_keep_their_assignments(
    tmp_path, monkeypatch
):
    current = tasks(100)
    monkeypatch.setattr(splits, "task_list", lambda _: current)
    first = splits.prepare(tmp_path, "retail_base")
    current = tasks(120)[10:]
    second = splits.prepare(tmp_path, "retail_base", first)
    splits.preserve(first, second, "retail_base")
    assert set(first["assignments"]) <= set(second["assignments"])
    assert all(
        second["splits"][k] == v
        for k, v in first["splits"].items()
        if k in second["splits"]
    )
    current = tasks(125)
    third = splits.prepare(tmp_path, "retail_base", second)
    assert all(third["splits"][k] == v for k, v in first["splits"].items())


@pytest.mark.parametrize("change", ["move", "drop"])
def test_ci_refuses_reassignment_or_deleted_history(tmp_path, monkeypatch, change):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    first = splits.prepare(tmp_path, "retail_base")
    second = copy.deepcopy(first)
    key = next(iter(first["splits"]))
    if change == "drop":
        second["assignments"].pop(key)
        second["splits"].pop(key)
    else:
        value = "train" if first["splits"][key] == "test" else "test"
        second["splits"][key] = second["assignments"][key] = value
    with pytest.raises(ValueError, match="cannot be removed or changed"):
        splits.preserve(first, second, "retail_base")


def test_a_stale_roster_is_not_silently_resealed(tmp_path, monkeypatch):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks(100))
    first = splits.prepare(tmp_path, "retail_base")
    (tmp_path / "splits.json").write_text(json.dumps(first))
    monkeypatch.setattr(splits, "task_list", lambda _: tasks(101))
    with pytest.raises(ValueError, match="update and commit"):
        splits.check(tmp_path, "retail_base")


def test_a_new_ready_world_needs_reviewed_assignments(tmp_path):
    with pytest.raises(ValueError, match="Missing"):
        splits.check(tmp_path, "new_base")


@pytest.mark.parametrize(
    "field,value",
    [("schema_version", "unknown"), ("rule", "unknown"), ("suite", "wrong")],
)
def test_unknown_metadata_is_refused(tmp_path, monkeypatch, field, value):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    document = splits.prepare(tmp_path, "retail_base")
    document[field] = value
    with pytest.raises(ValueError, match="Unexpected"):
        splits.assignments(document, "retail_base")


def test_history_and_current_roster_must_agree(tmp_path, monkeypatch):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    document = splits.prepare(tmp_path, "retail_base")
    document["splits"]["case-0"] = "unassigned"
    with pytest.raises(ValueError, match="disagree"):
        splits.assignments(document, "retail_base")


def test_upgrade_keeps_every_legacy_assignment(tmp_path, monkeypatch):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    document = splits.prepare(tmp_path, "retail_base")
    legacy = {"rule": splits.RULE, "splits": dict(document["splits"])}
    splits.preserve(legacy, document, "retail_base")
    document["assignments"].pop("case-0")
    document["splits"].pop("case-0")
    with pytest.raises(ValueError, match="cannot be removed or changed"):
        splits.preserve(legacy, document, "retail_base")


def test_authoring_command_upgrades_legacy_without_moving_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    canonical = splits.prepare(tmp_path, "retail_base")
    legacy = {"rule": splits.RULE, "splits": canonical["splits"]}
    (tmp_path / "splits.json").write_text(json.dumps(legacy))
    file = splits.write(tmp_path, "retail_base")
    upgraded = json.loads(file.read_text())
    assert upgraded == canonical
    splits.preserve(legacy, upgraded, "retail_base")


def test_sealer_keeps_canonical_metadata_but_renamed_copies_are_private(
    tmp_path, monkeypatch
):
    from fi.alk.harness import suite_splits

    monkeypatch.setattr(splits, "task_list", lambda _: tasks())
    monkeypatch.setattr(suite_splits, "_tasks", lambda *_: tasks())
    document = splits.prepare(tmp_path, "retail_base")
    (tmp_path / "splits.json").write_text(json.dumps(document))
    assert suite_splits.read_splits(tmp_path)[1] == document["splits"]
    official = json.loads(suite_splits.sealed_splits(tmp_path, "retail_base", [], None))
    assert official == document
    private = json.loads(suite_splits.sealed_splits(tmp_path, "retail_copy", [], None))
    assert "schema_version" not in private
    assert private["splits"] == document["assignments"]


@pytest.mark.parametrize("document", [None, [], "invalid"])
def test_non_object_document_is_refused(document):
    with pytest.raises(TypeError, match="JSON object"):
        splits.assignments(document, "retail_base")


@pytest.mark.parametrize("world", READY_ENVIRONMENTS)
def test_every_published_world_has_a_valid_source_map(world):
    root = Path(splits.__file__).parent / world / "suite"
    document = splits.check(root, f"{world}_base")
    assert len(document["splits"]) == len(splits.task_list(root))
    assert set(document["splits"].values()) == {"train", "test"}
