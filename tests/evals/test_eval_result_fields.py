"""EvalResult as saved data: asdict(), vars(), print() and pickle show ``passed``."""

from __future__ import annotations

import copy
import dataclasses
import pickle

import pytest

from fi.evals import EvalResult, evaluate

FIELDS = [
    "eval_name", "score", "passed", "reason", "latency_ms", "status", "error", "metadata", "usage",
]

# pickle.dumps(EvalResult("contains", 0.9, reason="found"), 0), written by agent-learning-kit 0.3.9.
SAVED_BY_0_3_9 = (
    b"ccopy_reg\n_reconstructor\np0\n(cfi.evals.core.result\nEvalResult\np1\nc__builtin__\nobject\n"
    b"p2\nNtp3\nRp4\n(dp5\nVeval_name\np6\nVcontains\np7\nsVscore\np8\nF0.9\nsVpassed\np9\nI01\n"
    b"sVreason\np10\nVfound\np11\nsVlatency_ms\np12\nF0.0\nsVstatus\np13\nVcompleted\np14\n"
    b"sVerror\np15\nNsVmetadata\np16\n(dp17\nsb."
)


def test_a_result_shows_its_verdict_as_passed():
    result = evaluate("contains", output="hello world", keyword="world")

    assert [f.name for f in dataclasses.fields(result)] == FIELDS
    assert list(dataclasses.asdict(result)) == FIELDS
    assert sorted(vars(result)) == sorted(FIELDS)
    assert dataclasses.asdict(result)["passed"] is True
    assert vars(result)["passed"] is True
    assert "score=1.0, passed=True, reason=" in repr(result)
    assert "_passed" not in repr(result)


@pytest.mark.parametrize("result", [
    EvalResult("x", score=0.9), EvalResult("x", score=0.9, passed=False), EvalResult("x", error="stopped"),
], ids=["derived", "given", "no verdict"])
def test_a_result_can_be_built_again_from_its_saved_data(result):
    assert EvalResult(**dataclasses.asdict(result)) == result
    assert EvalResult(**vars(result)) == result


def test_saved_data_follows_a_verdict_that_is_assigned_or_replaced():
    result = EvalResult("x", score=0.9)
    copied = dataclasses.replace(result, passed=False)
    result.passed = False

    assert dataclasses.asdict(copied)["passed"] is False
    assert dataclasses.asdict(result)["passed"] is False
    assert copied == result
    assert copied != EvalResult("x", score=0.9)


@pytest.mark.parametrize("changes", [
    {}, {"eval_name": "y"}, {"eval_name": "y", "score": 0.8}, {"metadata": {"a": 1}, "score": 0.8},
], ids=lambda changes: "+".join(changes) or "nothing")
def test_replace_tells_a_given_verdict_from_a_copied_one(changes):
    derived = EvalResult("x", score=0.9)
    explicit = EvalResult("x", score=0.9, passed=True)

    assert dataclasses.replace(derived, **changes).explicit_passed is None
    assert dataclasses.replace(explicit, **changes).explicit_passed is True
    for verdict in (True, False):
        # The verdict counts as given wherever it stands among the changes.
        for given in ({**changes, "passed": verdict}, {"passed": verdict, **changes}):
            assert dataclasses.replace(derived, **given).explicit_passed is verdict
            assert dataclasses.replace(explicit, **given).passed is verdict


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
@pytest.mark.parametrize("passed, explicit", [(None, None), (True, True), (False, False)])
def test_pickle_and_copy_keep_the_verdict_and_its_source(protocol, passed, explicit):
    result = EvalResult("x", score=0.9, passed=passed)

    for again in (pickle.loads(pickle.dumps(result, protocol)), copy.copy(result), copy.deepcopy(result)):
        assert again == result
        assert vars(again) == vars(result)
        assert again.explicit_passed is explicit


def test_a_result_saved_by_an_older_version_can_be_read():
    result = pickle.loads(SAVED_BY_0_3_9)

    assert result.passed is True
    assert result.explicit_passed is True
    assert result.usage is None
    assert dataclasses.asdict(result) == dataclasses.asdict(EvalResult("contains", 0.9, reason="found"))
    assert dataclasses.replace(result, passed=False).passed is False
    assert pickle.loads(pickle.dumps(result)) == result


def test_a_dataclass_built_on_the_result_takes_and_derives_passed():
    @dataclasses.dataclass
    class TeamResult(EvalResult):
        team: str = ""

    assert TeamResult("x", score=0.9, team="a").passed is True
    assert TeamResult("x", score=0.9, passed=False, team="a").passed is False
    assert dataclasses.asdict(TeamResult("x", passed=True, team="a"))["team"] == "a"


def test_a_class_built_on_the_result_keeps_its_own_post_init():
    @dataclasses.dataclass
    class Noted(EvalResult):
        note: str = ""

        def __post_init__(self):
            super().__post_init__()
            self.note = f"{self.eval_name}: {self.passed}"

    @dataclasses.dataclass
    class Scaled(Noted):
        percent: dataclasses.InitVar[int] = 0

        def __post_init__(self, percent):
            self.score = percent / 100
            super().__post_init__()

    assert Noted("x", score=0.9).note == "x: True"
    copied = dataclasses.replace(Noted("x", score=0.9), score=0.2)
    assert (copied.passed, copied.explicit_passed, copied.note) == (False, None, "x: False")
    assert dataclasses.replace(Noted("x", score=0.9, passed=True), score=0.2).passed is True
    assert Scaled("x", percent=20).note == "x: False"


def test_match_reads_the_fields_in_constructor_order():
    match EvalResult("x", 0.9, False, "why"):
        case EvalResult(name, score, passed, reason):
            assert (name, score, passed, reason) == ("x", 0.9, False, "why")
        case _:
            pytest.fail("the positional pattern does not match")
