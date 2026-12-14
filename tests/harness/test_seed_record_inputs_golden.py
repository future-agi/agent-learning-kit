import json
from pathlib import Path

import pytest

from fi.alk.harness.authoring_entrypoint import _load_provider_import_profile
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.seed_contract import record_for


GOLDEN = Path(__file__).parent / "golden" / "seed_record_inputs"


def _expected_record(agent):
    # The pinned record exactly as record_for returns it, digests included.
    return json.loads((GOLDEN / f"{agent}_record.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("agent", ["archive", "livekit"])
@pytest.mark.parametrize("stage", ["reading", "build"])
def test_seed_record_matches_golden(agent, stage):
    inputs = json.loads((GOLDEN / f"{agent}_{stage}.json").read_text(encoding="utf-8"))
    job = HarnessJob.model_validate({
        **inputs,
        "job_id": f"job-{agent}-{stage}",
        "run_id": f"run-{agent}-{stage}",
        "execution": "hosted",
        "runtime": {"isolation": "dedicated_vm"},
    })
    profile = _load_provider_import_profile(job, secrets_path=None)
    record = record_for(job, profile)
    expected = _expected_record(agent)
    assert json.dumps(record, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert record["evals_sha256"]
    if agent == "archive":
        assert record["source"]["archive_artifact_id"]
    else:
        assert record["source"]["connector"] and record["source"]["profile_sha256"]
