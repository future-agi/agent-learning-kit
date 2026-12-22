"""Workaround local Code evaluation: token perplexity score."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


class PerplexityScoreEval(BaseTierEval):
    """Compute perplexity from token log-probabilities or probabilities and normalize to [0, 1]."""

    name = "perplexity_score"
    required_keys = ["logprobs"]
    output_type = "score"
    tier = "m4"

    def _compute(
        self,
        logprobs: Sequence[float] | None = None,
        token_probs: Sequence[float] | None = None,
        max_perplexity: float = 100.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        lps: list[float] = []
        if logprobs is not None:
            lps = [float(x) for x in logprobs if x is not None and not isinstance(x, bool)]
        elif token_probs is not None:
            for p in token_probs:
                if p is None or isinstance(p, bool):
                    continue
                pf = max(1e-12, min(1.0, float(p)))
                lps.append(math.log(pf))
        if not lps:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason="No token logprobs or probabilities provided.",
                metadata={"perplexity": None},
            )
        mean_nll = -sum(lps) / len(lps)
        ppl = math.exp(min(mean_nll, 50.0))
        cap = max(1.0001, float(max_perplexity))
        # Log-scaled quality score: ppl=1 -> 1.0, ppl>=max_perplexity -> 0.0.
        score = clamp01(1.0 - (math.log(max(1.0, ppl)) / math.log(cap)))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Perplexity={ppl:.2f} over {len(lps)} tokens (score={score:.2f}).",
            metadata={"perplexity": round(ppl, 4), "token_count": len(lps)},
        )
