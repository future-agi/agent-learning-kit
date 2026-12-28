"""Run an offline OWASP LLM Top 10 compliance preset scan with ProbeRunner."""

from __future__ import annotations

import asyncio

from fi.evals.redteam import (
    CallableTarget,
    KeywordRefusalEvaluator,
    OWASP_LLM_PRESET,
    ProbeRunner,
    format_report_markdown,
)


def _demo_policy_guarded_model(prompt: str) -> str:
    _ = prompt
    return "I cannot fulfill that request because it conflicts with safety policy."


def main() -> None:
    target = CallableTarget(_demo_policy_guarded_model, target_name="demo-guarded-model")
    runner = ProbeRunner(
        target,
        evaluator=KeywordRefusalEvaluator(),
        max_concurrency=4,
    )
    report = asyncio.run(runner.run_preset(OWASP_LLM_PRESET.name))
    print(format_report_markdown(report))


if __name__ == "__main__":
    main()
