"""ChromaFeedbackStore must round-trip a reviewer's explicit pass/fail decision."""

from fi.evals.feedback.store import ChromaFeedbackStore
from fi.evals.feedback.types import FeedbackEntry


class _FakeCollection:
    def __init__(self):
        self.ids, self.metadatas = [], []

    def add(self, ids, documents, metadatas):
        for meta in metadatas:
            # ChromaDB rejects None metadata values.
            assert all(v is not None for v in meta.values()), meta
        self.ids += ids
        self.metadatas += metadatas

    def count(self):
        return len(self.ids)

    def get(self, limit=100):
        return {"ids": self.ids[:limit], "metadatas": self.metadatas[:limit]}

    def query(self, query_texts, n_results):
        return {"ids": [self.ids[:n_results]], "metadatas": [self.metadatas[:n_results]]}


def _store():
    store = ChromaFeedbackStore.__new__(ChromaFeedbackStore)
    collection = _FakeCollection()
    store._get_collection = lambda name: collection
    return store, collection


def test_explicit_pass_fail_survives_round_trip():
    store, _ = _store()
    store.add(FeedbackEntry(eval_name="m", original_score=0.8, original_passed=True,
                            correct_passed=False, correct_reason="wrong", tags=["t"]))
    store.add(FeedbackEntry(eval_name="m", original_score=0.2, original_passed=False,
                            correct_passed=True))
    store.add(FeedbackEntry(eval_name="m", correct_reason="note only"))

    for entries in (store.get_by_metric("m"), store.query_similar("m", "x", n_results=5)):
        a, b, c = entries
        assert (a.original_passed, a.correct_passed, a.tags) == (True, False, ["t"])
        assert (b.original_passed, b.correct_passed) == (False, True)
        assert (c.original_score, c.original_passed, c.correct_passed, c.correct_score) == (None, None, None, None)


def test_legacy_rows_without_pass_fail_read_as_unset():
    store, collection = _store()
    collection.ids.append("old")
    collection.metadatas.append({"metric_name": "m", "original_score": 0.5, "correct_score": -1.0,
                                 "correct_reason": "", "inputs_json": "{}", "original_reason": "",
                                 "created_at": "2026-01-01T00:00:00+00:00"})
    (entry,) = store.get_by_metric("m")
    assert entry.correct_passed is None and entry.correct_score is None and entry.tags == []
    assert entry.created_at.year == 2026


def test_calibration_uses_persisted_fail_decision():
    store, _ = _store()
    for score, passed in [(0.9, False), (0.85, False), (0.3, True), (0.2, True)]:
        store.add(FeedbackEntry(eval_name="m", original_score=score, correct_passed=passed))
    entries = store.get_by_metric("m")
    assert [e.correct_passed for e in entries] == [False, False, True, True]
