from __future__ import annotations


class AdaptationFailure(RuntimeError):
    """Adaptation stops with `result.json` status `failed` and this `{code, message}`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def turn_failure_code(outcome: str, detail: str = "") -> str:
    """Keep session limits distinct from a provider/model failure."""
    text = f"{outcome} {detail}".lower()
    if "spend_limit_exceeded" in text or "used its model spend" in text:
        return "spend_limit_exceeded"
    if "read_loop" in text or "read loop" in text:
        return "read_loop"
    if "call_budget_spent" in text or "call budget" in text:
        return "call_budget_spent"
    if "max_turns" in text or "maximum number of turns" in text or "max turns" in text:
        return "max_turns_exceeded"
    return "model_call_failed"
