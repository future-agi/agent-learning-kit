import asyncio
import random
from concurrent.futures import ThreadPoolExecutor

import pytest

from fi.alk.harness.hosted_scheduler import _run_phase
from fi.alk.harness.scenario_source import _compile_entry
from fi.alk.harness.world.observation import ObservationWorld
from fi.alk.harness.world.runtime import Call


@pytest.mark.parametrize("isolated", [False, True], ids=["in-process", "worker"])
@pytest.mark.parametrize("reads_cut", [True, False], ids=["cut", "intact"])
def test_check_grades_only_complete_evidence(isolated, reads_cut):
    cut = "private" * 285 + "12345 [cut from 12000 characters]"
    call = Call("search", {"limit": 2}, result={"hits": cut})
    call.truncated = True
    # The same marker in an unflagged record is ordinary text.
    calls = (call, Call("log", {}, result=cut))
    predicate = (
        "isinstance(calls[0].result['hits'], list)"
        if reads_cut
        else "calls[0].name == 'search' and calls[0].ok and calls[0].arguments['limit'] == 2 "
        "and calls[1].result.startswith('private')"
    )
    check = _compile_entry(
        f"def check(world, calls):\n    return {predicate}",
        label="fixture",
        entry="check",
    )
    world = ObservationWorld(0, random.Random(0)).read_only() if isolated else object()
    with ThreadPoolExecutor(1) as executor:
        outcome = asyncio.run(
            _run_phase(
                check, world, calls, timeout=15, phase="check", executor=executor
            )
        )
    assert outcome.failure is None
    if reads_cut:
        assert outcome.unmeasured, outcome
        assert "private" not in outcome.unmeasured
    else:
        assert outcome.value is True
        assert outcome.unmeasured is None


def test_check_can_count_call_with_unencodable_arguments_but_not_grade_them():
    from fi.alk.harness.check_evidence import check_calls
    from fi.alk.harness.world.handler_child import answered
    from fi.alk.harness.world_door import EvidenceUnavailable

    missing = "the tracer could not encode this value"
    call = Call("search", {"raw": missing}, result=missing, truncated=True)
    with check_calls([call]) as calls:
        assert len(answered(calls, "search")) == 1
    with pytest.raises(EvidenceUnavailable):
        with check_calls([call]) as calls:
            # A broad exception handler in a check must not turn a missing value into a verdict.
            try:
                answered(calls, "search", limit=2)
            except Exception:
                pass


def test_check_cannot_grade_cut_error_detail():
    from fi.alk.harness.check_evidence import check_calls
    from fi.alk.harness.world_door import EvidenceUnavailable

    call = Call(
        "search",
        {},
        ok=False,
        error="{'reason': 'private [cut from 12000 characters]'}",
        truncated=True,
    )
    with pytest.raises(EvidenceUnavailable) as exc:
        with check_calls([call]) as calls:
            assert calls[0].ok is False
            _ = calls[0].error
    assert "private" not in str(exc.value)
