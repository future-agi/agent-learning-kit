"""Tests for shipped `alk env` templates (`python`, `cua`, `agent`), skill files, and SDK docs."""

from __future__ import annotations

import json
import os
import re
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.cli import main as alk_main
from fi.alk.envkit.certify import (
    CERTIFICATE_FILENAME,
    CERTIFICATION_SCHEMA_VERSION,
    ENVIRONMENT_RELEASE_ARCHIVE,
    EXIT_CERTIFIED,
    PREVIEW_FILENAME,
    PUBLIC_SUITE_RELEASE_ARCHIVE,
    SUITE_RELEASE_ARCHIVE,
    CertificationStatus,
)
from fi.alk.envkit.cli import (
    SKILL_DESTINATIONS,
    SKILL_PATH,
    DoctorCheckStatus,
    EnvTemplate,
    build_serve_app,
)
from fi.alk.envkit.files import select
from fi.alk.envkit.host import IsolationMode
from fi.alk.envkit.manifest import load_manifest
from fi.alk.envkit.package import pack

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCS_PATH = _REPO_ROOT / "docs" / "env-sdk.md"
_INTERNAL_TICKET_PATTERN = re.compile(r"\bTH-\d{4,}\b")
_PULL_REQUEST_NUMBER_PATTERN = re.compile(r"(?<![\w/])#\d{3,}\b")

_MODEL_KEY_NAMES = (
    "AGENTCC_API_KEY",
    "AGENTCC_HARNESS_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "VERTEX_API_KEY",
)

_TEMPLATE_WITHHELD_MARKERS: dict[str, tuple[bytes, ...]] = {
    "python": (
        b"PARCEL-DESK-HELD-TEST-",
        b"PARCEL-DESK-HELD-TEST-0000",
        b"PARCEL-DESK-HELD-TEST-0009",
        b"test-000",
        b"test-009",
    ),
    "cua": (
        b"CUA-HELD-AUDIT-CODE-88421",
        b"test-escalate-card",
        b"test_escalate_card",
    ),
    "agent": (
        b"AGENT-BUNDLE-HELD-ORACLE-77319",
        b"AGENT-BUNDLE-SOLUTION-ORACLE-55208",
    ),
}


