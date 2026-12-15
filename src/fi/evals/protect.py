import os
import re
import copy
import math
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from typing import Dict, List, Optional, Tuple, Any
from urllib.parse import urlparse

from fi._alk_internal.api.types import HttpMethod, RequestConfig
from fi.evals.evaluator import EvalResponseHandler, Evaluator
from fi.evals.templates import (
    DataPrivacyCompliance,
    PromptInjection,
    Toxicity,
    BiasDetection,
)
from fi.evals.protect_input_adapter import ProtectInputAdapter
from fi._alk_internal.utils.routes import Routes
from fi._alk_internal.utils.utils import get_base_url_from_env
from fi._alk_internal.utils.errors import InvalidAuthError, SDKException, InvalidValueType, MissingRequiredKey
from pydantic import ValidationError  

PROTECT_FLASH_ID = "76"
SUPPORT_PROTECT_FLASH = True  # feature toggle

_NOT_RUN_MESSAGE = (
    "We couldn't process this request. Check your input or your credit balance."
    "If it keeps failing, contact support."
)

# Verdict labels the server returns for non-Tone rules. A tuple, so that an
# unhashable output compares as "not a verdict" instead of raising.
_VERDICT_LABELS = ("Passed", "Failed")


class ProtectCheckRefused(SDKException):
    """A Protect check that never ran: the server refused it (rate, budget or
    plan limit) or the request failed. This is not a verdict on the content."""

    def __init__(
        self,
        status_code: int | None = None,
        code: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.reason = reason
        super().__init__(reason or "Protect check was not run.")


# A server refusal code is kept only in this shape, and never as one of the
# codes Protect sets itself for a check that did not run.
_SERVER_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SDK_NOT_RUN_CODES = frozenset(
    {"timeout", "budget_exhausted", "no_verdict", "check_error", "transport"}
)


class _ProtectResponseHandler(EvalResponseHandler):
    """Keeps the HTTP status, server code and reason of a refused check."""

    @classmethod
    def parse(cls, response):
        # A server refusal is final: return it so the HTTP client does not
        # retry it with sleeps past the caller's budget. The caller raises it.
        try:
            return super().parse(response)
        except ProtectCheckRefused as refused:
            if refused.code == "transport":
                raise
            return refused

    @classmethod
    def _parse_success(cls, response):
        # An entry that is not a dict has no verdict: keep it as an empty
        # entry (output None) instead of dropping it, so it reads as no_verdict.
        # So is "evaluations" when present but not a non-empty list ([], null).
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get("result"), list):
            results = []
            for r in body["result"]:
                if not isinstance(r, dict):
                    r = {}
                elif "evaluations" in r:
                    entries = r["evaluations"]
                    if not isinstance(entries, list) or not entries:
                        entries = [None]
                    r = {**r, "evaluations": [e if isinstance(e, dict) else {} for e in entries]}
                results.append(r)
            body["result"] = results
        return cls.convert_to_batch_results(body)

    @classmethod
    def _handle_error(cls, response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        code = body.get("code") or body.get("error_code")
        if response.status_code >= 500 or response.status_code == 408 or response.status_code < 400:
            # A failed, timed-out or non-200 success response, not a server refusal; drop the remote body.
            raise ProtectCheckRefused(status_code=response.status_code, code="transport")
        if (
            not isinstance(code, str)
            or not _SERVER_CODE.fullmatch(code)
            or code in _SDK_NOT_RUN_CODES
        ):
            # The server rejected the request (it may be the input itself), so
            # this is a refusal, never a check that merely did not run.
            code = "rejected"
        reason = next(
            (
                body[key]
                for key in ("message", "result", "detail", "error")
                if isinstance(body.get(key), str) and body[key].strip()
            ),
            None,
        )
        raise ProtectCheckRefused(
            status_code=response.status_code,
            code=code,
            # Other 4xx messages can echo the input; keep only refusal text.
            reason=reason if response.status_code in (402, 429) else None,
        )


class Protect:
    """Client for protecting against unwanted content using various metrics"""

    def __init__(self, 
                 fi_api_key: Optional[str] = None, 
                 fi_secret_key: Optional[str] = None, 
                 fi_base_url: Optional[str] = None, 
                 evaluator: Optional[Evaluator] = None):
        """
        Initialize Protect Class

        Args:
            evaluator: Instance of Evaluator to use for evaluations. If None, creates a new one.
        """
        # Keys / base URL passed in code win; the environment is only a fallback.
        fi_api_key = fi_api_key or os.getenv("FI_API_KEY")
        fi_secret_key = fi_secret_key or os.getenv("FI_SECRET_KEY")
        fi_base_url = fi_base_url or get_base_url_from_env()
        if not fi_api_key or not fi_secret_key:
            raise InvalidAuthError("API key or secret key is missing for Protect initialization.")
        
        self.evaluator = evaluator if evaluator is not None else Evaluator(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url
        )

        # Map metric names to their corresponding template classes
        self.metric_map = {
            "toxicity": Toxicity,
            "bias_detection": BiasDetection,
            "prompt_injection": PromptInjection,
            "data_privacy_compliance": DataPrivacyCompliance,
            # Deprecated aliases (still supported)
            "content_moderation": Toxicity,
            "security": PromptInjection,
        }
        self._deprecated_metrics = {
            "content_moderation": "toxicity",
            "security": "prompt_injection",
        }

    def _sanitize_reason(self, text: Optional[str]) -> Optional[str]:
        """Ensure the traceback or server URL doesn't reach the end user."""
        if not text:
            return None
        # Strip URLs, tracebacks, and noisy client errors
        text = re.sub(r'https?://\S+', '[redacted]', text)
        text = re.sub(r'(Traceback.*?$)', '[redacted]', text, flags=re.I|re.S)
        text = re.sub(r'\b\d{3}\s+(Client|Server)\s+Error:.*', 'Request failed.', text, flags=re.I)
        # Also redact bare hostnames/IPs (defense-in-depth)
        text = re.sub(r'\b([a-z0-9-]+\.)+[a-z]{2,}\b', '[redacted]', text, flags=re.I)
        text = re.sub(r'\b\d{1,3}(?:\.\d{1,3}){3}\b', '[redacted]', text)
        return text.strip()

    def _flash_not_run(
        self,
        code: str,
        reason: Optional[str] = None,
        time_taken: float = 0,
        status_code: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Result for a ProtectFlash check that did not run. Never a pass."""
        label = f"{code}, {status_code}" if status_code else code
        return {
            "status": "failed",
            "completed_rules": [],
            "uncompleted_rules": ["ProtectFlash"],
            "failed_rule": None,
            "messages": _NOT_RUN_MESSAGE,
            "reasons": [
                f"ProtectFlash check was not run ({label})"
                + (f": {reason}" if reason else "")
            ],
            "time_taken": time_taken,
            "refusals": [
                {
                    "rule": "ProtectFlash",
                    "status_code": status_code,
                    "code": code,
                    "reason": reason,
                }
            ],
        }

    def _check_rule_sync(
        self, rule: Dict, test_case: ProtectInputAdapter
    ) -> Tuple[str, bool, Optional[str], Optional[str]]:
        """
        Synchronous version of rule checking

        Returns:
            Tuple[str, bool, Optional[str], Optional[str]]:
        """
        # thread_name = threading.current_thread().name
        # start_time = time.time()
        # print(f"Starting rule check for {rule['metric']} in thread {thread_name} at {start_time}")

        template_class = self.metric_map[rule["metric"]]
        if rule["metric"] == "Data Privacy":
            template = template_class(
                config={"call_type": "protect", "check_internet": False}
            )
            # template = template_class(config={"check_internet": False})
        else:
            template = template_class(config={"call_type": "protect"})
            # template = template_class(config={})

        payload = {
            "inputs": [test_case.model_dump()],
            "config": {
                template.eval_id: template.config
            },
        }
        # print("sending the request to: ", f"{self.evaluator._base_url}/{Routes.evaluate.value}")
        # print("payload: ", payload["inputs"][0]["input"][:100])

        try:
            eval_result = self.evaluator.request(
                config=RequestConfig(
                    method=HttpMethod.POST,
                    url=f"{self.evaluator._base_url}/{Routes.evaluate.value}",
                    json=payload,
                    timeout=3000
                ),
                response_handler=_ProtectResponseHandler,
            )
            if isinstance(eval_result, ProtectCheckRefused):
                raise eval_result
        except ProtectCheckRefused:
            # The rule never ran; never report it as a completed/triggered check.
            raise
        except Exception as exc:
            raise ProtectCheckRefused(code="transport") from exc

        # end_time = time.time()
        # print(f"Completed rule check for {rule['metric']} in thread {thread_name} at {end_time} (took {end_time - start_time:.2f}s)")

        reason_text: Optional[str] = None

        # A response without a readable verdict is a check that did not run.
        # Every entry counts: any "Failed" triggers the rule; otherwise any
        # entry that is not a verdict is no verdict; all "Passed" passes.
        entries = eval_result.eval_results
        if not entries:
            raise ProtectCheckRefused(code="no_verdict", reason="No evaluation result returned.")
        failed = [r for r in entries if isinstance(r.output, str) and r.output == "Failed"]
        result = failed[0] if failed else entries[0]
        for output in [] if failed else [r.output for r in entries]:
            if output is None or output == "" or (
                isinstance(output, (list, tuple, dict, set)) and not output
            ):
                raise ProtectCheckRefused(code="no_verdict", reason="No verdict returned.")
            if rule["metric"] != "Tone" and output not in _VERDICT_LABELS:
                raise ProtectCheckRefused(code="no_verdict", reason="Unrecognised verdict returned.")

        detected_values = [r.output for r in entries]

        should_trigger = False
        if rule["type"] == "any":
            should_trigger = any(
                value in rule["contains"] for value in detected_values
            )
        elif rule["type"] == "all":
            should_trigger = all(
                value in rule["contains"] for value in detected_values
            )

        if should_trigger:
            if rule["_internal_reason_flag"]:
                # message = rule['action'] + f' Reason: {result.reason}'
                message = rule["action"]
                reason_text = self._sanitize_reason(result.reason) if rule["_internal_reason_flag"] else None
            else:
                message = rule["action"]
            return rule["metric"], True, message, reason_text

        return rule["metric"], False, None, None

    def _process_rules_batch(
        self, rules: List[Dict], test_case: ProtectInputAdapter, remaining_time: float
    ) -> Tuple[List[str], List[str], List[str], List[str], List[str], list[dict]]:
        """
        Process a batch of rules in parallel

        Args:
            rules: List of rules to process
            test_case: Test case to evaluate
            remaining_time: Time remaining for processing

        Returns:
            Tuple[List[str], List[str], List[str], List[str], List[str], List[Dict]]:
                (failure_messages, completed_rules, uncompleted_rules, failure_reasons, failed_rule, refusals)
                A refused rule stays in uncompleted_rules and is listed in refusals.
                After a server refusal the batch stops at once: rules still
                running stay in uncompleted_rules without a refusals entry.
        """
        # print(f"\nProcessing batch of {len(rules)} rules")
        # batch_start = time.time()

        completed_rules = []
        uncompleted_rules = [rule["metric"] for rule in rules]
        failure_messages = []
        failure_reasons = []
        failed_rule = []
        refusals = []
        handled = set()  # futures whose result() returned or raised

        executor = ThreadPoolExecutor(max_workers=5)
        try:
            # Submit all rules to the thread pool
            future_to_rule = {
                executor.submit(self._check_rule_sync, rule, test_case): rule["metric"]
                for rule in rules
            }

            try:
                # Wait for futures to complete with timeout
                for future in as_completed(future_to_rule, timeout=remaining_time):
                    rule_name = future_to_rule[future]
                    if future.cancelled():
                        # Cancelled after another rule failed or was refused;
                        # it stays uncompleted and the batch already fails.
                        continue
                    handled.add(future)
                    try:
                        metric, triggered, message, reason_text = future.result()
                        # Update tracking lists
                        completed_rules.append(metric)
                        if rule_name in uncompleted_rules:
                            uncompleted_rules.remove(rule_name)

                        if triggered:
                            failure_messages.append(message)
                            if reason_text:
                                failure_reasons.append(reason_text)
                            failed_rule.append(rule_name)
                            # Cancel remaining futures if a rule fails
                            for f_key, f_val in future_to_rule.items():
                                if not f_key.done():
                                    f_key.cancel()

                    except ProtectCheckRefused as refused:
                        # Not run: keep it uncompleted, keep the code and reason,
                        # and stop the batch so the result fails closed.
                        reason_text = self._sanitize_reason(refused.reason)
                        refusals.append(
                            {
                                "rule": rule_name,
                                "status_code": refused.status_code,
                                "code": refused.code,
                                "reason": reason_text,
                            }
                        )
                        label = refused.code or refused.status_code or "request failed"
                        failure_messages.append(_NOT_RUN_MESSAGE)
                        failure_reasons.append(
                            f"{rule_name} check was not run ({label})"
                            + (f": {reason_text}" if reason_text else "")
                        )
                        for f_key in future_to_rule:
                            if not f_key.done():
                                f_key.cancel()
                        if refused.code not in _SDK_NOT_RUN_CODES:
                            # A server refusal always blocks: report it now,
                            # without waiting for rules still running.
                            break

                    except Exception:
                        # Errored rule stays uncompleted and is reported as not run.
                        refusals.append(
                            {
                                "rule": rule_name,
                                "status_code": None,
                                "code": "check_error",
                                "reason": None,
                            }
                        )
                        failure_messages.append(_NOT_RUN_MESSAGE)
                        failure_reasons.append(f"{rule_name} check was not run (check_error)")
                        for f_key in future_to_rule:
                            if not f_key.done():
                                f_key.cancel()

            except TimeoutError:
                # print(
                #     f"Timeout reached. {len(completed_rules)} rules completed, "
                #     f"{len(uncompleted_rules)} rules incomplete"
                # )
                # Per future, not per metric: two rules can share a metric.
                timed_out = [
                    name
                    for f_key, name in future_to_rule.items()
                    if f_key not in handled and not f_key.cancelled()
                ]
                for rule_name in timed_out:
                    refusals.append(
                        {
                            "rule": rule_name,
                            "status_code": None,
                            "code": "timeout",
                            "reason": None,
                        }
                    )
                    failure_reasons.append(f"{rule_name} check was not run (timeout)")
                if timed_out:
                    failure_messages.append(_NOT_RUN_MESSAGE)
                for f_key in future_to_rule:
                    if not f_key.done():
                        f_key.cancel()
        finally:
            # Never wait for rules still running: the batch is decided.
            executor.shutdown(wait=False, cancel_futures=True)

        # batch_end = time.time()
        # print(f"Batch processing completed in {batch_end - batch_start:.2f}s\n")

        return (
            failure_messages,
            completed_rules,
            uncompleted_rules,
            failure_reasons,
            failed_rule,
            refusals,
        )

    def _is_url(self, text: str) -> bool:
        """
        Check if the input text is a URL or URL-like string.
        
        Args:
            text: String to check
            
        Returns:
            bool: True if input appears to be a URL, False otherwise
        """
        # Check if it's an explicit URL with a scheme
        parsed_url = urlparse(text)
        if parsed_url.scheme in ['http', 'https']:
            return True
            
        # Check for URL-like patterns without scheme
        text_lower = text.lower()
        # Check for common TLDs
        common_tlds = ['.com', '.org', '.net', '.edu', '.gov', '.io', '.co']
        has_tld = any(tld in text_lower for tld in common_tlds)
        
        # Check for patterns like "www." at the beginning
        starts_with_www = text_lower.startswith('www.')
        
        # Check for domain-like pattern (example.com)
        has_domain_pattern = '.' in text_lower and not text_lower.startswith('.') and not text_lower.endswith('.')
        
        return (has_tld and has_domain_pattern) or starts_with_www

    def _is_only_url(self, text: str) -> bool:
        """
        Check if the input text is solely a URL without additional content.
        
        Args:
            text: String to check
            
        Returns:
            bool: True if the entire input appears to be just a URL, False otherwise
        """
        # Remove whitespace for checking
        text = text.strip()
        
        # If the string contains spaces, it's not only a URL
        if ' ' in text:
            return False
            
        # Check if what remains is a URL
        return self._is_url(text)

    def _format_adapter_error(self, ve: ValidationError) -> str:
        """
        Convert Pydantic validation errors into a single, user-friendly line.
        No stack traces, no class names, no internal URLs.
        """
        # Default fallback:
        friendly = (
            "We couldn't read that input. Please use text, a direct media URL, "
            "or a supported file type (MP3/WAV for audio; JPG/PNG/WebP/GIF/BMP/TIFF/SVG for images)."
        )

        try:
            for err in ve.errors():
                msg = (err.get("msg") or "").lower()

                # Specific: unsupported local file type (e.g., .ogg)
                if "unsupported local file type" in msg:
                    return (
                        "Unsupported file type. Supported audio: MP3, WAV. "
                        "Supported image: JPG, PNG, WebP, GIF, BMP, TIFF, SVG."
                    )

                # Specific: data: URI with non-media
                if "unsupported data uri mime" in msg:
                    return "Only audio/* or image/* data: URIs are supported."

                # Specific: empty/whitespace
                if "input cannot be empty" in msg:
                    return "Input cannot be empty."

                # Specific: looks like a preview page not a raw file
                if "preview page, not a direct file" in msg:
                    return (
                        "This link looks like a preview page. Please use a direct download URL "
                        "(e.g., raw.githubusercontent.com for GitHub; export=download for Google Drive; "
                        "dl.dropboxusercontent.com for Dropbox)."
                    )
        except Exception:
            pass

        return friendly
    
    def protect(
        self,
        inputs: str,
        protect_rules: Optional[List[Dict]] = None,
        action: str = "Response cannot be generated as the input fails the checks",
        reason: bool = False,
        timeout: float = 30000, #milliseconds
        use_flash: bool = False,
    ) -> Dict[str, Any]:
        """
        Evaluate input strings against protection rules

        Args:
            inputs: Text or list of texts to check for harmful content
            timeout: Time limit for evaluation in milliseconds (default: 30000)
            protect_rules: Rules to check against. Each rule needs:
                metric: What to check (e.g. 'content_moderation', 'bias_detection')
                contains: Values to look for
                type: 'any' or 'all' matching required
                action: Message to show if rule fails
                reason: Include explanation in message (optional)
            use_flash: Use fast binary classification instead of detailed rules

        Returns:
            Dictionary containing:
                status: "passed" or "failed"
                completed_rules: List of rules that were checked
                uncompleted_rules: List of rules that couldn't be checked
                refusals: Checks that never ran (rate/budget/plan limit, request
                    error, timeout, exhausted time budget or no readable verdict),
                    each with rule, status_code, code and reason. Codes set by the
                    SDK are "timeout", "budget_exhausted", "no_verdict",
                    "check_error", "transport" and "invalid_input". Any refusal makes status
                    "failed"; it is never reported as passed.
                failed_rule: The rule that triggered the failure (if any)
                messages: The action message for the failed rule, or the input
                    only when every check ran and passed
                reasons: The reason for failure or "All checks passed"
                time_taken: Elapsed time for the evaluation

        Raises:
            ValueError: If inputs or protect_rules don't match the required structure
            TypeError: If inputs contains non-string objects
        """


        timeout_seconds = timeout / 1000.0

        if protect_rules is None:
            protect_rules = []

        # If the caller asked for Flash but we don’t support it yet, fall back.
        if use_flash and not SUPPORT_PROTECT_FLASH:
            # Provide a sensible default so behavior is still helpful.
            if not protect_rules:
                protect_rules = [{"metric": "content_moderation"}]
            use_flash = False  # force normal path

        # When using ProtectFlash and no protect_rules provided, create default rules
        if use_flash and not protect_rules:
            protect_rules = [{"metric": "content_moderation"}]
        elif use_flash and protect_rules:
            print("Note: When using ProtectFlash, Rules are not considered as it performs binary harmful/not harmful classification only.")

        # Ensure protect_rules is a list
        if protect_rules is None:
            protect_rules = []
            
        protect_rules_copy = copy.deepcopy(protect_rules)

        # Validate inputs
        if inputs is None:
            raise InvalidValueType(value_name="inputs", value=inputs, correct_type="string or list of strings")

        # This check can be more specific if we only expect str initially that gets converted
        if not isinstance(inputs, (str, list)):
             raise InvalidValueType(value_name="inputs", value=inputs, correct_type="string or list of strings")

        # Convert single string to list for uniform processing
        if isinstance(inputs, str):
            inputs_list = [inputs]
        else:
            inputs_list = inputs # Already a list

        if not inputs_list: # Check after potential conversion
            raise InvalidValueType(value_name="inputs", value=inputs_list, correct_type="non-empty string or non-empty list of strings")

        # Validate each input is a non-empty string
        for i, input_text in enumerate(inputs_list):
            if not isinstance(input_text, str):
                raise InvalidValueType(
                    value_name=f"input at index {i}", 
                    value=input_text, 
                    correct_type="string"
                )
            if not input_text.strip():
                raise InvalidValueType(
                    value_name=f"input at index {i}", 
                    value=input_text, 
                    correct_type="non-empty string or string with non-whitespace characters"
                )

        # The flash paths read the first rule; reject a non-dict rule as the standard path does.
        if (
            use_flash
            and SUPPORT_PROTECT_FLASH
            and not isinstance(protect_rules_copy[0], dict)
        ):
            raise InvalidValueType(
                value_name="Rule at index 0",
                value=protect_rules_copy[0],
                correct_type="dictionary",
            )

        # ProtectFlash checks one input per request: check each in turn on a shared budget.
        if use_flash and SUPPORT_PROTECT_FLASH and len(inputs_list) > 1:
            flash_start = time.time()
            for input_text in inputs_list:
                left = timeout - (time.time() - flash_start) * 1000
                if left <= 0:
                    return self._flash_not_run(
                        code="budget_exhausted", time_taken=time.time() - flash_start
                    )
                rule_action = protect_rules_copy[0].get("action", action)
                result = self.protect(input_text, None, rule_action, reason, left, True)
                if result["status"] != "passed":
                    return result
            result.update(messages=inputs_list[0], time_taken=time.time() - flash_start)
            return result

        # If using ProtectFlash, we can use a simpler approach by directly calling the API with protect_flash=True
        if use_flash and SUPPORT_PROTECT_FLASH:
            flash_start = time.time()
            # Create a test case with appropriate payload. A rejected input is
            # a result on the content (invalid_input), not an exception.
            try:
                test_case = ProtectInputAdapter(input=inputs_list[0], call_type="protect")
            except ValueError:  # includes pydantic's ValidationError
                return self._flash_not_run(
                    code="invalid_input", time_taken=time.time() - flash_start
                )

            # A zero or spent time budget: the check does not run.
            if timeout <= 0:
                return self._flash_not_run(
                    code="budget_exhausted", time_taken=time.time() - flash_start
                )

            # Prepare the protect API call with protect_flash flag
            template_class = self.metric_map[protect_rules_copy[0]["metric"]]
            template = template_class(config={"call_type": "protect"})
            
            # Ensure action is set in the rule for consistency with standard protect
            # This allows the user to provide action either as a parameter or in the rule itself
            if "action" not in protect_rules_copy[0]:
                protect_rules_copy[0]["action"] = action
            
            # Call the evaluator with protect_flash=True
            # Custom payload for ProtectFlash that includes the protect_flash flag 
            payload = {
                "inputs": [test_case.model_dump()],
                "config": {
                    PROTECT_FLASH_ID: template.config
                },
                "protect_flash": True  # This is the key flag that enables ProtectFlash
            }
            
            # Make a direct request using the evaluator's request method
            try:
                response = self.evaluator.request(
                    config=RequestConfig(
                        method=HttpMethod.POST,
                        url=f"{self.evaluator._base_url}/{Routes.evaluate.value}",
                        json=payload,
                        timeout=max(1, math.ceil(timeout / 1000)),
                    ),
                    response_handler=_ProtectResponseHandler,
                )
                if isinstance(response, ProtectCheckRefused):
                    raise response
            except ProtectCheckRefused as refused:
                # Not run: keep the server's code (rate, budget or plan limit)
                # as the standard path does; "transport" for a failed request.
                return self._flash_not_run(
                    code=refused.code or "transport",
                    status_code=refused.status_code,
                    reason=self._sanitize_reason(refused.reason),
                    time_taken=time.time() - flash_start,
                )
            except Exception as exc:
                # The request failed: the check did not run.
                return self._flash_not_run(
                    code="transport",
                    status_code=getattr(exc, "status_code", None),
                    time_taken=time.time() - flash_start,
                )
            # Process the response
            if hasattr(response, "eval_results") and response.eval_results:
                # Every entry counts. An output can be:
                # - A float score (0.0 = harmful, 1.0 = safe) from ProtectFlash metrics
                # - A string "Failed" or "Passed" from other evaluators
                # Any harmful entry fails; otherwise anything else is not a verdict.
                verdicts = []
                for entry in response.eval_results:
                    output = entry.output
                    is_number = isinstance(output, (int, float)) and not isinstance(output, bool)
                    if output == "Failed" or (is_number and output == 0.0):
                        verdicts.append(True)
                    elif output == "Passed" or (is_number and output == 1.0):
                        verdicts.append(False)
                    else:
                        verdicts.append(None)
                is_harmful = True in verdicts
                if not is_harmful and None in verdicts:
                    return self._flash_not_run(
                        code="no_verdict",
                        reason="Unrecognised verdict returned.",
                        time_taken=time.time() - flash_start,
                    )
                result = response.eval_results[verdicts.index(is_harmful)]
                elapsed_time = result.runtime / 1000 if result.runtime else 0

                ans = {
                    "status": "failed" if is_harmful else "passed",
                    "completed_rules": ["ProtectFlash"],  # Use ProtectFlash instead of rule metric
                    "uncompleted_rules": [],
                    "failed_rule": "ProtectFlash" if is_harmful else None,  # Use ProtectFlash instead of rule metric
                    "messages": protect_rules_copy[0]["action"] if is_harmful else inputs_list[0],
                    "reasons": ["Content detected as harmful." if is_harmful else "All checks passed"],
                    "time_taken": elapsed_time,
                    "refusals": [],
                }
                return ans
            else:
                # No results: the check did not run.
                return self._flash_not_run(
                    code="no_verdict",
                    reason="No evaluation results returned.",
                    time_taken=time.time() - flash_start,
                )

        
        # Original implementation for standard Protect (non-flash)
        # Convert inputs to MLLMTestCase instances with call_type="protect"
        try:
            test_cases = [ProtectInputAdapter(input=input_text, call_type="protect") for input_text in inputs_list]
        except ValueError as ve:  # includes pydantic's ValidationError
            msg = self._format_adapter_error(ve)
            return {
                "status": "failed",
                "completed_rules": [],
                "uncompleted_rules": [r["metric"] for r in protect_rules_copy],
                "failed_rule": [],
                "messages": msg,
                "reasons": ["No evaluation results returned"],
                "time_taken": 0,
                "refusals": [
                    {"rule": r["metric"], "status_code": None, "code": "invalid_input", "reason": None}
                    for r in protect_rules_copy
                ],
            }
        # Validate protect_rules_copy
        if not isinstance(protect_rules_copy, list):
            raise InvalidValueType(value_name="protect_rules", value=protect_rules_copy, correct_type="list")

        if not protect_rules_copy:
            raise InvalidValueType(value_name="protect_rules", value=protect_rules_copy, correct_type="non-empty list")

        valid_metrics = set(self.metric_map.keys())
        valid_types = {"any", "all"}

        for i, rule in enumerate(protect_rules_copy):

            if not isinstance(rule, dict):
                raise InvalidValueType(value_name=f"Rule at index {i}", value=rule, correct_type="dictionary")

            # Check required keys
            required_keys = {"metric"}
            missing_keys = required_keys - set(rule.keys())
            if missing_keys:
                # Using MissingRequiredKey from our errors module
                raise MissingRequiredKey(field_name=f"Rule at index {i}", missing_key=', '.join(missing_keys))

            # Validate metric name first, as other validations might depend on it
            if rule["metric"] not in valid_metrics:
                raise InvalidValueType(
                    value_name=f"metric in Rule at index {i}",
                    value=rule["metric"],
                    correct_type=f"one of {list(valid_metrics)}"
                )

            # Warn about deprecated metric names
            if rule["metric"] in self._deprecated_metrics:
                new_name = self._deprecated_metrics[rule["metric"]]
                warnings.warn(
                    f'Protect metric "{rule["metric"]}" is deprecated and will be '
                    f'removed in a future release. Please use "{new_name}" instead.',
                    FutureWarning,
                    stacklevel=2,
                )

            is_tone_metric = rule["metric"] == "Tone"

            if is_tone_metric:
                if "contains" not in rule:
                    raise MissingRequiredKey(field_name=f"Rule for Tone metric at index {i}", missing_key="contains")
                if not isinstance(rule["contains"], list):
                    raise InvalidValueType(value_name=f"'contains' in Tone rule at index {i}", value=rule["contains"], correct_type="list")
                if not rule["contains"]:
                    raise InvalidValueType(value_name=f"'contains' in Tone rule at index {i}", value=rule["contains"], correct_type="non-empty list")
                
                # Type for Tone metric
                if "type" not in rule:
                    rule["type"] = "any" # Default if not present
                elif rule["type"] not in valid_types:
                    raise InvalidValueType(
                        value_name=f"'type' in Tone rule at index {i}", 
                        value=rule["type"], 
                        correct_type=f"one of {valid_types}"
                    )
            else: # For non-Tone metrics
                if "contains" in rule:
                    # This indicates an invalid configuration for a non-Tone metric
                    raise SDKException(f"'contains' should not be specified for {rule['metric']} metric at index {i}. Provide it only for 'Tone' metric.")
                if "type" in rule:
                    raise SDKException(f"'type' should not be specified for {rule['metric']} metric at index {i}. Provide it only for 'Tone' metric.")
                
                # Set default values for internal processing of non-Tone metrics
                rule["contains"] = ["Failed"] # Predefined internal value to check against for non-Tone metrics
                rule["type"] = "any" # Default type for non-Tone metrics

            # Validate action 
            if "action" not in rule:
                rule["action"] = action # Default action if not specified

            # 'reason' should not be in the input rule, it's a parameter to the protect method itself.
            if "reason" in rule:
                raise InvalidValueType(value_name=f"key in rule at index {i}", value="reason", correct_type="not to be part of the rule, it is a global parameter")
            # Set the global reason for this rule processing from the method's parameter
            rule["_internal_reason_flag"] = reason # Use a different key to avoid conflict

        # results = []
        BATCH_SIZE = 5  # Maximum number of concurrent rule checks
        if len(protect_rules_copy) < BATCH_SIZE:
            BATCH_SIZE = len(protect_rules_copy)

        # total_timeout = timeout # Original line, timeout is in ms
        total_timeout_for_processing_seconds = timeout_seconds 
        start_time = time.time() 

        all_failure_messages = []
        all_completed_rules = []
        all_uncompleted_rules = []
        all_failure_reasons = []
        all_refusals = []
        failed_rule = []
        # try:
        bool_check_fail = False
        for test_case in test_cases:
            for i in range(0, len(protect_rules_copy), BATCH_SIZE):
                # Calculate remaining time
                elapsed_time = time.time() - start_time # This is in seconds
                # remaining_time = max(0, total_timeout - elapsed_time) # BUG: total_timeout was ms
                remaining_time_seconds = max(0, total_timeout_for_processing_seconds - elapsed_time)

                if remaining_time_seconds <= 0:
                    # Add remaining rules to uncompleted list; they did not run.
                    remaining_rules = [
                        rule["metric"] for rule in protect_rules_copy[i:]
                    ]
                    all_uncompleted_rules.extend(remaining_rules)
                    for rule_name in remaining_rules:
                        all_refusals.append(
                            {
                                "rule": rule_name,
                                "status_code": None,
                                "code": "budget_exhausted",
                                "reason": None,
                            }
                        )
                        all_failure_reasons.append(
                            f"{rule_name} check was not run (budget_exhausted)"
                        )
                    all_failure_messages.append(_NOT_RUN_MESSAGE)
                    bool_check_fail = True
                    break

                rules_batch = protect_rules_copy[i : i + BATCH_SIZE]
                (
                    messages,
                    completed,
                    uncompleted,
                    failure_reasons,
                    batch_failed_rule,
                    refusals,
                ) = self._process_rules_batch(rules_batch, test_case, remaining_time_seconds)

                failed_rule.extend(batch_failed_rule)
                all_completed_rules.extend(completed)
                all_uncompleted_rules.extend(uncompleted)
                all_failure_reasons.extend(failure_reasons)
                all_refusals.extend(refusals)
                if messages:
                    all_failure_messages.extend(messages)
                    bool_check_fail = True
                    break

        final_processing_duration_seconds = time.time() - start_time

        ans = {
            "status": "failed" if all_failure_messages else "passed",
            "completed_rules": all_completed_rules,
            "uncompleted_rules": all_uncompleted_rules,
            "failed_rule": failed_rule,
            "messages": (
                all_failure_messages[0] if all_failure_messages else "All checks passed"
            ),
            "reasons": (
                all_failure_reasons if all_failure_reasons else ["All checks passed"]
            ),
            "time_taken": final_processing_duration_seconds, # Use final calculated duration in seconds
            # Checks the server refused or that failed to run (never a pass).
            "refusals": all_refusals,
        }

        if len(ans["uncompleted_rules"]) == len(protect_rules_copy):
            ans["reason"] = "No checks completed"

        # Pass only when every rule ran and none failed or was refused.
        if (
            bool_check_fail
            or all_failure_messages
            or all_refusals
            or all_uncompleted_rules
        ):
            ans["status"] = "failed"
            if not all_failure_messages:
                ans["messages"] = _NOT_RUN_MESSAGE
            if not all_failure_reasons:
                # A rule triggered without a reason text still failed.
                ans["reasons"] = (
                    ["Content failed the checks"]
                    if failed_rule
                    else ["Not all checks were completed"]
                )
        else:
            ans["status"] = "passed"
            # Echo the input only on a real pass.
            ans["messages"] = inputs_list[0]

        return ans

def protect(
    inputs,
    protect_rules,
    action="Response cannot be generated as the input fails the checks",
    reason=False,
    timeout=30000,
):
    return Protect().protect(inputs, protect_rules, action, reason, timeout)
