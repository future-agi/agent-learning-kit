"""Regression tests for Website URL builds in authoring_entrypoint."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness import authoring_entrypoint, authoring_runtime_validation
from fi.alk.harness.job import HarnessJob


def _website_job_json() -> str:
    job = HarnessJob.model_validate(
        {
            "job_id": "job-website-1",
            "run_id": "run-website-1",
            "execution": "hosted",
            "runtime": {"isolation": "dedicated_vm"},
            "organization_id": "org-1",
            "source": {
                "kind": "website",
                "website": {
                    "url": "https://docs.example.com/start",
                    "mode": "replay",
                    "max_states": 10,
                    "capture_write_policy": "block",
                    "authorization_attested": True,
                },
            },
            "agent": {"connector": "auto"},
            "metadata": {"generic_harness_v1": True},
        }
    )
    return job.model_dump_json()


def test_agent_source_kind_returns_website_for_website_source() -> None:
    job = HarnessJob.model_validate_json(_website_job_json())
    assert authoring_entrypoint.agent_source_kind(job, None) == "website"


def test_website_job_runs_auto_even_when_await_harness_flag_is_set(
    tmp_path: Path, monkeypatch
) -> None:
    job_path = tmp_path / "job.json"
    source_dir = tmp_path / "source"
    output_dir = tmp_path / "authoring"
    source_dir.mkdir()
    output_dir.mkdir()
    job_path.write_text(_website_job_json(), encoding="utf-8")

    auto_calls: list[SimpleNamespace] = []
    validation_calls: list[dict[str, object]] = []

    async def fake_auto(namespace) -> int:
        auto_calls.append(namespace)
        return 0

    def fail_await_harness(_output: Path) -> int:
        raise AssertionError("_await_harness must not be called for website jobs")

    async def fake_validate_and_repair(*_args, **kwargs):
        validation_calls.append(dict(kwargs))
        return SimpleNamespace(drivable=None)

    monkeypatch.setattr(authoring_entrypoint, "_auto", fake_auto)
    monkeypatch.setattr(authoring_entrypoint, "_await_harness", fail_await_harness)
    monkeypatch.setattr(
        authoring_entrypoint, "initialize_hosted_compose", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_load_provider_import_profile", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_starting_environment_failure", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_runtime_validation, "validate_and_repair", fake_validate_and_repair
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_prove_scenarios", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        authoring_entrypoint, "_write_rl_serve_data", lambda *_a, **_k: None
    )

    rc = authoring_entrypoint.main(
        [
            str(job_path),
            "--source",
            str(source_dir),
            "--output",
            str(output_dir),
            "--await-harness",
        ]
    )

    assert rc == 0
    assert len(auto_calls) == 1
    assert auto_calls[0].kind == "website"
    assert not any(call.get("readiness_only") for call in validation_calls)
