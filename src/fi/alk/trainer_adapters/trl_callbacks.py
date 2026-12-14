"""TRL training callbacks for Future AGI environments."""

from __future__ import annotations

import warnings
from typing import Any, Callable, Mapping

import httpx

try:
    from transformers import TrainerCallback as _TrainerCallback
except ImportError:  # pragma: no cover - optional extra

    class _TrainerCallback:  # type: ignore[no-redef]
        pass


DEFAULT_WEIGHT_SYNC_PROMPT = "Hello, how can you help me today?"


class WeightSyncCallback(_TrainerCallback):
    """Verify vLLM weights update after non-zero gradient steps using greedy text and logprobs.

    Not attached by default; pass an instance in ``callbacks=[WeightSyncCallback(...)]`` to enable.
    """

    def __init__(
        self,
        vllm_url: str,
        model_name: str,
        *,
        prompt: str = DEFAULT_WEIGHT_SYNC_PROMPT,
        max_tokens: int = 24,
        max_unchanged_steps: int = 2,
        timeout: float = 15.0,
        raise_on_failure: bool = True,
        http_post: Callable[..., Any] | None = None,
    ) -> None:
        self.vllm_url = vllm_url.rstrip("/")
        self.model_name = model_name
        self.prompt = prompt
        self.max_tokens = max_tokens
        self.max_unchanged_steps = max(1, int(max_unchanged_steps))
        self.timeout = timeout
        self.raise_on_failure = raise_on_failure
        self._post = http_post or httpx.post
        self.base_text: str | None = None
        self.base_lp: float | None = None
        self.noise_floor: float = 0.0
        self.saw_nonzero_grad = False
        self.unchanged_streak = 0
        self.verified_updates = 0

    def probe_greedy(self) -> str:
        resp = self._post(
            f"{self.vllm_url}/v1/completions",
            json={
                "model": self.model_name,
                "prompt": self.prompt,
                "max_tokens": self.max_tokens,
                "temperature": 0.0,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or [{}]
        return str(choices[0].get("text") or "").strip()

    def probe_logprob_sum(self) -> float:
        resp = self._post(
            f"{self.vllm_url}/v1/completions",
            json={
                "model": self.model_name,
                "prompt": self.prompt,
                "max_tokens": 0,
                "echo": True,
                "logprobs": 1,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        choices = resp.json().get("choices") or [{}]
        token_lps = (choices[0].get("logprobs") or {}).get("token_logprobs") or []
        return float(sum(float(lp) for lp in token_lps if lp is not None))

    def on_train_begin(
        self, args: Any, state: Any, control: Any, **kwargs: Any
    ) -> None:
        self.base_text = self.probe_greedy()
        lp1 = self.probe_logprob_sum()
        lp2 = self.probe_logprob_sum()
        self.noise_floor = abs(lp2 - lp1)
        self.base_lp = lp2

    def on_log(
        self,
        args: Any,
        state: Any,
        control: Any,
        logs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if not logs:
            return
        step = int(getattr(state, "global_step", 0) or 0)
        is_gen_step = ("reward" in logs or "num_tokens" in logs) and step > 1
        if is_gen_step and self.saw_nonzero_grad:
            cur_text = self.probe_greedy()
            cur_lp = self.probe_logprob_sum()
            baseline = self.base_lp if self.base_lp is not None else cur_lp
            lp_diff = abs(cur_lp - baseline)
            threshold = max(1e-7, 10.0 * self.noise_floor)
            text_changed = cur_text != self.base_text
            if lp_diff <= threshold and not text_changed:
                self.unchanged_streak += 1
                if self.unchanged_streak >= self.max_unchanged_steps:
                    msg = (
                        f"vLLM weight sync failed at step {step}: greedy output and logprobs "
                        f"stayed within noise floor ({lp_diff:.2e} <= {threshold:.2e}) "
                        f"for {self.unchanged_streak} updates after grad_norm > 0"
                    )
                    if self.raise_on_failure:
                        raise RuntimeError(msg)
                    warnings.warn(msg, stacklevel=2)
                    control.should_training_stop = True
            else:
                self.unchanged_streak = 0
                self.verified_updates += 1
            self.base_text = cur_text
            self.base_lp = cur_lp
            self.saw_nonzero_grad = False
        if float(logs.get("grad_norm") or 0.0) > 0.0:
            self.saw_nonzero_grad = True


class ZeroStdStopCallback(_TrainerCallback):
    """Opt-in callback to stop training after N consecutive rounds where ``frac_reward_zero_std >= threshold``."""

    def __init__(
        self,
        consecutive_rounds: int = 3,
        threshold: float = 0.9,
        *,
        warmup_steps: int = 0,
        on_stop: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.consecutive_rounds = max(1, int(consecutive_rounds))
        self.threshold = float(threshold)
        self.warmup_steps = max(0, int(warmup_steps))
        self.on_stop = on_stop
        self.streak = 0
        self.stopped_at_step: int | None = None
        self.stop_reason: str | None = None

    def on_log(
        self,
        args: Any,
        state: Any,
        control: Any,
        logs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if (
            not logs
            or "frac_reward_zero_std" not in logs
            or logs["frac_reward_zero_std"] is None
        ):
            return
        step = int(getattr(state, "global_step", 0) or 0)
        if step < self.warmup_steps:
            return
        val = float(logs["frac_reward_zero_std"])
        if val >= self.threshold:
            self.streak += 1
            if self.streak >= self.consecutive_rounds:
                reason = (
                    f"stopped at step {step}: {self.streak} consecutive rounds with "
                    f"frac_reward_zero_std >= {self.threshold}"
                )
                self.stopped_at_step = step
                self.stop_reason = reason
                control.should_training_stop = True
                if self.on_stop is not None:
                    self.on_stop(
                        {
                            "step": step,
                            "streak": self.streak,
                            "frac_reward_zero_std": val,
                            "threshold": self.threshold,
                            "reason": reason,
                        }
                    )
        else:
            self.streak = 0
