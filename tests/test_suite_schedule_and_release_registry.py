"""Tests for recurring suite schedules (CRUD, alerts, CI recipe) and versioned private release publishing/install."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk import release_registry, suite_schedule
from fi.alk.cli import main as cli_main


def test_suite_schedule_crud_regression_alerts_and_ci_recipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "schedules.json"
    suite_file = tmp_path / "suite.json"
    suite_file.write_text(
        json.dumps({"name": "banking-suite", "jobs": []}), encoding="utf-8"
    )

    # Create
    assert (
        cli_main(
            [
                "suite",
                "schedule",
                "--store",
                str(store),
                "create",
                str(suite_file),
                "--name",
                "nightly-banking",
                "--cadence",
                "daily",
                "--fail-under",
                "0.9",
                "--regression-drop",
                "0.05",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    sched_id = created["id"]
    assert created["cron"] == "0 6 * * *"
    assert created["status"] == "active"

    # List
    assert cli_main(["suite", "schedule", "--store", str(store), "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [s["id"] for s in listed["schedules"]] == [sched_id]

    # Passing run recorded -> exit 0, no alert
    assert (
        cli_main(
            [
                "suite",
                "schedule",
                "--store",
                str(store),
                "run",
                sched_id,
                "--pass-rate",
                "0.96",
            ]
        )
        == 0
    )
    first_run = json.loads(capsys.readouterr().out)
    assert first_run["regression_alert"] is False

    # Regressed run recorded -> exit 5, alert triggered
    assert (
        cli_main(
            [
                "suite",
                "schedule",
                "--store",
                str(store),
                "run",
                sched_id,
                "--pass-rate",
                "0.80",
            ]
        )
        == 5
    )
    second_run = json.loads(capsys.readouterr().out)
    assert second_run["regression_alert"] is True
    assert len(second_run["alert_reasons"]) >= 2

    # History shows both runs
    assert (
        cli_main(["suite", "schedule", "--store", str(store), "history", sched_id]) == 0
    )
    hist = json.loads(capsys.readouterr().out)
    assert len(hist["history"]) == 2

    # Pause refuses running until resumed
    assert (
        cli_main(["suite", "schedule", "--store", str(store), "pause", sched_id]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert (
        cli_main(
            [
                "suite",
                "schedule",
                "--store",
                str(store),
                "run",
                sched_id,
                "--pass-rate",
                "0.99",
            ]
        )
        == 1
    )
    _ = capsys.readouterr()

    # Resume then delete
    assert (
        cli_main(["suite", "schedule", "--store", str(store), "resume", sched_id]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "active"
    assert (
        cli_main(["suite", "schedule", "--store", str(store), "delete", sched_id]) == 0
    )
    assert json.loads(capsys.readouterr().out)["deleted"] is True
    assert suite_schedule.list_schedules(store_path=store) == []

    # Version-pinned scheduled CI recipe
    wf_out = tmp_path / "scheduled-sim.yml"
    assert (
        cli_main(
            [
                "suite",
                "schedule",
                "ci-recipe",
                "--cron",
                "0 6 * * *",
                "--cli-version",
                "0.3.1",
                "--fail-under",
                "0.9",
                "--output",
                str(wf_out),
            ]
        )
        == 0
    )
    wf_text = wf_out.read_text(encoding="utf-8")
    assert 'cron: "0 6 * * *"' in wf_text
    assert "@future-agi/cli@0.3.1" in wf_text
    assert "--fail-under" in wf_text
    assert "GITHUB_STEP_SUMMARY" in wf_text


def test_private_org_publish_and_side_by_side_versioned_install(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "registry"
    installs = tmp_path / "installed"

    v1_src = tmp_path / "env_v1"
    v1_src.mkdir()
    (v1_src / "environment.json").write_text(
        json.dumps({"name": "banking", "ver": "1.0.0"}), encoding="utf-8"
    )

    v2_src = tmp_path / "env_v2"
    v2_src.mkdir()
    (v2_src / "environment.json").write_text(
        json.dumps({"name": "banking", "ver": "1.1.0"}), encoding="utf-8"
    )

    # Default visibility is private
    priv = release_registry.publish_environment_release(
        v1_src, owner="acme", name="vault", version="1.0.0", registry_dir=registry
    )
    assert priv["visibility"] == "private"
    assert (
        release_registry.list_environment_versions(
            "acme", "vault", registry_dir=registry, viewer_org="acme"
        )
        == []
    )
    assert (
        len(
            release_registry.list_environment_versions(
                "acme", "vault", registry_dir=registry, viewer_owner="acme"
            )
        )
        == 1
    )

    # Org-scoped publish v1.0.0 and v1.1.0 via CLI
    assert (
        cli_main(
            [
                "release",
                "publish",
                str(v1_src),
                "--owner",
                "acme",
                "--name",
                "banking",
                "--version",
                "1.0.0",
                "--visibility",
                "org",
                "--org",
                "acme",
                "--registry",
                str(registry),
            ]
        )
        == 0
    )
    _ = capsys.readouterr()

    # Publishing same version again fails (immutable)
    assert (
        cli_main(
            [
                "release",
                "publish",
                str(v1_src),
                "--owner",
                "acme",
                "--name",
                "banking",
                "--version",
                "1.0.0",
                "--visibility",
                "org",
                "--registry",
                str(registry),
            ]
        )
        == 1
    )
    _ = capsys.readouterr()

    # Publish v1.1.0
    assert (
        cli_main(
            [
                "release",
                "publish",
                str(v2_src),
                "--owner",
                "acme",
                "--name",
                "banking",
                "--version",
                "1.1.0",
                "--visibility",
                "org",
                "--org",
                "acme",
                "--registry",
                str(registry),
            ]
        )
        == 0
    )
    _ = capsys.readouterr()

    # Teammate in same org sees BOTH 1.1.0 and 1.0.0; outsider sees neither
    assert (
        cli_main(
            [
                "release",
                "versions",
                "acme/banking",
                "--registry",
                str(registry),
                "--org",
                "acme",
            ]
        )
        == 0
    )
    versions_out = json.loads(capsys.readouterr().out)
    assert [v["version"] for v in versions_out["versions"]] == ["1.1.0", "1.0.0"]

    assert (
        cli_main(
            [
                "release",
                "versions",
                "acme/banking",
                "--registry",
                str(registry),
                "--org",
                "other-org",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["versions"] == []

    # Teammate installs 1.0.0 and 1.1.0 side-by-side without overwriting
    assert (
        cli_main(
            [
                "release",
                "install",
                "acme/banking@1.0.0",
                "--registry",
                str(registry),
                "--install-dir",
                str(installs),
                "--org",
                "acme",
            ]
        )
        == 0
    )
    r1 = json.loads(capsys.readouterr().out)

    assert (
        cli_main(
            [
                "release",
                "install",
                "acme/banking@1.1.0",
                "--registry",
                str(registry),
                "--install-dir",
                str(installs),
                "--org",
                "acme",
            ]
        )
        == 0
    )
    r2 = json.loads(capsys.readouterr().out)

    assert Path(r1["install_path"]) != Path(r2["install_path"])
    assert (
        json.loads(
            (Path(r1["install_path"]) / "environment.json").read_text(encoding="utf-8")
        )["ver"]
        == "1.0.0"
    )
    assert (
        json.loads(
            (Path(r2["install_path"]) / "environment.json").read_text(encoding="utf-8")
        )["ver"]
        == "1.1.0"
    )

    # Outsider is refused install
    assert (
        cli_main(
            [
                "release",
                "install",
                "acme/banking@1.0.0",
                "--registry",
                str(registry),
                "--install-dir",
                str(installs),
                "--org",
                "other-org",
            ]
        )
        == 1
    )
    _ = capsys.readouterr()

    # Installed list shows both versions side-by-side
    assert cli_main(["release", "installed", "--install-dir", str(installs)]) == 0
    installed = json.loads(capsys.readouterr().out)["installed"]
    assert [i["ref"] for i in installed] == ["acme/banking@1.0.0", "acme/banking@1.1.0"]
