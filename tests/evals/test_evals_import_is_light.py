"""``import fi.evals`` and the ``eval-cli`` commands start without the model and text libraries."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

HEAVY = ["litellm", "openai", "nltk", "rouge_score", "fi.evals.metrics"]

# Runs in a new interpreter: this one has loaded everything already.
PROBE = """
import json, sys
hosts = []
sys.addaudithook(lambda event, args: hosts.append(str(args[0])) if event == "socket.getaddrinfo" else None)
{statement}
print(json.dumps({{"loaded": [m for m in {heavy!r} if m in sys.modules], "hosts": hosts}}))
"""


def _run(statement: str) -> str:
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", PROBE.format(statement=statement, heavy=HEAVY)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()[-1]


@pytest.mark.parametrize("statement", [
    "import fi.evals",
    "from fi.evals import Evaluator, EvalTemplateManager, Protect, evaluate",
    "from fi.evals.guardrails import Guardrails",
    "from fi.evals.autoeval import AutoEvalPipeline",
    "from fi.evals.framework import Evaluator",
    "import fi.evals.otel",
    "import fi.cli.main",
    "import fi.evals; dir(fi.evals); hasattr(fi.evals, 'no_such_name')",
    "import fi.evals.manager as m; m.list_agent_tier_evals()",
])
def test_nothing_heavy_is_loaded_and_no_request_is_made(statement):
    assert json.loads(_run(statement)) == {"loaded": [], "hosts": []}


@pytest.mark.parametrize("statement", [
    "from fi.evals import TimeToFirstWordEval as X; assert X.name == 'time_to_first_word'",
    "import fi.evals; assert fi.evals.TIER_EVAL_CLASSES['csv_validity'] is fi.evals.CsvValidityEval",
    "from fi.evals import *; assert CsvValidityEval and GroundednessEval and evaluate",
    "from fi.evals.llm import LiteLLMProvider as X; assert X().get_completion",
    "import fi.evals.llm; assert fi.evals.llm.providers.litellm.LiteLLMProvider",
    "from fi.evals.llm import *; assert LiteLLMProvider and aggregate_usage",
    "from fi.evals.manager import get; assert get('csv_validity') and get('groundedness')",
    "from fi.evals.manager import _EVAL_REGISTRY as r, list_registered_evals as l; assert sorted(r) == l()",
])
def test_every_name_still_works_as_the_first_thing_a_program_uses(statement):
    _run(statement)


def test_the_names_are_those_of_the_local_tier_evaluations():
    import fi.evals
    from fi.evals.metrics import tiers

    assert fi.evals._tier_eval_names == tiers.__all__
    assert set(tiers.__all__) <= set(dir(fi.evals))
    assert all(getattr(fi.evals, name) is getattr(tiers, name) for name in tiers.__all__)
