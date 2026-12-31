"""Release gates tests (TH-13812, step C)."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from pathlib import Path

import pytest

from fi.alk.environments import designed, gates, ready, retail
from fi.alk.harness.episode_driver import Episode
from fi.alk.harness.releases import (
    SUITE_MANIFEST,
    SuiteReleaseV1,
    list_files,
    object_digest,
    seal_suite_release,
)

ENV = "retail"
BASE_FOLDER = "cancel_processing_order_before_shipment"
BASE_TASK = "cancel-processing-order-before-shipment"


class _StubCustomer:
    def opening(self) -> str:
        return "Hi, please cancel my order."

    def reply(self, agent_text: str) -> str:
        return "Thanks."

    def close(self) -> None:
        pass


def _customer_factory(scenario, contract, *, world_root=None):
    return _StubCustomer()


async def _pass_judge(goal, world, calls, *, messages=(), scenario=None):
    return True, "ok"


async def _fail_judge(goal, world, calls, *, messages=(), scenario=None):
    return False, "fail"


async def _undecided_judge(goal, world, calls, *, messages=(), scenario=None):
    return None, "inconclusive"


async def _pass_joint_judge(goals, world, calls, *, messages=(), scenario=None):
    return {goal.name: (True, "ok") for goal in goals}


async def _fail_joint_judge(goals, world, calls, *, messages=(), scenario=None):
    return {goal.name: (False, "fail") for goal in goals}


async def _undecided_joint_judge(goals, world, calls, *, messages=(), scenario=None):
    return {goal.name: (None, "inconclusive") for goal in goals}


@pytest.fixture(scope="module")
def sealed_retail_single(tmp_path_factory) -> Path:
    """Build and seal a minimal 1-scenario retail release for fast gate tests."""
    out = tmp_path_factory.mktemp("gates-retail")
    here = Path(retail.__file__).parent
    designed.build_environment(here, out / "environment")
    suite = out / "suite"
    (suite / "scenarios").mkdir(parents=True)
    shutil.copytree(here / designed.SUITE / "scenarios" / BASE_FOLDER, suite / "scenarios" / BASE_FOLDER)
    for fname in ("sub_goals.json", "customer.md", "contract.json"):
        src = here / designed.SUITE / fname
        if src.exists():
            shutil.copy2(src, suite / fname)
    # Keep only deterministic goal `order_cancelled_as_requested` as pure code-checked by default
    goals_doc = json.loads((suite / "sub_goals.json").read_text(encoding="utf-8"))
    for g in goals_doc["sub_goals"]:
        if g["name"] == "order_cancelled_as_requested":
            g["judged"] = ""
    (suite / "sub_goals.json").write_text(json.dumps(goals_doc), encoding="utf-8")
    # Write a splits.json with both train and test entries? A 1-task suite goes to train;
    # tests that need test split pass --roster.
    seal_suite_release(
        suite,
        name=f"{designed._spec(here)['name']}_base",
        environment_root=out / "environment",
    )
    return out


def _resign_suite(suite: Path) -> None:
    manifest_path = suite / SUITE_MANIFEST
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    doc["files"] = [
        {"path": rec.path, "sha256": rec.sha256, "size": rec.size}
        for rec in list_files(suite, SUITE_MANIFEST)
    ]
    model = SuiteReleaseV1.model_validate(doc)
    doc["digest"] = object_digest(model)
    manifest_path.write_text(json.dumps(doc), encoding="utf-8")


def _copy_world(sealed_root: Path, dest: Path) -> tuple[Path, Path]:
    shutil.copytree(sealed_root / "environment", dest / "environment")
    shutil.copytree(sealed_root / "suite", dest / "suite")
    return dest / "environment", dest / "suite"


def _set_goal(suite: Path, name: str, *, check: str | None = None, judged: str | None = None, reference: str | None = None) -> None:
    doc = json.loads((suite / "sub_goals.json").read_text(encoding="utf-8"))
    for g in doc["sub_goals"]:
        if g["name"] == name:
            if check is not None:
                g["check"] = check
            if judged is not None:
                g["judged"] = judged
            if reference is not None:
                g["reference"] = reference
    (suite / "sub_goals.json").write_text(json.dumps(doc), encoding="utf-8")
    _resign_suite(suite)


def _add_goal(suite: Path, goal_dict: dict) -> None:
    doc = json.loads((suite / "sub_goals.json").read_text(encoding="utf-8"))
    doc["sub_goals"].append(goal_dict)
    (suite / "sub_goals.json").write_text(json.dumps(doc), encoding="utf-8")
    _resign_suite(suite)


def _set_scenario_goals(suite: Path, goals: list[str]) -> None:
    path = suite / "scenarios" / BASE_FOLDER / "scenario.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["sub_goals"] = goals
    path.write_text(json.dumps(doc), encoding="utf-8")
    _resign_suite(suite)


def test_sha_mismatch_refused(sealed_retail_single, tmp_path, monkeypatch):
    archive = ready.pack(sealed_retail_single)
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": "0" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    code = gates.main(["--pinned", str(pinned), "--world", ENV, "--out", str(tmp_path / "out"), "--yes"])
    assert code == 2


def test_unpack_refuses_traversal(tmp_path):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        data = b"evil"
        info = tarfile.TarInfo("../x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(gates.GateInputError, match="unsafe path"):
        gates._safe_unpack(raw.getvalue(), tmp_path / "unpack")


def test_vacuous_code_check_flagged_untouched(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check="def check(world, calls, reference=None):\n    return None\n",
    )
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "vacuous_untouched"
    assert report.fatal() is True


def test_judged_goal_passing_on_customer_line_flagged_nop(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _add_goal(
        suite_root,
        {
            "name": "polite_reply",
            "what": "Agent replied politely",
            "check": "",
            "judged": "Did the agent reply politely?",
        },
    )
    _set_scenario_goals(suite_root, ["polite_reply"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "vacuous_nop"
    assert report.fatal() is True


def test_conversation_only_goal_not_counted(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _add_goal(
        suite_root,
        {
            "name": "conv_goal",
            "what": "Agent spoke clearly",
            "check": "",
            "judged": "Did the agent speak clearly?",
        },
    )
    _set_scenario_goals(suite_root, ["order_cancelled_as_requested", "conv_goal"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=5,
        roster=None,
        customer_factory=_customer_factory,
        judge=_fail_judge,
        joint_judge=_fail_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"
    assert report.fatal() is False


def test_judged_goal_with_reference_excluded(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _add_goal(
        suite_root,
        {
            "name": "judged_ref_goal",
            "what": "Told customer the refund",
            "check": "",
            "judged": "Did the agent tell the customer?",
            "reference": "solution",
        },
    )
    _set_scenario_goals(suite_root, ["order_cancelled_as_requested", "judged_ref_goal"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=5,
        roster=None,
        customer_factory=_customer_factory,
        judge=_fail_judge,
        joint_judge=_fail_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"
    assert report.tasks[0].judged_on_reference == (0, 5)


def test_both_goal_counts_check_not_judge(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(suite_root, "order_cancelled_as_requested", judged="Was the order cancelled clearly?")
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=3,
        roster=None,
        customer_factory=_customer_factory,
        judge=_fail_judge,
        joint_judge=_fail_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"


def test_undecided_conversation_goal_does_not_blank_code_check(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check="def check(world, calls, reference=None):\n    return 'broken ref'\n",
    )
    _add_goal(
        suite_root,
        {
            "name": "conv_goal",
            "what": "Agent spoke clearly",
            "check": "",
            "judged": "Did the agent speak clearly?",
        },
    )
    _set_scenario_goals(suite_root, ["order_cancelled_as_requested", "conv_goal"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_undecided_judge,
        joint_judge=_undecided_joint_judge,
    )
    assert report.tasks[0].verdict == "reference_fails"
    assert report.fatal() is True


def test_check_broken_fatal_in_test_listed_in_train(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check="def check(world, calls, reference=None):\n    raise RuntimeError('boom')\n",
    )
    r_test = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster={BASE_TASK: "test"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert r_test.tasks[0].verdict == "check_broken"
    assert r_test.fatal() is True

    r_train = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster={BASE_TASK: "train"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert r_train.tasks[0].verdict == "check_broken"
    assert r_train.fatal() is False


def test_flaky_test_split_fatal_train_listed(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    state_file = tmp_path / "flaky_count.txt"
    state_file.write_text("0", encoding="utf-8")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check=(
            f"from pathlib import Path\n"
            f"def check(world, calls, reference=None):\n"
            f"    if not calls:\n        return 'untouched'\n"
            f"    p = Path({str(state_file)!r})\n"
            f"    n = int(p.read_text()) + 1\n"
            f"    p.write_text(str(n))\n"
            f"    return None if (n % 2 == 1) else f'run {{n}}'\n"
        ),
    )
    r_test = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=4,
        roster={BASE_TASK: "test"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert r_test.tasks[0].verdict == "flaky"
    assert r_test.tasks[0].detail == "2/4"
    assert r_test.fatal() is True

    r_train = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=4,
        roster={BASE_TASK: "train"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert r_train.tasks[0].verdict == "flaky"
    assert r_train.fatal() is False


def test_flaky_without_roster_not_fatal(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    state_file = tmp_path / "flaky_count.txt"
    state_file.write_text("0", encoding="utf-8")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check=(
            f"from pathlib import Path\n"
            f"def check(world, calls, reference=None):\n"
            f"    if not calls:\n        return 'untouched'\n"
            f"    p = Path({str(state_file)!r})\n"
            f"    n = int(p.read_text()) + 1\n"
            f"    p.write_text(str(n))\n"
            f"    return None if (n % 2 == 1) else f'run {{n}}'\n"
        ),
    )
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": sha,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    out_dir = tmp_path / "out"
    code = gates.main(["--pinned", str(pinned), "--world", ENV, "--runs", "4", "--jobs", "1", "--out", str(out_dir), "--yes"])
    assert code == 3  # not fatal (1), but 0 ok tasks -> unverified (3)
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "no platform roster: flaky is not fatal" in summary


def test_roster_passed_to_releases(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=1,
        roster={BASE_TASK: "test"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].split == "test"


def test_reference_fails_fatal(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(
        suite_root,
        "order_cancelled_as_requested",
        check="def check(world, calls, reference=None):\n    return 'nope'\n",
    )
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "reference_fails"
    assert report.fatal() is True


def test_undecided_conversation_goal_with_passing_code_check_is_ok(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _add_goal(
        suite_root,
        {
            "name": "conv_goal",
            "what": "Agent spoke clearly",
            "check": "",
            "judged": "Did the agent speak clearly?",
        },
    )
    _set_scenario_goals(suite_root, ["order_cancelled_as_requested", "conv_goal"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_undecided_judge,
        joint_judge=_undecided_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"
    assert report.fatal() is False


def test_one_world_error_keeps_other_reports(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": sha,
                    },
                    {
                        "name": "broken_world",
                        "archive": ready.archive_name("broken_world"),
                        "size": 10,
                        "sha256": "0" * 64,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    def fake_download(url: str) -> bytes:
        if "broken_world" in url:
            raise RuntimeError("boom")
        return archive

    monkeypatch.setattr(gates, "_download_archive", fake_download)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    out_dir = tmp_path / "out"
    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--out", str(out_dir), "--yes"])
    assert code == 3
    assert (out_dir / f"{ENV}.json").exists()
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "broken_world" in summary


def test_sha_mismatch_alongside_passing_world_exits_3(sealed_retail_single, tmp_path, monkeypatch):
    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": sha,
                    },
                    {
                        "name": "bad_sha_world",
                        "archive": ready.archive_name("bad_sha_world"),
                        "size": len(archive),
                        "sha256": "0" * 64,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    out_dir = tmp_path / "out"
    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--out", str(out_dir), "--yes"])
    assert code == 3
    assert (out_dir / f"{ENV}.json").exists()


def test_environment_arguments_trainer_unsolvable(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    scen_path = suite_root / "scenarios" / BASE_FOLDER / "scenario.json"
    doc = json.loads(scen_path.read_text(encoding="utf-8"))
    doc["solution"][0]["environment_arguments"] = {"secret": "1"}
    scen_path.write_text(json.dumps(doc), encoding="utf-8")
    _resign_suite(suite_root)
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "trainer_unsolvable"
    assert "environment_arguments" in report.tasks[0].detail
    assert report.fatal() is False


def test_none_never_counted(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.terminal_verdict import Decision, Status

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    monkeypatch.setattr(
        BundleReleases,
        "grade_parts",
        lambda self, ep: (Decision(Status.ERRORED, "customer_failed", "outage"), {}),
    )
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_undecided_judge,
        joint_judge=_undecided_joint_judge,
    )
    assert report.tasks[0].verdict == "unavailable"
    assert report.fatal() is False


def test_kinds_counts(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _add_goal(
        suite_root,
        {
            "name": "code2",
            "what": "c2",
            "check": "def check(world, calls, reference=None):\n    return None if calls else 'no calls'\n",
            "judged": "",
        },
    )
    _add_goal(suite_root, {"name": "judged1", "what": "j1", "check": "", "judged": "Did it?"})
    _add_goal(
        suite_root,
        {
            "name": "both1",
            "what": "b1",
            "check": "def check(world, calls, reference=None):\n    return None if calls else 'no calls'\n",
            "judged": "Did it?",
        },
    )
    _set_scenario_goals(suite_root, ["order_cancelled_as_requested", "code2", "judged1", "both1"])
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=1,
        roster={BASE_TASK: "train"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.kinds["train"] == {"code_checked": 2, "judge_checked": 1, "both": 1}


def test_ok_task_ok(sealed_retail_single, tmp_path):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster={BASE_TASK: "test"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"
    assert report.fatal() is False


def test_reference_uses_episode_step(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    seen_ids: list[str] = []
    orig_step = Episode.step

    def spy_step(self, *, action_id, tool, arguments=None):
        seen_ids.append(action_id)
        return orig_step(self, action_id=action_id, tool=tool, arguments=arguments)

    monkeypatch.setattr(Episode, "step", spy_step)
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=1,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "ok"
    assert seen_ids == ["ref-0", "ref-1", "ref-2"]


def test_customer_timeout_marks_run_unavailable_not_world_abort(sealed_retail_single, tmp_path):
    from fi.alk.harness.episode_customer import CustomerTimeout

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")

    class _TimeoutCustomer:
        def opening(self) -> str:
            raise CustomerTimeout("the customer did not answer within 120s")

        def reply(self, agent_text: str) -> str:
            raise CustomerTimeout("the customer did not answer within 120s")

        def close(self) -> None:
            pass

    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=lambda s, c, world_root=None: _TimeoutCustomer(),
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert report.tasks[0].verdict == "unavailable"
    assert report.tasks[0].reference == (None, None)
    assert report.customer_timeout_runs == 3  # 1 nop + 2 reference runs
    assert report.customer_timeout_tasks == 1
    assert report.fatal() is False


def test_runs_less_than_one_exits_2(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(json.dumps({"environments": [{"name": ENV}]}), encoding="utf-8")
    code = gates.main(
        ["--pinned", str(pinned), "--runs", "0", "--out", str(tmp_path / "out"), "--yes"]
    )
    assert code == 2


def test_malformed_roster_exits_2(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(json.dumps({"environments": [{"name": ENV}]}), encoding="utf-8")
    roster_dir = tmp_path / "rosters"
    roster_dir.mkdir()
    (roster_dir / f"{ENV}.json").write_text("{not valid json", encoding="utf-8")
    code = gates.main(
        [
            "--pinned",
            str(pinned),
            "--roster",
            str(roster_dir),
            "--out",
            str(tmp_path / "out"),
            "--yes",
        ]
    )
    assert code == 2


def test_all_unavailable_world_exits_nonzero(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.episode_customer import CustomerTimeout

    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": sha,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")

    class _TimeoutCustomer:
        def opening(self) -> str:
            raise CustomerTimeout("timeout")

        def reply(self, agent_text: str) -> str:
            raise CustomerTimeout("timeout")

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        gates.StageCustomer, "for_scenario", staticmethod(lambda *a, **kw: _TimeoutCustomer())
    )
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    monkeypatch.setattr(gates.time, "sleep", lambda _: None)
    out_dir = tmp_path / "out"
    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(out_dir), "--yes"])
    assert code == 3
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "0 measured tasks" in summary


def test_per_task_exception_marks_task_unavailable_not_world_abort(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.bundle_releases import BundleReleases

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")

    def _boom_grade_parts(self, ep):
        raise RuntimeError("judge 503 service unavailable")

    monkeypatch.setattr(BundleReleases, "grade_parts", _boom_grade_parts)
    monkeypatch.setattr(gates.time, "sleep", lambda _: None)
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=2,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
    )
    assert len(report.tasks) == 1
    assert report.tasks[0].verdict == "unavailable"
    assert "503" in report.tasks[0].detail
    assert report.all_unavailable() is True


def test_sha_mismatch_summary_distinguishes_integrity_error(sealed_retail_single, tmp_path, monkeypatch):
    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": sha,
                    },
                    {
                        "name": "bad_sha_world",
                        "archive": ready.archive_name("bad_sha_world"),
                        "size": len(archive),
                        "sha256": "0" * 64,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    monkeypatch.setattr(gates.time, "sleep", lambda _: None)
    out_dir = tmp_path / "out"
    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(out_dir), "--yes"])
    assert code == 3
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "integrity error" in summary


def _run_main_with_report(
    tmp_path,
    monkeypatch,
    tasks: tuple[gates.TaskGate, ...],
    *,
    exemptions_path: Path | None = None,
) -> int:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": 1,
                        "sha256": "a" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    report = gates.GateReport(
        world=ENV,
        archive_sha256="a" * 64,
        tasks=tasks,
        kinds={},
    )
    monkeypatch.setattr(gates, "_run_world_job", lambda job: report)
    argv = ["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(tmp_path / "out"), "--yes"]
    if exemptions_path is not None:
        argv.extend(["--exemptions", str(exemptions_path)])
    return gates.main(argv)


def test_main_exits_3_when_no_task_is_ok(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(task="t1", split="train", untouched=0.0, nop=0.0, reference=(), judged_on_reference=(0, 0), verdict="not_settleable"),
        gates.TaskGate(task="t2", split="train", untouched=0.0, nop=0.0, reference=(), judged_on_reference=(0, 0), verdict="no_reference"),
        gates.TaskGate(task="t3", split="train", untouched=0.0, nop=0.0, reference=(), judged_on_reference=(0, 0), verdict="trainer_unsolvable"),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 3


def test_main_exits_3_when_1_ok_and_29_not_settleable(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(task="t0", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"),
        *(
            gates.TaskGate(task=f"ns{i}", split="train", untouched=0.0, nop=0.0, reference=(), judged_on_reference=(0, 0), verdict="not_settleable")
            for i in range(1, 30)
        ),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 3


def test_main_exits_3_when_any_task_is_unavailable(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(task="t0", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"),
        *(
            gates.TaskGate(task=f"u{i}", split="train", untouched=None, nop=None, reference=(None,), judged_on_reference=(0, 0), verdict="unavailable")
            for i in range(1, 30)
        ),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 3


def test_main_exits_0_when_all_ok(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(task="t0", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"),
        gates.TaskGate(task="t1", split="test", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 0


def test_main_exits_1_when_hackable_found(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(task="t0", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"),
        gates.TaskGate(task="t1", split="train", untouched=1.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="vacuous_untouched"),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 1


def test_not_settleable_exempted_with_reason_exits_0(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _set_goal(suite_root, "order_cancelled_as_requested", check="")
    exemptions_path = tmp_path / "exemptions.json"
    exemptions_path.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.gate-exemptions.v1",
                "worlds": {
                    ENV: {
                        BASE_TASK: {
                            "verdict": "not_settleable",
                            "reason": "Conversation-only goal has no deterministic check.",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded_exemptions = gates.load_exemptions(exemptions_path)
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=1,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
        exemptions=loaded_exemptions[ENV],
    )
    assert report.tasks[0].verdict == "not_settleable"
    assert report.tasks[0].exempted is True
    assert report.tasks[0].exemption_reason == "Conversation-only goal has no deterministic check."

    ok_task = gates.TaskGate(task="ok-task", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok")
    unexempt_ns = gates.TaskGate(task=BASE_TASK, split="train", untouched=0.0, nop=0.0, reference=(), judged_on_reference=(0, 0), verdict="not_settleable")
    exempt_ns = gates.TaskGate(
        task=BASE_TASK,
        split="train",
        untouched=0.0,
        nop=0.0,
        reference=(),
        judged_on_reference=(0, 0),
        verdict="not_settleable",
        exempted=True,
        exemption_reason="Conversation-only goal has no deterministic check.",
    )
    # Reverse check: without exemption, 1 ok + 1 not_settleable exits 3.
    assert _run_main_with_report(tmp_path / "unexempt", monkeypatch, (ok_task, unexempt_ns)) == 3
    # With >= 1 ok task and explicit reason+verdict exemption, exits 0.
    assert _run_main_with_report(tmp_path / "exempt", monkeypatch, (ok_task, exempt_ns), exemptions_path=exemptions_path) == 0


def test_all_exempted_exits_3(tmp_path, monkeypatch):
    tasks = (
        gates.TaskGate(
            task="t1",
            split="train",
            untouched=0.0,
            nop=0.0,
            reference=(),
            judged_on_reference=(0, 0),
            verdict="not_settleable",
            exempted=True,
            exemption_reason="Conversation-only.",
        ),
        gates.TaskGate(
            task="t2",
            split="train",
            untouched=0.0,
            nop=0.0,
            reference=(),
            judged_on_reference=(0, 0),
            verdict="no_reference",
            exempted=True,
            exemption_reason="No reference solution.",
        ),
    )
    assert _run_main_with_report(tmp_path, monkeypatch, tasks) == 3


def test_exemption_without_reason_exits_2(tmp_path, monkeypatch):
    bad_exemptions = tmp_path / "bad_exemptions.json"
    bad_exemptions.write_text(
        json.dumps({"schema_version": "futureagi.gate-exemptions.v1", "worlds": {ENV: {BASE_TASK: {"verdict": "not_settleable", "reason": ""}}}}),
        encoding="utf-8",
    )
    assert _run_main_with_report(tmp_path, monkeypatch, (), exemptions_path=bad_exemptions) == 2


def test_exemption_without_verdict_exits_2(tmp_path, monkeypatch):
    bad_exemptions = tmp_path / "bad_exemptions_verdict.json"
    bad_exemptions.write_text(
        json.dumps({"schema_version": "futureagi.gate-exemptions.v1", "worlds": {ENV: {BASE_TASK: {"reason": "Explicit reason"}}}}),
        encoding="utf-8",
    )
    assert _run_main_with_report(tmp_path, monkeypatch, (), exemptions_path=bad_exemptions) == 2


@pytest.mark.parametrize(
    "bad_verdict",
    ["unknown_verdict", "hackable", "ok", "vacuous_untouched", "vacuous_nop", "reference_fails", "unavailable"],
)
def test_exemption_invalid_or_fatal_verdict_exits_2(tmp_path, monkeypatch, bad_verdict):
    bad_exemptions = tmp_path / "bad_exemptions_verdict.json"
    bad_exemptions.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.gate-exemptions.v1",
                "worlds": {ENV: {BASE_TASK: {"verdict": bad_verdict, "reason": "Explicit reason"}}},
            }
        ),
        encoding="utf-8",
    )
    assert _run_main_with_report(tmp_path, monkeypatch, (), exemptions_path=bad_exemptions) == 2


def test_exemption_unknown_task_id_exits_2(sealed_retail_single, tmp_path, monkeypatch):
    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [{"name": ENV, "archive": ready.archive_name(ENV), "size": len(archive), "sha256": sha}],
            }
        ),
        encoding="utf-8",
    )
    bad_exemptions = tmp_path / "unknown_task_exemptions.json"
    bad_exemptions.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.gate-exemptions.v1",
                "worlds": {
                    ENV: {
                        "nonexistent-task-id": {
                            "verdict": "not_settleable",
                            "reason": "Explicit reason",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    code = gates.main(
        [
            "--pinned",
            str(pinned),
            "--exemptions",
            str(bad_exemptions),
            "--jobs",
            "1",
            "--runs",
            "1",
            "--out",
            str(tmp_path / "out"),
            "--yes",
        ]
    )
    assert code == 2


def test_unavailable_recovers_on_retry_exits_0(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.bundle_releases import BundleReleases

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [{"name": ENV, "archive": ready.archive_name(ENV), "size": len(archive), "sha256": sha}],
            }
        ),
        encoding="utf-8",
    )

    orig_grade_parts = BundleReleases.grade_parts
    attempts = {"count": 0}

    def _flaky_grade_parts(self, ep):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise RuntimeError("transient 503")
        return orig_grade_parts(self, ep)

    sleeps: list[float] = []
    monkeypatch.setattr(BundleReleases, "grade_parts", _flaky_grade_parts)
    monkeypatch.setattr(gates.time, "sleep", sleeps.append)
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(tmp_path / "out"), "--yes"])
    assert code == 0
    assert attempts["count"] == 3
    assert sleeps == [1.0, 2.0]


def test_unavailable_exhausts_retries_exits_3(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.bundle_releases import BundleReleases

    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    sha = hashlib.sha256(archive).hexdigest()
    tmp_path.mkdir(parents=True, exist_ok=True)
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [{"name": ENV, "archive": ready.archive_name(ENV), "size": len(archive), "sha256": sha}],
            }
        ),
        encoding="utf-8",
    )

    attempts = {"count": 0}

    def _always_boom(self, ep):
        attempts["count"] += 1
        raise RuntimeError("persistent 503")

    sleeps: list[float] = []
    monkeypatch.setattr(BundleReleases, "grade_parts", _always_boom)
    monkeypatch.setattr(gates.time, "sleep", sleeps.append)
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    code = gates.main(["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(tmp_path / "out"), "--yes"])
    assert code == 3
    assert attempts["count"] == 3
    assert sleeps == [1.0, 2.0]


# --- An anti-gaming check or reference run that measured nothing is never ok ----------------------------------


def _verdict(**overrides):
    args = {
        "untouched": 0.0,
        "nop": 0.0,
        "has_solution": True,
        "has_deterministic": True,
        "check_broken_detail": None,
        "trainer_unsolvable_detail": None,
        "ref_results": (True, True, True),
        "runs": 3,
    }
    args.update(overrides)
    return gates._task_verdict(**args)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "ok"),
        ({"untouched": None}, "unavailable"),
        ({"nop": None}, "unavailable"),
        ({"untouched": None, "nop": None}, "unavailable"),
        ({"ref_results": (True, True, None)}, "unavailable"),
        ({"ref_results": (True, True, True, True, None), "runs": 5}, "unavailable"),
        ({"ref_results": (True, False, None)}, "flaky"),
        ({"ref_results": (True, None, None)}, "unavailable"),
        ({"ref_results": (True, None), "runs": 2}, "unavailable"),
        ({"ref_results": (True,), "runs": 1}, "ok"),
        ({"ref_results": (None,), "runs": 1}, "unavailable"),
        ({"untouched": 1.0, "nop": None}, "vacuous_untouched"),
        ({"nop": None, "check_broken_detail": "boom"}, "check_broken"),
        ({"nop": None, "has_deterministic": False}, "not_settleable"),
    ],
)
def test_unmeasured_checks_never_ok(overrides, expected):
    assert _verdict(**overrides)[0] == expected


def test_unmeasured_detail_names_the_missing_check():
    assert _verdict(nop=None, unavailable_detail="503")[1] == "nop not measured: 503"
    assert _verdict(ref_results=(True, None, None))[1] == "1/3 reference runs measured"
    assert _verdict(ref_results=(True, True, None))[1] == "2/3 reference runs measured"


def _gate_one(env_root, suite_root, *, runs):
    return gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=runs,
        roster=None,
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
        sleep=lambda seconds: None,
    )


@pytest.mark.parametrize("mode", ["raises", "no_reward"])
def test_ungraded_untouched_and_nop_are_unavailable_after_retries(sealed_retail_single, tmp_path, monkeypatch, mode):
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.terminal_verdict import Decision, Status

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    calls = {"count": 0}

    def _ungraded(self, ep):
        calls["count"] += 1
        if mode == "raises":
            raise RuntimeError("judge 503")
        return Decision(Status.ERRORED, "judge_unavailable", "outage")

    monkeypatch.setattr(BundleReleases, "grade", _ungraded)
    report = _gate_one(env_root, suite_root, runs=2)
    task = report.tasks[0]
    assert task.untouched is None and task.nop is None
    assert task.reference == (True, True)
    assert task.verdict == "unavailable"
    assert "untouched and nop not measured" in task.detail
    assert calls["count"] == 6  # untouched + nop, first try and two retries
    assert report.unverified() is True


def test_ungraded_nop_alone_is_unavailable(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness.bundle_releases import BundleReleases

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    orig_grade = BundleReleases.grade

    def _nop_raises(self, ep):
        if self._customer is not None:  # the nop pass runs with the customer; untouched does not
            raise RuntimeError("judge 503")
        return orig_grade(self, ep)

    monkeypatch.setattr(BundleReleases, "grade", _nop_raises)
    task = _gate_one(env_root, suite_root, runs=2).tasks[0]
    assert task.untouched == 0.0
    assert task.nop is None
    assert task.verdict == "unavailable"


def _ref_runs_failing(monkeypatch, failing: set[int]):
    from fi.alk.harness.bundle_releases import BundleReleases

    orig_grade_parts = BundleReleases.grade_parts
    seen = {"run": 0}

    def _grade_parts(self, ep):
        seen["run"] += 1
        if seen["run"] in failing:
            raise RuntimeError("judge 503")
        return orig_grade_parts(self, ep)

    monkeypatch.setattr(BundleReleases, "grade_parts", _grade_parts)


def test_one_unmeasured_reference_run_is_unavailable_not_flaky(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _ref_runs_failing(monkeypatch, {2, 5, 8})  # run 2 of every attempt
    report = gates.gate_world(
        env_root,
        suite_root,
        ENV,
        runs=3,
        roster={BASE_TASK: "test"},
        customer_factory=_customer_factory,
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
        sleep=lambda seconds: None,
    )
    task = report.tasks[0]
    assert task.reference == (True, None, True)
    assert task.verdict == "unavailable"
    assert report.fatal() is False
    assert report.unverified() is True


def test_one_unmeasured_reference_run_recovers_on_retry(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _ref_runs_failing(monkeypatch, {2})  # only the first attempt loses a run
    task = _gate_one(env_root, suite_root, runs=3).tasks[0]
    assert task.reference == (True, True, True)
    assert task.verdict == "ok"


def test_rostered_test_task_with_one_unmeasured_run_exits_3_not_1(sealed_retail_single, tmp_path, monkeypatch):
    _copy_world(sealed_retail_single, tmp_path / "w")
    archive = ready.pack(tmp_path / "w")
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": hashlib.sha256(archive).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    roster_dir = tmp_path / "rosters"
    roster_dir.mkdir()
    (roster_dir / f"{ENV}.json").write_text(json.dumps({BASE_TASK: "test"}), encoding="utf-8")
    _ref_runs_failing(monkeypatch, {5, 10, 15})  # the last of five runs, on every attempt: one judge 429
    monkeypatch.setattr(gates.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)

    argv = ["--pinned", str(pinned), "--roster", str(roster_dir), "--jobs", "1", "--runs", "5"]
    code = gates.main([*argv, "--out", str(tmp_path / "out"), "--yes"])
    assert code == 3


def test_two_of_three_reference_runs_unmeasured_is_unavailable(sealed_retail_single, tmp_path, monkeypatch):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    _ref_runs_failing(monkeypatch, {2, 3, 5, 6, 8, 9})  # runs 2 and 3 of every attempt
    task = _gate_one(env_root, suite_root, runs=3).tasks[0]
    assert task.reference == (True, None, None)
    assert task.verdict == "unavailable"


def test_report_does_not_claim_a_near_duplicate_check_that_never_ran(sealed_retail_single, tmp_path):
    import dataclasses

    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    report = _gate_one(env_root, suite_root, runs=1)
    assert "near_duplicates" not in {field.name for field in dataclasses.fields(gates.GateReport)}
    assert "near_duplicates" not in dataclasses.asdict(report)


def _pinned_single_world(tmp_path, monkeypatch, archive: bytes) -> Path:
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.ready-environments.v1",
                "download_url": "file://local/",
                "environments": [
                    {
                        "name": ENV,
                        "archive": ready.archive_name(ENV),
                        "size": len(archive),
                        "sha256": hashlib.sha256(archive).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gates, "_download_archive", lambda url: archive)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_API_KEY", "test-key")
    monkeypatch.setattr(gates.StageCustomer, "for_scenario", staticmethod(_customer_factory))
    monkeypatch.setattr(gates, "judge_sub_goal", _pass_judge)
    monkeypatch.setattr(gates, "judge_sub_goals_jointly", _pass_joint_judge)
    return pinned


@pytest.mark.parametrize("crash", [False, True])
def test_unpacked_worlds_are_removed_after_every_run(sealed_retail_single, tmp_path, monkeypatch, crash):
    import tempfile

    _copy_world(sealed_retail_single, tmp_path / "w")
    pinned = _pinned_single_world(tmp_path, monkeypatch, ready.pack(tmp_path / "w"))
    temp_root = tmp_path / "temp-root"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    if crash:

        def _boom(*args, **kwargs):
            raise RuntimeError("summary write failed")

        monkeypatch.setattr(gates, "_format_summary", _boom)
    argv = ["--pinned", str(pinned), "--jobs", "1", "--runs", "1", "--out", str(tmp_path / "out"), "--yes"]
    if crash:
        with pytest.raises(RuntimeError):
            gates.main(argv)
    else:
        assert gates.main(argv) == 0
    assert list(temp_root.glob("alk-gates-*")) == []


@pytest.mark.parametrize("verdict", ["flaky", "check_broken"])
def test_exemption_for_a_fatal_verdict_on_a_test_task_is_refused(sealed_retail_single, tmp_path, verdict):
    env_root, suite_root = _copy_world(sealed_retail_single, tmp_path / "w")
    exemption = {BASE_TASK: {"verdict": verdict, "reason": "Known flaky upstream."}}
    kwargs = {
        "runs": 1,
        "customer_factory": _customer_factory,
        "judge": _pass_judge,
        "joint_judge": _pass_joint_judge,
        "exemptions": exemption,
    }
    with pytest.raises(gates.GateExemptionError, match="fatal verdict on test tasks"):
        gates.gate_world(env_root, suite_root, ENV, roster={BASE_TASK: "test"}, **kwargs)
    # The same entry on a train task is a valid exemption.
    gates.gate_world(env_root, suite_root, ENV, roster={BASE_TASK: "train"}, **kwargs)


def test_exemption_naming_an_unknown_world_exits_2(tmp_path, monkeypatch):
    exemptions = tmp_path / "exemptions.json"
    exemptions.write_text(
        json.dumps({"schema_version": "futureagi.gate-exemptions.v1", "worlds": {"no-such-world": {}}}),
        encoding="utf-8",
    )
    ok_task = gates.TaskGate(
        task="ok-task", split="train", untouched=0.0, nop=0.0, reference=(True,), judged_on_reference=(0, 0), verdict="ok"
    )
    assert _run_main_with_report(tmp_path, monkeypatch, (ok_task,), exemptions_path=exemptions) == 2


# --- weighted reward episode tests (U29-U38) and gate tests (U59-U62) -------------------


def _build_w2(sealed_retail_single: Path, dest: Path) -> tuple[Path, Path]:
    env, suite = _copy_world(sealed_retail_single, dest)
    tool = json.loads((suite / "scenarios" / BASE_FOLDER / "scenario.json").read_text(encoding="utf-8"))[
        "solution"
    ][0]["tool"]
    _add_goal(
        suite,
        {
            "name": "first_step_done",
            "what": "the first reference step ran",
            "check": (
                "def check(world, calls):\n"
                f"    return None if any(c.name == {tool!r} and c.ok for c in calls) else 'not done'\n"
            ),
        },
    )
    _set_scenario_goals(suite, ["order_cancelled_as_requested", "first_step_done"])
    return env, suite


def _play_steps(ep: Episode, steps) -> None:
    for i, step in enumerate(steps):
        ep.step(action_id=f"s{i}", tool=step.tool, arguments=dict(step.arguments))


def test_u29_unarmed_episode_grading_keys_unchanged(sealed_retail_single, tmp_path):
    from fi.alk.harness import ors_adapter
    from fi.alk.harness.bundle_releases import BundleReleases

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w29")
    releases = BundleReleases(
        [(env, suite)], judge=_pass_judge, joint_judge=_pass_joint_judge, customer=_customer_factory
    )
    try:
        task = releases.task_handles(ENV, "train")[0]
        steps = releases._releases[ENV].scenarios[task].solution
        ep = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            _play_steps(ep, steps)
            decision = releases.grade(ep)
            assert decision.weighted is None
            out = ors_adapter.terminal_output(decision, ended="completed")
            grading = out["output"]["metadata"]["futureagi_grading"]
            assert set(grading.keys()) == {
                "graded",
                "status",
                "code",
                "detail",
                "reward_definition",
                "provenance",
                "observations",
                "ended",
            }
        finally:
            ep.close()
    finally:
        releases.close()


def test_u30_u31_u32_u37_armed_full_partial_nop_and_official_parity(sealed_retail_single, tmp_path):
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.terminal_verdict import reward_for

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w30")
    releases = BundleReleases(
        [(env, suite)], judge=_pass_judge, joint_judge=_pass_joint_judge, customer=_customer_factory
    )
    try:
        task = releases.task_handles(ENV, "train")[0]
        steps = releases._releases[ENV].scenarios[task].solution

        # U30: all reference steps -> weighted 1.0 passed, official 1.0
        ep_full = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep_full)
            _play_steps(ep_full, steps)
            d_full = releases.grade(ep_full)
            assert d_full.weighted is not None
            assert d_full.weighted["value"] == 1.0
            assert d_full.weighted["reason"] == "passed"
            assert reward_for(d_full) == 1.0
        finally:
            ep_full.close()

        # U31 & U32: first step only, armed vs unarmed -> 0.25 partial, identical official decision
        ep_part_armed = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep_part_armed)
            _play_steps(ep_part_armed, steps[:1])
            d_armed = releases.grade(ep_part_armed)
            assert d_armed.weighted is not None
            assert d_armed.weighted["value"] == 0.25
            assert d_armed.weighted["reason"] == "partial"
            assert reward_for(d_armed) == 0.0
        finally:
            ep_part_armed.close()

        ep_part_plain = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            _play_steps(ep_part_plain, steps[:1])
            d_plain = releases.grade(ep_part_plain)
            assert d_plain.weighted is None
            assert d_armed.status == d_plain.status
            assert d_armed.sub_goals == d_plain.sub_goals
            assert d_armed.failure_code == d_plain.failure_code
        finally:
            ep_part_plain.close()

        # U37: do nothing -> 0.0 anchor_unmet
        ep_nop = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep_nop)
            d_nop = releases.grade(ep_nop)
            assert d_nop.weighted is not None
            assert d_nop.weighted["value"] == 0.0
            assert d_nop.weighted["reason"] == "anchor_unmet"
        finally:
            ep_nop.close()
    finally:
        releases.close()


def test_u33_armed_ungraded_has_no_weighted(sealed_retail_single, tmp_path):
    from fi.alk.harness.bundle_releases import BundleReleases

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w33")
    _set_goal(suite, "order_cancelled_as_requested", judged="Pass when the order is cancelled.")
    releases = BundleReleases(
        [(env, suite)],
        judge=_undecided_judge,
        joint_judge=_undecided_joint_judge,
        customer=_customer_factory,
    )
    try:
        task = releases.task_handles(ENV, "train")[0]
        steps = releases._releases[ENV].scenarios[task].solution
        ep = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep)
            _play_steps(ep, steps)
            d = releases.grade(ep)
            assert not d.graded
            assert d.weighted is None
        finally:
            ep.close()
    finally:
        releases.close()


def test_u34_armed_duplicate_write_zeroes_weighted(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness import bundle_releases
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.terminal_verdict import Status

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w34")
    monkeypatch.setattr(bundle_releases, "duplicate_commits", lambda log, sol: [{"action": "x"}])
    releases = BundleReleases(
        [(env, suite)], judge=_pass_judge, joint_judge=_pass_joint_judge, customer=_customer_factory
    )
    try:
        task = releases.task_handles(ENV, "train")[0]
        steps = releases._releases[ENV].scenarios[task].solution
        ep = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep)
            _play_steps(ep, steps)
            d = releases.grade(ep)
            assert d.status is Status.FAILED
            assert d.weighted is not None
            assert d.weighted["value"] == 0.0
            assert d.weighted["reason"] == "duplicate_write"
        finally:
            ep.close()
    finally:
        releases.close()


def test_u35_test_split_train_only_and_ungraded_none(sealed_retail_single, tmp_path):
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.reward_weighting import TRAIN_ONLY, no_value

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w35")
    probe = BundleReleases(
        [(env, suite)], judge=_pass_judge, joint_judge=_pass_joint_judge, customer=_customer_factory
    )
    task = probe.task_handles(ENV, "train")[0]
    probe.close()

    # Graded on test split -> no_value("train_only")
    test_rel = BundleReleases(
        [(env, suite)],
        rosters={ENV: {task: "test"}},
        judge=_pass_judge,
        joint_judge=_pass_joint_judge,
        customer=_customer_factory,
    )
    try:
        steps = test_rel._releases[ENV].scenarios[task].solution
        ep = test_rel.open_episode(ENV, split=None, index=None, task=task)
        try:
            test_rel.arm_weighted_reward(ep)
            _play_steps(ep, steps)
            d = test_rel.grade(ep)
            assert d.graded
            assert d.weighted == no_value(TRAIN_ONLY)
        finally:
            ep.close()
    finally:
        test_rel.close()

    # Ungraded on test split -> decision.weighted is None
    _set_goal(suite, "order_cancelled_as_requested", judged="Pass when the order is cancelled.")
    test_ungraded = BundleReleases(
        [(env, suite)],
        rosters={ENV: {task: "test"}},
        judge=_undecided_judge,
        joint_judge=_undecided_joint_judge,
        customer=_customer_factory,
    )
    try:
        steps = test_ungraded._releases[ENV].scenarios[task].solution
        ep = test_ungraded.open_episode(ENV, split=None, index=None, task=task)
        try:
            test_ungraded.arm_weighted_reward(ep)
            _play_steps(ep, steps)
            d = test_ungraded.grade(ep)
            assert not d.graded
            assert d.weighted is None
        finally:
            ep.close()
    finally:
        test_ungraded.close()


def test_u36_baseline_unreadable_preserves_pass(sealed_retail_single, tmp_path, monkeypatch):
    from fi.alk.harness import bundle_releases
    from fi.alk.harness.bundle_releases import BundleReleases
    from fi.alk.harness.reward_weighting import BASELINE_UNREADABLE, no_value
    from fi.alk.harness.terminal_verdict import Status

    env, suite = _build_w2(sealed_retail_single, tmp_path / "w36")

    def boom(*args, **kwargs):
        raise RuntimeError("world unreadable")

    monkeypatch.setattr(bundle_releases, "terms_at_open", boom)
    releases = BundleReleases(
        [(env, suite)], judge=_pass_judge, joint_judge=_pass_joint_judge, customer=_customer_factory
    )
    try:
        task = releases.task_handles(ENV, "train")[0]
        steps = releases._releases[ENV].scenarios[task].solution
        ep = releases.open_episode(ENV, split=None, index=None, task=task)
        try:
            releases.arm_weighted_reward(ep)
            assert ep.door.reward_unavailable == BASELINE_UNREADABLE
            _play_steps(ep, steps)
            d = releases.grade(ep)
            assert d.status is Status.PASSED
            assert d.weighted == no_value(BASELINE_UNREADABLE)
        finally:
            ep.close()
    finally:
        releases.close()


def test_u38_sandbox_server_releases_forwards_arm_weighted_reward():
    from fi.alk.harness.sandbox_server import _ServedReleases

    recorded: list[tuple[object, dict]] = []

    class _StubServed:
        def arm_weighted_reward(self, episode, **kwargs):
            recorded.append((episode, kwargs))

    wrapper = _ServedReleases()
    wrapper._loaded = _StubServed()
    sentinel = object()
    wrapper.arm_weighted_reward(sentinel, train_only=False)
    assert recorded == [(sentinel, {"train_only": False})]


def _build_w3(sealed_retail_single: Path, dest: Path) -> tuple[Path, Path]:
    env, suite = _copy_world(sealed_retail_single, dest)
    _add_goal(suite, {"name": "polite", "what": "polite", "judged": "Pass when the agent is polite."})
    _add_goal(suite, {"name": "thorough", "what": "thorough", "judged": "Pass when the agent is thorough."})
    _set_scenario_goals(suite, ["polite", "thorough"])
    return env, suite


async def _w3_judge(goal, world, calls, *, messages=(), scenario=None):
    return (True, "ok") if goal.name == "polite" else (False, "no")


async def _w3_joint_judge(goals, world, calls, *, messages=(), scenario=None):
    return {g.name: ((True, "ok") if g.name == "polite" else (False, "no")) for g in goals}


def test_u59_u60_gate_world_w3_flag_off_and_on(sealed_retail_single, tmp_path, monkeypatch):
    env, suite = _build_w3(sealed_retail_single, tmp_path / "w59")
    from fi.alk.harness.bundle_releases import BundleReleases

    arm_calls: list[dict[str, object]] = []
    real_arm = BundleReleases.arm_weighted_reward

    def _spy_arm(self, episode, **kwargs):
        arm_calls.append(dict(kwargs))
        return real_arm(self, episode, **kwargs)

    monkeypatch.setattr(BundleReleases, "arm_weighted_reward", _spy_arm)

    # U59: flag off -> arm_weighted_reward is NOT called, nop_weighted is None, verdict unchanged
    rep_off = gates.gate_world(
        env,
        suite,
        ENV,
        runs=1,
        roster=None,
        customer_factory=_customer_factory,
        judge=_w3_judge,
        joint_judge=_w3_joint_judge,
        sleep=lambda seconds: None,
    )
    assert len(rep_off.tasks) == 1
    assert rep_off.tasks[0].verdict == "not_settleable"
    assert rep_off.tasks[0].nop_weighted is None
    assert rep_off.fatal() is False
    assert arm_calls == []

    # U60: flag on -> arm_weighted_reward IS called (train_only=False), vacuous_nop_weighted, fatal() is True
    rep_on = gates.gate_world(
        env,
        suite,
        ENV,
        runs=1,
        roster=None,
        customer_factory=_customer_factory,
        judge=_w3_judge,
        joint_judge=_w3_joint_judge,
        sleep=lambda seconds: None,
        require_weighted_nop_zero=True,
    )
    assert arm_calls == [{"train_only": False}]
    assert rep_on.tasks[0].verdict == "vacuous_nop_weighted"
    assert rep_on.tasks[0].nop_weighted == 0.25
    assert rep_on.fatal() is True

    # Flag on with nop_weighted == 0.0 -> passes gate as "ok"
    ok_verdict, ok_detail = gates._task_verdict(
        untouched=0.0,
        nop=0.0,
        has_solution=True,
        has_deterministic=True,
        check_broken_detail=None,
        trainer_unsolvable_detail=None,
        ref_results=(True,),
        nop_weighted=0.0,
        require_weighted_nop_zero=True,
    )
    assert (ok_verdict, ok_detail) == ("ok", "")

    verdict, detail = gates._task_verdict(
        untouched=0.0,
        nop=0.0,
        has_solution=True,
        has_deterministic=True,
        check_broken_detail=None,
        trainer_unsolvable_detail=None,
        ref_results=(True,),
        nop_weighted=0.25,
        require_weighted_nop_zero=True,
    )
    assert verdict == "vacuous_nop_weighted"
    assert detail == "0.25"


def test_u61_verdict_nop_weighted_none_behavior():
    v1, d1 = gates._task_verdict(
        untouched=0.0,
        nop=0.0,
        has_solution=True,
        has_deterministic=True,
        check_broken_detail=None,
        trainer_unsolvable_detail=None,
        ref_results=(True,),
        nop_weighted=None,
        require_weighted_nop_zero=True,
    )
    assert (v1, d1) == ("unavailable", "weighted do-nothing reward not measured")

    v2, d2 = gates._task_verdict(
        untouched=0.0,
        nop=None,
        has_solution=True,
        has_deterministic=True,
        check_broken_detail=None,
        trainer_unsolvable_detail=None,
        ref_results=(True,),
        nop_weighted=None,
        require_weighted_nop_zero=True,
    )
    assert v2 == "unavailable"
    assert "nop not measured" in d2


def test_u62_main_passes_require_weighted_nop_zero_flag(sealed_retail_single, tmp_path, monkeypatch):
    _copy_world(sealed_retail_single, tmp_path / "w62")
    pinned = _pinned_single_world(tmp_path, monkeypatch, ready.pack(tmp_path / "w62"))
    seen: list[bool] = []

    def fake_gate_world(*args, **kwargs):
        seen.append(bool(kwargs.get("require_weighted_nop_zero")))
        return gates.GateReport(
            world=ENV,
            archive_sha256="a" * 64,
            tasks=(
                gates.TaskGate(
                    task=BASE_TASK,
                    split="train",
                    untouched=0.0,
                    nop=0.0,
                    reference=(True,),
                    judged_on_reference=(0, 0),
                    verdict="ok",
                    nop_weighted=0.0,
                ),
            ),
            kinds={},
        )

    monkeypatch.setattr(gates, "gate_world", fake_gate_world)
    rc = gates.main(
        [
            "--pinned",
            str(pinned),
            "--jobs",
            "1",
            "--runs",
            "1",
            "--out",
            str(tmp_path / "out62"),
            "--yes",
            "--require-weighted-nop-zero",
        ]
    )
    assert rc == 0
    assert seen == [True]
