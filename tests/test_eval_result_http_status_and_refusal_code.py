from unittest.mock import MagicMock
import pytest
import requests

from fi.evals.evaluator import Evaluator


def _make_evaluator():
    ev = Evaluator.__new__(Evaluator)
    ev._base_url = "https://api.example.test"
    ev._default_timeout = 30
    return ev


def test_get_eval_result_raises_on_http_error_status():
    ev = _make_evaluator()
    resp = MagicMock()
    resp.status_code = 404
    resp.text = "not found"
    resp.json.return_value = {"detail": "not found"}
    resp.raise_for_status.side_effect = requests.HTTPError("404 Client Error", response=resp)
    ev.request = MagicMock(return_value=resp)

    with pytest.raises(Exception):
        ev.get_eval_result("eval-missing")


def test_refresh_eval_execution_raises_on_http_error_and_exposes_refusal_code():
    ev = _make_evaluator()
    err_resp = MagicMock()
    err_resp.status_code = 400
    err_resp.text = "bad request"
    err_resp.json.return_value = {"detail": "bad request"}
    err_resp.raise_for_status.side_effect = requests.HTTPError("400 Client Error", response=err_resp)
    ev.request = MagicMock(return_value=err_resp)
    with pytest.raises(Exception):
        ev._refresh_eval_execution("eval-bad")

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {
        "status": True,
        "result": {
            "eval_status": "completed",
            "result": {
                "name": "tone",
                "output": None,
                "runtime": 1,
                "output_type": "score",
                "eval_id": "eval-123",
                "error_code": "input_too_large_not_sent",
                "skipped_step": "not_stored",
            },
        },
    }
    ev.request = MagicMock(return_value=ok_resp)
    handle = ev._refresh_eval_execution("eval-123")
    assert handle.result is not None
    assert handle.result.refusal_code == "input_too_large_not_sent"
    assert handle.result.skipped_step == "not_stored"
