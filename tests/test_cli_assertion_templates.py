"""Regression tests for fi init templates and AssertionConfig validation."""

import pytest
import yaml
from pydantic import ValidationError

from fi.cli.assertions.evaluator import AssertionEvaluator
from fi.cli.commands.run import _build_assertion_config
from fi.cli.config.defaults import RAG_TEMPLATE, SAFETY_TEMPLATE, TEMPLATES
from fi.cli.config.schema import AssertionConfig, FIEvaluationConfig


def test_all_init_templates_load_with_valid_assertions():
    for name, template_yaml in TEMPLATES.items():
        raw = yaml.safe_load(template_yaml)
        cfg = FIEvaluationConfig(**raw)
        if name == "rag":
            assert cfg.assertions is not None
            assert len(cfg.assertions) == 1
            assert cfg.assertions[0].template == "groundedness"
            assert cfg.assertions[0].conditions == ["avg_score >= 0.7"]
        elif name == "safety":
            assert cfg.assertions is not None
            assert len(cfg.assertions) == 2
            assert [a.template for a in cfg.assertions] == [
                "content_moderation",
                "toxicity",
            ]
            assert all(a.conditions == ["pass_rate >= 1.0"] for a in cfg.assertions)


def test_rag_template_assertion_warns_on_low_groundedness_score():
    cfg = FIEvaluationConfig(**yaml.safe_load(RAG_TEMPLATE))
    assertion_cfg = _build_assertion_config(cfg)
    results = {
        "eval_results": [
            {"name": "groundedness", "output": 0.2, "runtime": 10},
        ]
    }
    report = AssertionEvaluator(results, assertion_cfg).evaluate_all()

    assert report.total_assertions == 1
    assert report.warnings == 1
    assert report.failed == 0


def test_safety_template_assertions_fail_on_safety_violation():
    cfg = FIEvaluationConfig(**yaml.safe_load(SAFETY_TEMPLATE))
    assertion_cfg = _build_assertion_config(cfg)
    results = {
        "eval_results": [
            {"name": "content_moderation", "output": False, "runtime": 10},
            {"name": "toxicity", "output": False, "runtime": 12},
        ]
    }
    report = AssertionEvaluator(results, assertion_cfg).evaluate_all()

    assert report.total_assertions == 2
    assert report.failed == 2
    assert report.all_passed is False


def test_assertion_config_rejects_singular_condition_key():
    with pytest.raises(ValidationError):
        AssertionConfig(template="groundedness", condition="avg_score >= 0.7")


def test_assertion_config_rejects_empty_and_unparseable_conditions():
    with pytest.raises(ValidationError):
        AssertionConfig(template="groundedness", conditions=[])

    with pytest.raises(ValidationError):
        AssertionConfig(template="groundedness", conditions=["score >= 0.7"])

    with pytest.raises(ValidationError):
        AssertionConfig(template="content_moderation", conditions=["output == true"])
