"""EvalResult as saved data: asdict(), vars(), print() and pickle show ``passed``."""

from __future__ import annotations

import copy
import dataclasses
import gc
import inspect
import pickle

import pytest

from fi.evals import EvalResult, evaluate
from fi.evals.core import result as result_module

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


@pytest.mark.parametrize("result, passed", [
    (EvalResult("x", score=0.9), True), (EvalResult("x", score=0.9, passed=False), False),
], ids=["derived", "given"])
def test_replace_hands_the_verdict_on_unless_passed_is_none(result, passed):
    rescored = dataclasses.replace(result, score=0.2)
    assert (rescored.passed, rescored.explicit_passed) == (passed, passed)

    derived = dataclasses.replace(result, score=0.2, passed=None)
    assert (derived.passed, derived.explicit_passed) == (False, None)


def test_the_constructor_and_the_schema_show_the_fields():
    pydantic = pytest.importorskip("pydantic")

    assert list(inspect.signature(EvalResult).parameters) == FIELDS
    # Everything else here is refused by some readers, for example an InitVar.
    assert list(EvalResult.__dataclass_fields__) == FIELDS
    for mode in ("validation", "serialization"):
        assert list(pydantic.TypeAdapter(EvalResult).json_schema(mode=mode)["properties"]) == FIELDS


def test_a_failed_result_stays_failed_when_a_library_reads_its_saved_data():
    saved = dataclasses.asdict(EvalResult("x", score=0.2))
    # What dacite does: every declared name in order, with its default when it was not saved.
    values = {f.name: saved.get(f.name, f.default) for f in EvalResult.__dataclass_fields__.values()}

    assert EvalResult(**values).passed is False
    assert EvalResult(**values) == EvalResult("x", score=0.2)


@pytest.mark.parametrize("library", ["dacite", "msgspec"])
def test_libraries_read_and_write_the_result(library):
    module = pytest.importorskip(library)
    result = EvalResult("x", score=0.2)
    saved = dataclasses.asdict(result)

    read = module.from_dict(EvalResult, saved) if library == "dacite" else module.convert(saved, EvalResult)
    assert read == result
    assert read.passed is False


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

    class Noting:
        def __post_init__(self):
            super().__post_init__()
            self.note = f"{self.eval_name}: {self.passed}"

    class Mixed(Noting, EvalResult):
        pass

    assert Noted("x", score=0.9).note == "x: True"
    assert dataclasses.replace(Noted("x", score=0.9), score=0.2, passed=None).note == "x: False"
    assert Scaled("x", percent=20).note == "x: False"
    assert Mixed("x", score=0.2).note == "x: False"


@dataclasses.dataclass(slots=True)
class Slotted(EvalResult):
    team: str = ""
    size: dataclasses.InitVar[int] = 0

    def __post_init__(self, size):
        super(Slotted, self).__post_init__()
        self.team += "!" * size


class PlainSlot(EvalResult):
    __slots__ = ("team",)

    def __init__(self, eval_name, score, team):
        super().__init__(eval_name, score)
        self.team = team


class OwnState(EvalResult):
    team = "none"

    def __setstate__(self, state):
        self.__dict__.update(state, team="read")


@pytest.mark.parametrize("make, team", [
    (lambda: Slotted("x", 0.2, team="a", size=1), "a!"),
    (lambda: PlainSlot("x", 0.2, "a"), "a"),
    (lambda: OwnState("x", 0.2), "read"),
], ids=["slots=True", "__slots__", "__setstate__"])
def test_a_class_built_on_the_result_is_copied_by_its_own_rules(make, team):
    result = make()
    again = [pickle.loads(pickle.dumps(result, protocol)) for protocol in range(2, pickle.HIGHEST_PROTOCOL + 1)]

    for copied in (*again, copy.copy(result), copy.deepcopy(result)):
        assert (copied.eval_name, copied.passed, copied.team) == ("x", False, team)


@pytest.mark.parametrize("base", [Exception, dict])
def test_a_result_can_share_a_class_with_a_builtin_type(base):
    class Joined(EvalResult, base):
        pass

    assert Joined("x", score=0.2).passed is False
    assert Joined("x", score=0.2).explicit_passed is None


def test_a_result_that_is_gone_leaves_no_mark_behind():
    results = [EvalResult("x", score=0.9) for _ in range(100)]
    ids = {id(result) for result in results}
    assert ids <= set(result_module._BY_CUTOFF)

    del results
    gc.collect()
    assert not ids & set(result_module._BY_CUTOFF)


def test_match_reads_the_fields_in_constructor_order():
    match EvalResult("x", 0.9, False, "why"):
        case EvalResult(name, score, passed, reason):
            assert (name, score, passed, reason) == ("x", 0.9, False, "why")
        case _:
            pytest.fail("the positional pattern does not match")
