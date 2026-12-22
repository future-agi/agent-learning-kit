"""Unit tests for bandit_scan, radon_metrics, coverage, ast_parser, and linters."""

from __future__ import annotations

import json

import pytest

from fi.evals.local.code import (
    compute_radon_metrics,
    parse_ast,
    parse_coverage_report,
    run_bandit_scan,
    run_linter,
)


def test_bandit_ast_fallback_flags_risky_calls_and_passes_clean_code() -> None:
    risky = (
        "import subprocess, yaml\n"
        "eval('1+1')\n"
        "subprocess.run('ls', shell=True)\n"
        "yaml.load('a: 1')\n"
    )
    findings = run_bandit_scan(risky, use_cli=False)
    rules = {f.rule_id for f in findings}
    assert {"B307", "B602", "B506"} <= rules

    clean = "def add(x: int, y: int) -> int:\n    return x + y\n"
    assert run_bandit_scan(clean, use_cli=False) == []


def test_radon_metrics_computes_complexity_and_mi() -> None:
    simple = "def f(x):\n    return x + 1\n"
    branchy = (
        "def g(x):\n"
        "    if x > 0 and x < 10:\n"
        "        for i in range(x):\n"
        "            if i % 2 == 0:\n"
        "                return i\n"
        "    return 0\n"
    )
    m_simple = compute_radon_metrics(simple)
    m_branchy = compute_radon_metrics(branchy)
    assert m_simple.sloc >= 2
    assert 0.0 <= m_simple.maintainability_index <= 100.0
    assert m_branchy.cyclomatic_complexity > m_simple.cyclomatic_complexity


def test_parse_coverage_report_supports_json_xml_and_empty() -> None:
    json_rep = parse_coverage_report(
        json.dumps(
            {
                "totals": {"covered_lines": 8, "num_statements": 10, "percent_covered": 80.0},
                "files": {"app.py": {"summary": {"percent_covered": 80.0}}},
            }
        )
    )
    assert json_rep.line_rate == 0.8
    assert json_rep.lines_covered == 8
    assert json_rep.per_file == {"app.py": 0.8}

    xml_rep = parse_coverage_report(
        '<coverage line-rate="0.75" branch-rate="0.5" lines-covered="15" lines-valid="20">'
        '<packages><package><classes>'
        '<class filename="svc.py" line-rate="0.75"/>'
        '</classes></package></packages></coverage>'
    )
    assert xml_rep.line_rate == 0.75
    assert xml_rep.branch_rate == 0.5
    assert xml_rep.per_file == {"svc.py": 0.75}

    empty_rep = parse_coverage_report("")
    assert empty_rep.line_rate == 0.0


def test_parse_ast_multi_language_and_invalid_syntax() -> None:
    py = parse_ast(
        "import os\nclass A:\n    pass\ndef foo():\n    return 1\n", language="python"
    )
    assert py.valid is True
    assert py.functions == ["foo"]
    assert py.classes == ["A"]
    assert py.imports == ["os"]

    bad_py = parse_ast("def broken(:\n", language="python")
    assert bad_py.valid is False
    assert bad_py.errors

    js = parse_ast(
        "import x from 'pkg';\nclass C {}\nfunction run() { return 1; }\n", language="js"
    )
    assert js.valid is True
    assert js.functions == ["run"]
    assert js.classes == ["C"]
    assert js.imports == ["pkg"]

    go = parse_ast("func Handle() {}\ntype S struct {}\n", language="go")
    assert go.valid is True
    assert go.functions == ["Handle"]
    assert go.classes == ["S"]

    rs = parse_ast("struct Item {}\nfn compute() {}\n", language="rust")
    assert rs.valid is True
    assert rs.functions == ["compute"]
    assert rs.classes == ["Item"]


def test_run_linter_parses_ruff_and_eslint_json() -> None:
    ruff_json = json.dumps(
        [{"code": "F401", "message": "unused import", "location": {"row": 1, "column": 8}}]
    )
    findings = run_linter("import os\n", linter="ruff", executor=lambda _c, _t: (1, ruff_json, ""))
    assert len(findings) == 1
    assert findings[0].code == "F401"

    eslint_json = json.dumps(
        [{"messages": [{"ruleId": "no-unused-vars", "line": 2, "column": 5, "message": "unused"}]}]
    )
    js_findings = run_linter(
        "const x = 1;\n", linter="eslint", executor=lambda _c, _t: (1, eslint_json, "")
    )
    assert len(js_findings) == 1
    assert js_findings[0].code == "no-unused-vars"

    with pytest.raises(ValueError, match="Unsupported linter"):
        run_linter("", linter="unknown")
