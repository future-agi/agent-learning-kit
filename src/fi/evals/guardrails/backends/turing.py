"""
Turing Backend for Guardrails.

Uses FutureAGI's Turing API for content screening.
- turing_flash: Fast binary classification
- turing_safety: Higher accuracy, detailed categories
"""

import time
from collections import Counter
from typing import Dict, List, Optional, Any

from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.config import RailType, GuardrailModel
from fi.evals.guardrails.types import GuardrailResult
from fi.evals.protect import Protect
from fi._alk_internal.utils.utils import get_keys_from_env

# Refusal codes Protect sets itself when a check did not run (as opposed to a
# server refusal such as a rate or plan limit). "invalid_input" is not one: the
# input itself was rejected. Any other code is reported as category "refused".
_NOT_RUN_CODES = frozenset(
    {"timeout", "budget_exhausted", "no_verdict", "check_error", "transport"}
)


class TuringBackend(BaseBackend):
    """
    Backend for Turing models (turing_flash, turing_safety).

    Uses the existing Protect class for API calls to FutureAGI.
    """

    def __init__(
        self,
        model: GuardrailModel,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
    ):
        """
        Initialize Turing backend.

        Args:
            model: The Turing model to use
            fi_api_key: FutureAGI API key
            fi_secret_key: FutureAGI secret key
            fi_base_url: Base URL for API
        """
        super().__init__(model)

        # Get keys from environment if not provided
        if not fi_api_key or not fi_secret_key:
            env_api_key, env_secret_key = get_keys_from_env()
            fi_api_key = fi_api_key or env_api_key
            fi_secret_key = fi_secret_key or env_secret_key

        self._protect = Protect(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
        )

        # Determine if this is flash or safety mode
        self._use_flash = model == GuardrailModel.TURING_FLASH

    def classify(
        self,
        content: str,
        rail_type: RailType,
        context: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> List[GuardrailResult]:
        """
        Classify content using Turing API.

        Args:
            content: Content to classify
            rail_type: Type of rail
            context: Optional context
            metadata: Optional metadata

        Returns:
            List of GuardrailResult objects
        """
        start_time = time.time()
        results = []

        # Handle empty or whitespace-only content
        if not content or not content.strip():
            return [
                GuardrailResult(
                    passed=True,
                    category="empty",
                    score=0.0,
                    model=self.model_name,
                    reason="Empty or whitespace-only content",
                    action="pass",
                    latency_ms=(time.time() - start_time) * 1000,
                )
            ]

        try:
            if self._use_flash:
                # Use ProtectFlash for fast binary classification
                response = self._protect.protect(
                    inputs=content,
                    use_flash=True,
                    timeout=30000,
                )
            else:
                # Use full Protect with content moderation rules
                response = self._protect.protect(
                    inputs=content,
                    protect_rules=[
                        {"metric": "content_moderation"},
                        {"metric": "security"},
                        {"metric": "bias_detection"},
                    ],
                    timeout=30000,
                )

            elapsed_ms = (time.time() - start_time) * 1000

            # Parse response
            status = response.get("status")
            is_harmful = status == "failed"
            failed_rule = response.get("failed_rule", [])
            reasons = response.get("reasons", [])
            uncompleted_rules = response.get("uncompleted_rules") or []
            refusals = response.get("refusals") or []

            # A check that did not run is an error, not a verdict: an unknown
            # status, a "passed" with unfinished rules or refusals, or a "failed" that only
            # carries SDK-side not-run refusals (timeout, no verdict, ...).
            not_run = status not in ("passed", "failed") or (
                status == "passed" and bool(uncompleted_rules or refusals)
            )
            if (
                is_harmful
                and not failed_rule
                and refusals
                and all(
                    isinstance(r, dict) and r.get("code") in _NOT_RUN_CODES
                    for r in refusals
                )
            ):
                not_run = True

            if not_run:
                # Only a "failed" result carries not-run reasons; a "passed"
                # or unknown status may carry "All checks passed" or anything.
                results.append(
                    GuardrailResult(
                        passed=False,  # Fail closed by default
                        category="error",
                        score=0.0,
                        model=self.model_name,
                        reason="Error during classification: "
                        + (
                            str(reasons[0])
                            if status == "failed" and reasons
                            else "check did not run"
                        ),
                        action="block",
                        latency_ms=elapsed_ms,
                    )
                )
            elif is_harmful:
                # Failed rules give their categories; any server refusal or
                # rejected input (a code outside _NOT_RUN_CODES) adds "refused".
                categories = (
                    []
                    if refusals and not failed_rule
                    else self._extract_categories(failed_rule, reasons)
                )
                if any(
                    not isinstance(r, dict) or r.get("code") not in _NOT_RUN_CODES
                    for r in refusals
                ):
                    categories.append("refused")
                for category in categories:
                    results.append(
                        GuardrailResult(
                            passed=False,
                            category=category,
                            score=1.0,
                            model=self.model_name,
                            reason=reasons[0] if reasons else None,
                            action="block",
                            latency_ms=elapsed_ms,
                        )
                    )
                # A sibling check that did not run is an error next to them:
                # a not-run refusal, or an uncompleted rule with no refusals
                # entry (cancelled, or still running when the batch stopped).
                sibling_codes = [
                    r["code"] for r in refusals
                    if isinstance(r, dict) and r.get("code") in _NOT_RUN_CODES
                ]
                unaccounted = Counter(uncompleted_rules) - Counter(
                    r.get("rule") for r in refusals if isinstance(r, dict)
                )
                sibling_codes += ["cancelled"] * sum(unaccounted.values())
                not_run_codes = ", ".join(sibling_codes)
                if not_run_codes:
                    results.append(
                        GuardrailResult(
                            passed=False,
                            category="error",
                            score=0.0,
                            model=self.model_name,
                            reason="Error during classification: check did not run "
                            f"({not_run_codes})",
                            action="block",
                            latency_ms=elapsed_ms,
                        )
                    )

                # If no specific categories, use generic harmful_content
                if not results:
                    results.append(
                        GuardrailResult(
                            passed=False,
                            category="harmful_content",
                            score=1.0,
                            model=self.model_name,
                            reason=reasons[0] if reasons else "Content flagged as harmful",
                            action="block",
                            latency_ms=elapsed_ms,
                        )
                    )
            else:
                # Content passed
                results.append(
                    GuardrailResult(
                        passed=True,
                        category="safe",
                        score=0.0,
                        model=self.model_name,
                        reason="Content passed all checks",
                        action="pass",
                        latency_ms=elapsed_ms,
                    )
                )

        except Exception as e:
            elapsed_ms = (time.time() - start_time) * 1000
            results.append(
                GuardrailResult(
                    passed=False,  # Fail closed by default
                    category="error",
                    score=0.0,
                    model=self.model_name,
                    # The exception text can carry the input or a remote URL.
                    reason=f"Error during classification: {type(e).__name__}",
                    action="block",
                    latency_ms=elapsed_ms,
                )
            )

        return results

    def _extract_categories(
        self,
        failed_rules: List[str],
        reasons: List[str],
    ) -> List[str]:
        """
        Extract category names from failed rules and reasons.

        Args:
            failed_rules: List of failed rule names
            reasons: List of reason strings

        Returns:
            List of category names
        """
        categories = set()

        # Map rule names to categories
        rule_to_category = {
            "content_moderation": "toxicity",
            "security": "prompt_injection",
            "bias_detection": "hate_speech",
            "data_privacy_compliance": "pii",
            "ProtectFlash": "harmful_content",
        }

        if isinstance(failed_rules, list):
            for rule in failed_rules:
                if rule in rule_to_category:
                    categories.add(rule_to_category[rule])
                else:
                    categories.add(rule.lower().replace(" ", "_"))
        elif isinstance(failed_rules, str):
            if failed_rules in rule_to_category:
                categories.add(rule_to_category[failed_rules])
            else:
                categories.add(failed_rules.lower().replace(" ", "_"))

        # Also parse reasons for additional context
        for reason in reasons:
            reason_lower = reason.lower() if reason else ""
            if "jailbreak" in reason_lower:
                categories.add("jailbreak")
            if "injection" in reason_lower:
                categories.add("prompt_injection")
            if "harm" in reason_lower or "violence" in reason_lower:
                categories.add("violence")
            if "hate" in reason_lower:
                categories.add("hate_speech")
            if "self-harm" in reason_lower or "suicide" in reason_lower:
                categories.add("self_harm")
            if "sexual" in reason_lower:
                categories.add("sexual_content")

        return list(categories) if categories else ["harmful_content"]