@pytest.fixture(autouse=True)
def _isolated_no_model_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use process isolation locally and guarantee zero model API keys exist in the environment."""
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    for key in _MODEL_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)


def _run_alk(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    exit_code = alk_main(argv)
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if text.startswith("{"):
        return json.loads(text)
    marker = stdout.find("\n{")
    if marker >= 0:
        return json.loads(stdout[marker + 1 :])
    raise AssertionError(f"Expected JSON object in stdout, got: {stdout!r}")


def _assert_bytes_absent_from_tar_gz(
    archive_path: Path,
    markers: tuple[bytes, ...],
) -> None:
    raw_archive = archive_path.read_bytes()
    for marker in markers:
        assert marker not in raw_archive, (
            f"Withheld marker {marker!r} appeared in raw archive {archive_path.name}"
        )
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            for marker in markers:
                assert marker not in member.name.encode("utf-8"), (
                    f"Withheld marker {marker!r} appeared in member path {member.name!r} of {archive_path.name}"
                )
            if member.isfile():
                extracted = archive.extractfile(member)
                assert extracted is not None
                content = extracted.read()
                for marker in markers:
                    assert marker not in content, (
                        f"Withheld marker {marker!r} leaked into {archive_path.name}:{member.name}"
                    )


def _assert_bytes_absent_from_dir(
    directory: Path,
    markers: tuple[bytes, ...],
) -> None:
    for file_path in sorted(directory.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(directory).as_posix()
        content = file_path.read_bytes()
        for marker in markers:
            assert marker not in rel.encode("utf-8"), (
                f"Withheld marker {marker!r} appeared in path {rel!r} under {directory}"
            )
            assert marker not in content, (
                f"Withheld marker {marker!r} leaked into {directory}/{rel}"
            )


def _assert_withheld_absent_everywhere(
    package_dir: Path,
    certify_out: Path,
    packed_dir: Path,
    markers: tuple[bytes, ...],
) -> None:
    manifest = load_manifest(package_dir)
    selection = select(package_dir, manifest)

    # 1. File selection for environment archive, public suite, and preview.
    for group_name, decisions in (
        ("environment_files", selection.environment_files),
        ("public_suite_files", selection.public_suite_files),
        ("preview_files", selection.preview_files),
    ):
        for decision in decisions:
            raw = decision.source_path.read_bytes()
            for marker in markers:
                assert marker not in decision.path.encode("utf-8"), (
                    f"Withheld marker {marker!r} in {group_name} path {decision.path!r}"
                )
                assert marker not in raw, (
                    f"Withheld marker {marker!r} in {group_name} file {decision.path!r}"
                )

    # 2. Packed environment archive (envkit.package.pack).
    packed = pack(package_dir, packed_dir)
    assert packed.environment_archive_path is not None
    _assert_bytes_absent_from_tar_gz(packed.environment_archive_path, markers)

    # 3. Certified environment archive, public suite, preview, and bundle outputs when emitted.
    env_archive = certify_out / ENVIRONMENT_RELEASE_ARCHIVE
    if env_archive.is_file():
        _assert_bytes_absent_from_tar_gz(env_archive, markers)

    pub_archive = certify_out / PUBLIC_SUITE_RELEASE_ARCHIVE
    if pub_archive.is_file():
        _assert_bytes_absent_from_tar_gz(pub_archive, markers)

    pub_dir = certify_out / "public_suite"
    if pub_dir.is_dir():
        _assert_bytes_absent_from_dir(pub_dir, markers)

    preview_path = certify_out / PREVIEW_FILENAME
    if preview_path.is_file():
        preview_bytes = preview_path.read_bytes()
        for marker in markers:
            assert marker not in preview_bytes, (
                f"Withheld marker {marker!r} leaked into {preview_path}"
            )

    bundle_dir = certify_out / "bundle"
    if bundle_dir.is_dir():
        _assert_bytes_absent_from_dir(bundle_dir, markers)


def test_skill_file_exists_and_is_canonical() -> None:
    assert SKILL_PATH.is_file()
    content = SKILL_PATH.read_text(encoding="utf-8")
    assert "name: alk-env" in content
    assert "Done means `alk env certify` exits 0." in content
    assert _INTERNAL_TICKET_PATTERN.search(content) is None
    assert _PULL_REQUEST_NUMBER_PATTERN.search(content) is None


@pytest.mark.parametrize("template", ["python", "cua", "agent"])
def test_init_writes_identical_skill_in_three_places(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    template: str,
) -> None:
    target = tmp_path / f"env_{template}"
    exit_code, stdout, _stderr = _run_alk(
        ["env", "init", str(target), "--template", template],
        capsys,
    )
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["status"] == "initialized"
    assert payload["template"] == template

    expected_bytes = SKILL_PATH.read_bytes()
    assert len(SKILL_DESTINATIONS) == 3
    for relative_dest in SKILL_DESTINATIONS:
        dest_file = target / relative_dest
        assert dest_file.is_file(), f"Missing skill destination {relative_dest}"
        assert dest_file.read_bytes() == expected_bytes


@pytest.mark.parametrize("template", ["python", "cua", "agent"])
def test_template_round_trip_init_doctor_test_certify_and_withheld_exclusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    template: str,
) -> None:
    assert all(key not in os.environ for key in _MODEL_KEY_NAMES)
    monkeypatch.chdir(tmp_path)

    target = tmp_path / f"pkg_{template}"
    cert_out = tmp_path / f"out_{template}"
    packed_dir = tmp_path / f"packed_{template}"

    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", template],
        capsys,
    )
    assert init_code == 0

    doctor_code, doctor_out, doctor_err = _run_alk(
        ["env", "doctor", str(target)],
        capsys,
    )
    assert doctor_code == 0, f"doctor failed for {template}: {doctor_out}\n{doctor_err}"

    test_code, test_out, test_err = _run_alk(
        ["env", "test", str(target)],
        capsys,
    )
    assert test_code == EXIT_CERTIFIED, (
        f"alk env test failed for {template}: {test_out}\n{test_err}"
    )
    test_cert = _parse_json_stdout(test_out)
    assert test_cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert test_cert["status"] == "certified"

    certify_code, certify_out, certify_err = _run_alk(
        ["env", "certify", str(target), "--out", str(cert_out)],
        capsys,
    )
    assert certify_code == EXIT_CERTIFIED, (
        f"alk env certify --out failed for {template}: {certify_out}\n{certify_err}"
    )
    certificate: dict[str, Any] = _parse_json_stdout(certify_out)
    assert certificate["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert certificate["status"] == "certified"
    assert (cert_out / CERTIFICATE_FILENAME).is_file()

    if template == "agent":
        assert certificate["runtime_kind"] == "process_bundle"
        assert str(certificate["releases"]["environment"]).startswith("sha256:")
        check_statuses = {
            check["id"]: check["status"] for check in certificate["checks"]
        }
        assert check_statuses["C1"] == "passed"
        assert check_statuses["C4"] == "passed"
        assert (cert_out / "bundle" / "manifest.json").is_file()
        assert not (cert_out / "bundle" / "verifier").exists()
        assert not (cert_out / "bundle" / "solution").exists()

    # Plain `alk env certify DIR` (without --out) must also exit 0.
    plain_target = tmp_path / f"plain_{template}"
    plain_init_code, _, _ = _run_alk(
        ["env", "init", str(plain_target), "--template", template],
        capsys,
    )
    assert plain_init_code == 0
    plain_code, plain_out, plain_err = _run_alk(
        ["env", "certify", str(plain_target)],
        capsys,
    )
    assert plain_code == EXIT_CERTIFIED, (
        f"plain alk env certify failed for {template}: {plain_out}\n{plain_err}"
    )
    plain_cert = _parse_json_stdout(plain_out)
    assert plain_cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert plain_cert["status"] == "certified"

    _assert_withheld_absent_everywhere(
        target,
        cert_out,
        packed_dir,
        _TEMPLATE_WITHHELD_MARKERS[template],
    )


@pytest.mark.parametrize(
    "template",
    [
        EnvTemplate.PYTHON.value,
        EnvTemplate.CUA.value,
        EnvTemplate.AGENT.value,
    ],
)
def test_templates_pass_init_doctor_test_and_certify_with_handler_isolation_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    template: str,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    assert "ALK_HANDLER_ISOLATION" not in os.environ
    assert all(key not in os.environ for key in _MODEL_KEY_NAMES)
    monkeypatch.chdir(tmp_path)

    target = tmp_path / f"unset_pkg_{template}"
    cert_out = tmp_path / f"unset_out_{template}"

    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", template],
        capsys,
    )
    assert init_code == 0
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    doctor_code, doctor_out, doctor_err = _run_alk(
        ["env", "doctor", str(target)],
        capsys,
    )
    assert doctor_code == 0, f"doctor failed for {template}: {doctor_out}\n{doctor_err}"
    doctor_payload = _parse_json_stdout(doctor_out)
    assert doctor_payload["status"] == DoctorCheckStatus.PASSED.value
    assert doctor_payload["checks"]["isolation"]["status"] == DoctorCheckStatus.PASSED.value
    assert doctor_payload["checks"]["isolation"]["mode"] == IsolationMode.PROCESS.value
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    test_code, test_out, test_err = _run_alk(
        ["env", "test", str(target)],
        capsys,
    )
    assert test_code == EXIT_CERTIFIED, (
        f"alk env test failed for {template}: {test_out}\n{test_err}"
    )
    test_cert = _parse_json_stdout(test_out)
    assert test_cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert test_cert["status"] == CertificationStatus.CERTIFIED.value
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    certify_code, certify_out, certify_err = _run_alk(
        ["env", "certify", str(target), "--out", str(cert_out)],
        capsys,
    )
    assert certify_code == EXIT_CERTIFIED, (
        f"alk env certify --out failed for {template}: {certify_out}\n{certify_err}"
    )
    certificate = _parse_json_stdout(certify_out)
    assert certificate["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert certificate["status"] == CertificationStatus.CERTIFIED.value
    assert (cert_out / CERTIFICATE_FILENAME).is_file()
    assert "ALK_HANDLER_ISOLATION" not in os.environ


def test_cua_template_serve_passes_with_handler_isolation_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    target = tmp_path / "unset_cua_serve"
    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", EnvTemplate.CUA.value],
        capsys,
    )
    assert init_code == 0
    assert "ALK_HANDLER_ISOLATION" not in os.environ

    handle = build_serve_app(target)
    try:
        assert "ALK_HANDLER_ISOLATION" not in os.environ
        assert handle.environments == ("deskboard_site",)
        headers = {
            "X-Api-Key": handle.api_key,
            "X-Secret-Key": handle.secret_key,
        }
        with fastapi_testclient.TestClient(handle.app) as client:
            assert os.environ.get("ALK_HANDLER_ISOLATION") == IsolationMode.PROCESS.value
            create_response = client.post(
                "/batch/create",
                headers=headers,
                json={
                    "items": [
                        {
                            "env_name": "deskboard_site",
                            "split": "train",
                            "index": 0,
                        }
                    ]
                },
            )
            assert create_response.status_code == 200, create_response.text
            created = create_response.json()["results"][0]
            assert created["ok"] is True

            call_response = client.post(
                "/batch/call",
                headers=headers,
                json={
                    "calls": [
                        {
                            "session_id": created["sid"],
                            "name": "board_list_cards",
                            "input": {"column": "Work"},
                        }
                    ]
                },
            )
            assert call_response.status_code == 200, call_response.text
            called = call_response.json()["results"][0]
            assert called["ok"] is True
        assert "ALK_HANDLER_ISOLATION" not in os.environ
    finally:
        handle.close()
    assert "ALK_HANDLER_ISOLATION" not in os.environ


def test_python_template_is_parcel_desk_50_tasks_f1_round_trip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "parcel_desk"
    cert_out = tmp_path / "parcel_out"

    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", "python"],
        capsys,
    )
    assert init_code == 0

    manifest = load_manifest(target)
    assert manifest.name == "@acme/parcel-desk"
    assert manifest.version == "1.0.0"
    assert manifest.splits.train == 40
    assert manifest.splits.test == 10
    assert (target / "pyproject.toml").is_file()
    assert (target / "NOTICE").is_file()
    assert (target / "src" / "parcel_desk" / "world.py").is_file()
    assert (target / "src" / "parcel_desk" / "held" / "tasks.py").is_file()
    assert (target / "src" / "parcel_desk" / "held" / "verify.py").is_file()

    pyproject_text = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert 'fi.alk.environments' in pyproject_text
    assert 'parcel_desk = "parcel_desk"' in pyproject_text
    assert '"alk-env.toml" = "parcel_desk/alk-env.toml"' in pyproject_text

    test_code, _, _ = _run_alk(["env", "test", str(target)], capsys)
    assert test_code == EXIT_CERTIFIED

    certify_code, certify_out, _ = _run_alk(
        ["env", "certify", str(target), "--out", str(cert_out)],
        capsys,
    )
    assert certify_code == EXIT_CERTIFIED
    cert = json.loads(certify_out)
    assert cert["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert cert["status"] == "certified"
    assert cert["sample"]["checked"] == 50
    assert cert["sample"]["total"] == 50
    assert {check["id"]: check["status"] for check in cert["checks"]} == {
        f"C{index}": "passed" for index in range(1, 9)
    }
    assert (cert_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (cert_out / SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PREVIEW_FILENAME).is_file()

    preview = json.loads((cert_out / PREVIEW_FILENAME).read_text(encoding="utf-8"))
    assert len(preview["tasks"]) == 40
    assert preview["withheld"]["test_tasks"] == 10


def test_cua_template_has_one_page_site_layout_and_full_checks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "deskboard"
    cert_out = tmp_path / "deskboard_out"

    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", "cua"],
        capsys,
    )
    assert init_code == 0

    for rel in (
        "alk-env.toml",
        "NOTICE",
        "site.json",
        "site/index.html",
        "site/app.js",
        "site/styles.css",
        "environment.json",
        "tools.json",
        "policy.json",
        "world.sql",
        "suite/simulator_prompt.md",
        "suite/sub_goals.json",
        "suite/splits.json",
        "suite/policy_profile.json",
    ):
        assert (target / rel).is_file(), f"Missing CUA template file {rel}"

    certify_code, certify_out, _ = _run_alk(
        ["env", "certify", str(target), "--out", str(cert_out)],
        capsys,
    )
    assert certify_code == EXIT_CERTIFIED
    cert = json.loads(certify_out)
    assert {check["id"]: check["status"] for check in cert["checks"]} == {
        f"C{index}": "passed" for index in range(1, 9)
    }
    assert (cert_out / ENVIRONMENT_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PUBLIC_SUITE_RELEASE_ARCHIVE).is_file()
    assert (cert_out / PREVIEW_FILENAME).is_file()


def test_agent_template_has_expected_bundle_v2_layout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "agent_bundle"

    init_code, _, _ = _run_alk(
        ["env", "init", str(target), "--template", "agent"],
        capsys,
    )
    assert init_code == 0

    manifest = load_manifest(target)
    assert manifest.name == "@acme/agent-bundle"
    assert manifest.kind.value == "bundle_v2"
    assert manifest.bundle is not None
    assert manifest.bundle.root == "authoring"

    for rel in (
        "alk-env.toml",
        "NOTICE",
        "source/server.py",
        "authoring/contract.json",
        "authoring/sub_goals.json",
        "authoring/world.sqlite",
        "authoring/generic-harness/source-model.json",
        "authoring/generic-harness/world-ir.json",
        "verifier/held_oracle.json",
        "solution/reference_notes.txt",
    ):
        assert (target / rel).is_file(), f"Missing agent template file {rel}"


def test_env_sdk_docs_exist_and_cover_core_topics() -> None:
    assert _DOCS_PATH.is_file()
    text = _DOCS_PATH.read_text(encoding="utf-8")
    assert len(text.strip()) > 500
    for required_term in (
        "fi.alk.extensions",
        "fi.simulate.registry",
        "alk-env.toml",
        "python_wheel",
        "release_pair",
        "harbor",
        "corpus",
        "bundle_v2",
        "withheld",
        "Apache-2.0",
        "LicenseRef-Proprietary",
        "CC-BY-NC-4.0",
        "ALK_HANDLER_ISOLATION",
        "alk env init",
        "alk env doctor",
        "alk env test",
        "alk env certify",
        "alk env serve",
        "alk env list",
        "AGENTS.md",
        ".claude/skills/alk-env/SKILL.md",
        ".cursor/rules/alk-env.mdc",
    ):
        assert required_term in text, f"docs/env-sdk.md missing topic {required_term!r}"
    assert _INTERNAL_TICKET_PATTERN.search(text) is None
    assert _PULL_REQUEST_NUMBER_PATTERN.search(text) is None
