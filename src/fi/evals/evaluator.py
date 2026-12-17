import inspect
import json
import logging
import math
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from typing import Any, Dict, List, Optional, Union

from requests import Response

from fi._alk_internal.api.auth import APIKeyAuth, ResponseHandler, _decode_error_body
from fi._alk_internal.api.types import HttpMethod, RequestConfig
from fi.evals.execution import Execution, _normalize_status, _STATUS_MAP
from fi.evals.templates import EvalTemplate
from fi.evals.types import BatchRunResult, EvalResult, _exception_failure
from fi._alk_internal.utils.errors import (
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationHTTPError,
    EvaluationRefused,
    InvalidAuthError,
    InvalidValueType,
)
from fi._alk_internal.utils.routes import Routes

# When is_async is omitted, every evaluation (a single row or a batch) is sent
# once with is_async=True and each row is polled: backoff from 2 s up to 10 s,
# with one deadline for the whole call (the default; see poll_timeout).
_ASYNC_POLL_DEADLINE = 600.0
_ASYNC_POLL_FIRST_DELAY = 2.0
_ASYNC_POLL_MAX_DELAY = 10.0


def _coerce_to_api_input(value: Any) -> Any:
    """Serialize rich native Python objects into API-supported input values."""
    if isinstance(value, dict):
        return json.dumps(value)
    if isinstance(value, list):
        if all(isinstance(v, str) for v in value):
            return value
        if all(
            isinstance(v, list) and all(isinstance(x, str) for x in v)
            for v in value
        ):
            return value
        return json.dumps(value)
    return value


def _cases_to_columns(cases: List[Any]) -> Dict[str, List[Any]]:
    """Turn a list of test cases into the batch shape the api accepts.

    The api takes one dict whose values are per-case lists. Every case must be
    a dict with the same keys, and each column must hold only strings or only
    lists of strings, so no value is reshaped by batching.
    """
    if not cases:
        raise ValueError("inputs is an empty list; pass at least one test case")
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise TypeError(
                "inputs must be a dict or a list of dicts, one per test case; "
                f"test case {index} is {type(case).__name__}"
            )
    keys = list(cases[0])
    if not keys:
        raise ValueError("test case 0 has no inputs")
    columns: Dict[str, List[Any]] = {key: [] for key in keys}
    for index, case in enumerate(cases):
        if set(case) != set(keys):
            raise ValueError(
                f"test case {index} has inputs {sorted(case)}, but test case 0 "
                f"has {sorted(keys)}; every test case in a batch needs the same inputs"
            )
        for key in keys:
            columns[key].append(_coerce_to_api_input(case[key]))
    for key, values in columns.items():
        if all(isinstance(v, str) for v in values):
            continue
        if all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in values):
            continue
        raise TypeError(
            f"input {key!r} must be a string in every test case or a list of "
            "strings in every test case"
        )
    return columns


def _batch_size(inputs: Any) -> int:
    """Row count as the backend counts it.

    The backend treats the request as a batch only when the first input value
    is a list, and then takes row ``i`` from index ``i`` of every input for
    each index of that first list; anything else is one row.
    """
    if isinstance(inputs, dict) and inputs:
        first = next(iter(inputs.values()))
        if isinstance(first, list):
            return len(first)
    return 1


def _valid_poll_timeout(value: Any) -> float:
    """A poll deadline in seconds: a finite number greater than 0."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise InvalidValueType(
            value_name="poll_timeout",
            value=value,
            correct_type="a finite number of seconds greater than 0",
        )
    return float(value)


def _format_seconds(seconds: float) -> str:
    """Seconds as written by the caller: 600.0 as "600", 2.5 as "2.5"."""
    return str(int(seconds)) if float(seconds).is_integer() else str(seconds)


def _as_runtime(value: Any) -> int:
    """A polled row's runtime as the int EvalResult expects (0 when missing or unreadable)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _optional_str(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def _error_code(value: Any) -> Optional[str]:
    """The server's typed failure code, kept only when it is a non-empty string."""
    return value if isinstance(value, str) and value else None


def _present_eval_id(value: Any) -> Optional[str]:
    """An eval_id, kept only when it is a string that is not blank (as TypeScript checks it)."""
    return value if isinstance(value, str) and value.strip() else None


def _row_state(record: Any) -> str:
    """Whether a result record is "failed", "completed" or "incomplete".

    The same fields the TypeScript SDK reads: a record failed when ``failure``
    is True, ``passed`` is False, ``status`` or ``eval_status`` is "failed", or
    it has a non-empty ``error_message``. A record with any of those fields
    present but malformed is "incomplete".
    """
    if not isinstance(record, dict):
        return "incomplete"
    if (
        ("eval_status" in record and record["eval_status"] not in ("completed", "failed"))
        or ("failure" in record and not isinstance(record["failure"], bool))
        or ("passed" in record and not isinstance(record["passed"], bool))
        or ("status" in record and record["status"] not in ("completed", "passed", "failed"))
        or (record.get("error_message") is not None and not isinstance(record["error_message"], str))
    ):
        return "incomplete"
    if (
        record.get("failure") is True
        or record.get("passed") is False
        or record.get("status") == "failed"
        or record.get("eval_status") == "failed"
        or record.get("error_message")
    ):
        return "failed"
    return "completed"


def _failed_row_error_code(record: Dict[str, Any], parent: Any) -> Optional[str]:
    """A row's error_code, read from its own record and only when the row failed.

    The row failed when it, or the group it is listed in, is marked failed, and
    neither is malformed. A row that did not fail never carries a code.
    """
    states = (_row_state(parent), _row_state(record))
    if "incomplete" in states or "failed" not in states:
        return None
    return _error_code(record.get("error_code"))


def _body_error_code(body: Any) -> Optional[str]:
    """The top-level ``error_code`` of a decoded error reply body, if it has a usable one."""
    return _error_code(body.get("error_code")) if isinstance(body, dict) else None


# The message of the backend's JSON error (HTTP 400) for an unknown eval_id.
# The error envelope carries no code specific to this case, so the message is matched.
_EVALUATION_NOT_FOUND = "Evaluation not found."


def _is_missing_evaluation(response: Any) -> bool:
    """True only when the body is the backend's JSON error for an unknown eval_id."""
    try:
        body = response.json()
    except Exception:
        return False
    if not isinstance(body, dict) or body.get("status") is not False:
        return False
    return any(
        isinstance(body.get(key), str) and body[key].strip() == _EVALUATION_NOT_FOUND
        for key in ("result", "message", "detail", "error")
    )


def _http_failure(response: Any, code: Any) -> str:
    """An HTTP failure as shown in a row's reason, e.g. "HTTP 400 (content-type text/html)"."""
    content_type = str((getattr(response, "headers", None) or {}).get("Content-Type") or "").strip()
    if not content_type:
        return f"HTTP {code} (no content-type)"
    return f"HTTP {code} (content-type {content_type})"


def _error_body(response: Any) -> Any:
    """An HTTP error response's decoded JSON body; None when it cannot be decoded."""
    return _decode_error_body(response)


def _error_details(response: Any, body: Any) -> tuple[Optional[str], Optional[str]]:
    """An HTTP error response's (content type, server error code); None when absent."""
    content_type = str((getattr(response, "headers", None) or {}).get("Content-Type") or "").strip()
    code = body.get("code") if isinstance(body, dict) else None
    return content_type or None, code if isinstance(code, str) else None


# The message of every failed result read. The response body is never part of it.
_RESULT_READ_FAILED = "Could not read the evaluation result"


class _InvalidEvalResponse(ValueError):
    """A successful HTTP response could not be parsed as evaluation results."""


_CLOSING_TRY_AGAIN = re.compile(
    r"(?i)(?:^|(?<=[.!?;]\s))(?:\s*(?:please\s+)?try\s+again(?:\s+later)?[.!\s]*)$"
)


def _unrun_batch_reason(denial: EvaluationBatchDenied, failed_index: int) -> str:
    """Reason attached to items that did not run after a stopped batch."""
    raw = str(denial).strip()
    if "failed_index" in raw and not _CLOSING_TRY_AGAIN.search(raw):
        return raw
    cleaned = _CLOSING_TRY_AGAIN.sub("", raw).strip().rstrip(";,")
    guidance = (
        f"Batch stopped at index {failed_index}; this item did not run. "
        f"Retry only items at or after index {failed_index}."
    )
    if cleaned:
        return f"{guidance} ({cleaned})"
    return guidance


class EvalResponseHandler(ResponseHandler[BatchRunResult, None]):
    """Handles responses for evaluation requests"""

    @classmethod
    def _parse_success(cls, response: Response) -> BatchRunResult:
        try:
            return cls.convert_to_batch_results(response.json())
        except (ValueError, TypeError, AttributeError) as exc:
            raise _InvalidEvalResponse(str(exc)) from exc

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        body = _error_body(response)
        cls._raise_if_batch_denied(response, body)
        cls._raise_http_error(response, body)

    @classmethod
    def _raise_http_error(
        cls, response: Response, body: Any, message: Optional[str] = None
    ) -> None:
        """Raise the typed error for an HTTP error status.

        403 raises InvalidAuthError; 400 EvaluationBadRequestError; another 4xx
        but a 408 timeout EvaluationRefused; any other status EvaluationHTTPError.
        Each HTTP error carries the status, content type and server error code.
        A given ``message`` replaces the default one, which quotes the response.
        """
        if response.status_code == 403:
            raise InvalidAuthError()
        content_type, code = _error_details(response, body)
        server_error_code = _body_error_code(body)
        if response.status_code == 400:
            raise EvaluationBadRequestError(
                message
                or (
                    "Evaluation failed with a 400 Bad Request. Please check your "
                    "input data and evaluation configuration. "
                    f"Response: {response.text}"
                ),
                content_type=content_type,
                code=code,
                server_error_code=server_error_code,
            )
        # Any other 4xx but a 408 timeout is the server refusing the request.
        if 400 <= response.status_code < 500 and response.status_code != 408:
            raise EvaluationRefused(
                message
                or f"Error in evaluation: {response.status_code}, response: {response.text}",
                status_code=response.status_code,
                content_type=content_type,
                code=code,
                server_error_code=server_error_code,
            )
        raise EvaluationHTTPError(
            message
            or f"Error in evaluation: {response.status_code}, response: {response.text}",
            status_code=response.status_code,
            content_type=content_type,
            code=code,
        )

    @classmethod
    def _raise_if_batch_denied(cls, response: Response, body: Any) -> None:
        """Raise EvaluationBatchDenied when the response reports a stopped batch.

        ``body`` is the response's decoded JSON body (None when unreadable). The
        response reports items that already ran in ``completed_results`` and
        the first item that did not run in ``failed_index``. For 402 and 429,
        any ``completed_results`` list (including empty) stops retries; for any
        other status, a non-empty list stops retries so already-run items are
        kept and never resent.
        """
        if not isinstance(body, dict):
            return
        completed_results = body.get("completed_results")
        if not isinstance(completed_results, list):
            return
        if not completed_results and response.status_code not in (402, 429):
            return
        failed_index = body.get("failed_index")
        if (
            isinstance(failed_index, bool)
            or not isinstance(failed_index, int)
            or failed_index < 0
        ):
            failed_index = None
        default_message = (
            f"Evaluation refused by a usage limit ({response.status_code})"
            if response.status_code in (402, 429)
            else f"Evaluation stopped partway ({response.status_code})"
        )
        raise EvaluationBatchDenied(
            message=str(
                body.get("message")
                or body.get("detail")
                or body.get("result")
                or default_message
            ),
            status_code=response.status_code,
            code=body.get("code"),
            completed_results=completed_results,
            failed_index=failed_index,
            server_error_code=_error_code(body.get("error_code")),
        )

    @classmethod
    def convert_to_batch_results(cls, response: Dict[str, Any]) -> BatchRunResult:
        """
        Convert API response to BatchRunResult

        Args:
            response: Raw API response dictionary

        Returns:
            BatchRunResult containing evaluation results
        """
        eval_results = []

        # The revamped backend (post 2026-04-12) returns pure snake_case:
        #   {"result": [{"evaluations": [
        #       {"name", "reason", "runtime", "output", "output_type",
        #        "eval_id", "model"?, "error_localizer_enabled"?,
        #        "error_localizer"?}
        #   ]}]}
        # Async / error-localization paths may return the eval wrapped in
        # {"eval_status": "...", "result": <eval>} — handle that too.
        for result in response.get("result", []) or []:
            if isinstance(result, dict) and "evaluations" in result:
                entries = result.get("evaluations", []) or []
            else:
                entries = [result] if isinstance(result, dict) else []

            for evaluation in entries:
                if not isinstance(evaluation, dict):
                    continue
                eval_results.append(
                    EvalResult(
                        name=evaluation.get("name", ""),
                        output=evaluation.get("output", evaluation.get("value")),
                        reason=evaluation.get("reason", ""),
                        runtime=evaluation.get("runtime", 0),
                        output_type=evaluation.get("output_type", ""),
                        eval_id=evaluation.get("eval_id", ""),
                        model=evaluation.get("model"),
                        error_localizer_enabled=evaluation.get(
                            "error_localizer_enabled"
                        ),
                        error_localizer=evaluation.get("error_localizer"),
                        skipped_step=evaluation.get("skipped_step"),
                        refusal_code=_error_code(evaluation.get("error_code")),
                        # Only a failed row carries a code, from its own record.
                        # Its group is `result` (a flat row is its own group).
                        error_code=_failed_row_error_code(evaluation, result),
                    )
                )

        return BatchRunResult(eval_results=eval_results)


class _AsyncAckResponseHandler(EvalResponseHandler):
    @classmethod
    def convert_to_batch_results(cls, body: Dict[str, Any]) -> BatchRunResult:
        # An acknowledgement has ids, not verdicts. Keep empty slots so a
        # missing id cannot shift the following result onto the wrong input.
        if not isinstance(body, dict):
            raise ValueError("Invalid async evaluation acknowledgement")
        if body.get("status", True) is not True:
            raise RuntimeError("Async evaluation request failed")
        groups = body.get("result")
        rows: List[Optional[EvalResult]] = []
        for group in groups if isinstance(groups, list) else []:
            entries = group.get("evaluations", [group]) if isinstance(group, dict) else [None]
            for entry in entries if isinstance(entries, list) else [None]:
                if not isinstance(entry, dict) or _present_eval_id(entry.get("eval_id")) is None:
                    # An entry without an eval_id is never polled; it keeps its own code and name.
                    code = _error_code(entry.get("error_code")) if isinstance(entry, dict) else None
                    entry_name = entry.get("name") if isinstance(entry, dict) and isinstance(entry.get("name"), str) else ""
                    rows.append(EvalResult(name=entry_name, runtime=0, error_code=code) if (code or entry_name) else None)
                    continue
                rows.append(EvalResult(
                    name=entry.get("name") if isinstance(entry.get("name"), str) else "",
                    eval_id=entry["eval_id"], runtime=0,
                ))
        return BatchRunResult(eval_results=rows)


class EvalInfoResponseHandler(ResponseHandler[dict, None]):
    """Handles responses for evaluation info requests"""

    @classmethod
    def _parse_success(cls, response: Response) -> dict:
        data = response.json()
        if "result" in data:
            return data["result"]
        else:
            raise Exception(f"Failed to get evaluation info: {data}")

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code == 400:
            response.raise_for_status()
        if response.status_code == 403:
            raise InvalidAuthError()
        raise Exception(f"Failed to get evaluation info: {response.status_code}")


class Evaluator(APIKeyAuth):
    """Client for evaluating LLM test cases"""

    def __init__(
        self,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        poll_timeout: float = _ASYNC_POLL_DEADLINE,
        **kwargs,
    ) -> None:
        """
        Initialize the Eval Client

        Args:
            fi_api_key: API key
            fi_secret_key: Secret key
            fi_base_url: Base URL
            poll_timeout: Deadline in seconds (default 600) for polling the
                rows of an :py:meth:`evaluate` call made with ``is_async``
                unset; one deadline covers every row of the call. Must be a
                finite number greater than 0, otherwise ``InvalidValueType``
                is raised. A call can override it with its own
                ``poll_timeout``.

        Keyword Args:
            timeout: Optional timeout value in seconds (default: 200)
            max_queue_bound: Optional maximum queue size (default: 5000)
            max_workers: Optional maximum number of workers (default: 8)
            langfuse_secret_key: Optional Langfuse secret key
            langfuse_public_key: Optional Langfuse public key
            langfuse_host: Optional Langfuse host
        """
        self._poll_timeout = _valid_poll_timeout(poll_timeout)
        super().__init__(fi_api_key, fi_secret_key, fi_base_url, **kwargs)
        self._max_workers = kwargs.get("max_workers", 8)  # Default to 8 if not provided
        
        # Handle Langfuse credentials
        self.langfuse_secret_key = kwargs.get("langfuse_secret_key") or os.getenv("LANGFUSE_SECRET_KEY")
        self.langfuse_public_key = kwargs.get("langfuse_public_key") or os.getenv("LANGFUSE_PUBLIC_KEY")
        self.langfuse_host = kwargs.get("langfuse_host") or os.getenv("LANGFUSE_HOST")

        # Instance-level cache for _get_eval_info results.
        # Previously decorated with @lru_cache, but @lru_cache on a bound
        # method (one taking `self`) holds a strong reference to the
        # instance via the cache key, preventing the Evaluator from being
        # garbage-collected. In long-running processes (Celery / Temporal
        # workers, FastAPI lifespans) that creates a slow memory leak.
        self._eval_info_cache: Dict[str, Dict[str, Any]] = {}

        # Clock and sleep used while polling async rows (replaceable in tests).
        self._clock = time.monotonic
        self._sleep = time.sleep


    def evaluate(
        self,
        eval_templates: Union[str, type[EvalTemplate]],
        inputs: Union[Dict[str, Any], List[Dict[str, Any]]],
        timeout: Optional[int] = None,
        model_name: Optional[str] = None,
        custom_eval_name: Optional[str] = None,
        trace_eval: Optional[bool] = False,
        platform: Optional[str] = None,
        is_async: Optional[bool] = None,
        error_localizer: Optional[bool] = False,
        eval_config: Optional[Dict[str, Any]] = None,
        poll_timeout: Optional[float] = None,
        **kwargs,
    ) -> BatchRunResult:
        """
        Run a single or batch of evaluations independently

        Args:
            eval_templates: Evaluation name string (e.g., "Factual Accuracy")
            inputs: Single test case or list of test cases. A list is sent as
                one batch; every case needs the same inputs, and each input must
                be a string in every case or a list of strings in every case.
            timeout: Optional timeout value for the evaluation
            model_name: Optional model name to use for the evaluation for Future AGI Agents
            span_id: Optional span_id to attach to the evaluation. If not provided, it will be retrieved from the OpenTelemetry context if available.
            custom_eval_name: Optional custom evaluation name to use for the evaluation. If not provided, eval will not be added to the span.
            is_async: Leave unset (the default) and every evaluation, a
                single row or a batch (rows counted as the backend does: the
                length of the first input value when it is a list), is sent
                once as an async evaluation and every row is polled until it
                finishes, for at most ``poll_timeout`` seconds in total. A
                completed row is mapped exactly as a blocking evaluation maps
                it, with the same defaults for missing fields, except that a
                missing ``eval_id`` is filled with the polled id. ``True``
                returns only the acknowledgement (each row's ``eval_id``, no
                output); fetch the result later with
                :py:meth:`get_eval_result` or :py:meth:`get_execution`.
                ``False`` blocks on one request. Every evaluation POST
                (unset, ``True`` or ``False``) carries an ``Idempotency-Key``
                header, a new UUID4 for each call; the polls carry none.
            poll_timeout: Deadline in seconds for polling the rows when
                ``is_async`` is unset. ``None`` (the default) uses the
                client's ``poll_timeout`` (600 unless set on the
                :py:class:`Evaluator`). Must be a finite number greater than
                0, otherwise ``InvalidValueType`` is raised before anything
                is sent.
        Returns:
            BatchRunResult containing evaluation results, one per row in input
            order. A polled row that has not finished by the deadline has
            ``output=None``, its ``eval_id`` and a reason saying it timed out
            after the deadline in seconds actually used, naming that id and
            how to fetch it later with :py:meth:`get_eval_result`; a row whose
            status cannot be read also names its id. Neither is sent again.

        Raises:
            InvalidValueType: If ``poll_timeout`` is not a finite number
                greater than 0
            ValidationError: If the inputs do not match the evaluation templates
            TypeError, ValueError: If a list of test cases cannot be sent as one
                batch; nothing is sent in that case
            Exception: If the API request fails
        """
        deadline_seconds = (
            self._poll_timeout
            if poll_timeout is None
            else _valid_poll_timeout(poll_timeout)
        )
        if platform:
            if isinstance(eval_templates, str) and isinstance(inputs, dict) and custom_eval_name:
                return self._configure_evaluations(
                    eval_templates=eval_templates,
                    inputs=inputs,
                    platform=platform,
                    custom_eval_name=custom_eval_name,
                    model_name=model_name,
                    **kwargs
                )
            else:
                raise ValueError("Invalid arguments for platform configuration")


        def _extract_name(t) -> str | None:
            if isinstance(t, str):
                return t
            if isinstance(t, EvalTemplate):
                return t.eval_name
            if inspect.isclass(t) and issubclass(t, EvalTemplate):
                return t.eval_name
            return None
          
        eval_name = _extract_name(
            eval_templates[0] if isinstance(eval_templates, list) else eval_templates
        )

        span_id = None
        project_name = None
        if trace_eval:
            if not custom_eval_name:
                trace_eval = False
                logging.warning("Failed to trace the evaluation. Please set the custom_eval_name.")
            else:
                try:
                    from opentelemetry import trace

                    current_span = trace.get_current_span()
                    if current_span and current_span.is_recording():
                        span_context = current_span.get_span_context()
                        if span_context.is_valid:
                            span_id = format(span_context.span_id, "016x")
                            tracer_provider = trace.get_tracer_provider()
                            if hasattr(tracer_provider, "resource"):
                                attributes = tracer_provider.resource.attributes
                                project_name = attributes.get("project_name")

                    if not project_name:
                        trace_eval = False
                        logging.warning(
                            "Could not determine project_name from OpenTelemetry context. "
                            "Skipping trace_eval for this evaluation."
                        )

                except ImportError:
                    logging.exception(
                        "Future AGI SDK not found. "
                        "Please install 'fi-instrumentation-otel' to automatically enrich the evaluation with project context."
                    )
                    return

        if eval_name is None:
            raise TypeError(
                "Unsupported eval_templates argument. "
                "Expect eval template class/obj or name str."
            )

        # A list of test cases is sent as one batch of per-input columns, so it
        # gets the same key mapping and value conversion as a dict below. A
        # list that cannot be batched is refused here instead of being posted.
        if isinstance(inputs, list):
            inputs = _cases_to_columns(inputs)

        # Dynamic registry: filter user-supplied inputs to only the keys the
        # backend currently accepts for this eval. The api rejects supersets
        # (e.g. {output,input,context} for a template that only wants
        # {output}), so this can't be a pass-through. If the registry fetch
        # fails or the name is unknown, leave inputs untouched.
        if kwargs.get("skip_input_mapping") is not True and isinstance(inputs, dict):
            try:
                from fi.evals.core.cloud_registry import map_inputs_to_backend
                inputs = map_inputs_to_backend(
                    eval_name,
                    inputs,
                    base_url=self._base_url,
                    api_key=self._fi_api_key,
                    secret_key=self._fi_secret_key,
                )
            except Exception as exc:
                logging.debug("Dynamic input mapping skipped: %s", exc)

        # The api validator accepts only strings, list[str], or list[list[str]].
        # JSON-serialize dict / list-of-dicts values (e.g. conversation messages)
        # so users can pass native Python objects without manually stringifying.
        # Columns built from a list of test cases are already in that shape.
        if isinstance(inputs, dict):
            inputs = {k: _coerce_to_api_input(v) for k, v in inputs.items()}

        # With is_async omitted, every evaluation (a single row included) is
        # sent once as async and its rows are polled. An explicit value is
        # sent as given: False is one blocking request, True returns the
        # acknowledgement.
        row_count = _batch_size(inputs)
        poll_rows = is_async is None
        send_async = bool(is_async) or poll_rows
        # One key per evaluate() call, whatever is_async is, on the evaluation
        # POST only (never on the polls). A connect retry of that POST reuses it.
        post_headers = {"Idempotency-Key": str(uuid.uuid4())}

        final_api_payload = {
            "eval_name": eval_name,
            "inputs": inputs,
            "model": model_name,
            "span_id": span_id,
            "custom_eval_name": custom_eval_name,
            "trace_eval": trace_eval,
            "is_async": send_async,
            "error_localizer": error_localizer,
        }

        if eval_config:
            final_api_payload["config"] = {"params": eval_config}

        
        all_results = []
        failed_inputs = []
        # Rows the backend accepted for async evaluation, still to be polled.
        accepted: Optional[List[Optional[EvalResult]]] = None
        # HTTP status of a response that stopped a batch partway (None otherwise).
        stopped_status_code: Optional[int] = None
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            # Submit the batch only once
            future = executor.submit(
                self.request,
                config=RequestConfig(
                    method=HttpMethod.POST,
                    url=f"{self._base_url}/{Routes.evaluatev2.value}",
                    json=final_api_payload,
                    headers=post_headers,
                    timeout=timeout or self._default_timeout,
                ),
                response_handler=_AsyncAckResponseHandler if poll_rows else EvalResponseHandler,
            )
            future_to_input = {future: inputs}  # map single future to all inputs

            for future in as_completed(future_to_input):
                try:
                    response: BatchRunResult = future.result(timeout=timeout or self._default_timeout)
                    if poll_rows:
                        # An empty batch (row_count 0) polls whatever the
                        # backend acknowledged rather than dropping it.
                        size = row_count or len(response.eval_results)
                        accepted = response.eval_results[:size]
                        accepted.extend([None] * (size - len(accepted)))
                    else:
                        all_results.extend(response.eval_results)
                except (TimeoutError, FutureTimeout):
                    input_case = future_to_input[future]
                    logging.error(f"Evaluation timed out for input: {input_case}")
                    failed_inputs.append(input_case)
                    all_results.append(
                        EvalResult(
                            name=eval_name,
                            output=None,
                            reason=f"Evaluation timed out after {timeout or self._default_timeout}s",
                            poll_failure="unfinished",
                            runtime=0,
                        )
                    )
                except EvaluationBatchDenied as denial:
                    # Trust only the prefix backed by both progress fields. A denial
                    # means at least one submitted input did not run.
                    stopped_status_code = denial.status_code
                    size = _batch_size(inputs)
                    rows = denial.completed_results
                    failed_index = denial.failed_index if denial.failed_index is not None else len(rows)
                    prefix_size = max(0, min(failed_index, len(rows), size))
                    for row in rows[:prefix_size]:
                        try:
                            (parsed,) = EvalResponseHandler.convert_to_batch_results(
                                {"result": [{"evaluations": [row]}]}
                            ).eval_results
                        except Exception:
                            parsed = EvalResult(
                                name=eval_name,
                                output=None,
                                reason=_unrun_batch_reason(denial, len(all_results)),
                                runtime=0,
                                status_code=denial.status_code,
                                poll_failure="invalid",
                            )
                        all_results.append(parsed)
                    refused = size - prefix_size
                    reason = _unrun_batch_reason(denial, prefix_size)
                    logging.getLogger(__name__).error(
                        f"Evaluation refused for {refused} item(s) from index "
                        f"{prefix_size}: {denial}"
                    )
                    failed_inputs.append(future_to_input[future])
                    all_results.extend(
                        EvalResult(
                            name=eval_name,
                            output=None,
                            reason=reason,
                            runtime=0,
                            status_code=denial.status_code,
                            poll_failure="request_error",
                            error_code=denial.server_error_code,
                        )
                        for _ in range(refused)
                    )
                except Exception as exc:
                    input_case = future_to_input[future]
                    logging.error(f"Evaluation failed for input {input_case}: {str(exc)}")
                    failed_inputs.append(input_case)
                    # Only a server refusal carries its HTTP status.
                    status = exc.status_code if isinstance(exc, EvaluationRefused) else None
                    code = exc.server_error_code if isinstance(exc, EvaluationRefused) else None
                    if isinstance(exc, InvalidAuthError):
                        status = 403
                    all_results.append(
                        EvalResult(
                            name=eval_name,
                            output=None,
                            reason=str(exc),
                            runtime=0,
                            status_code=status,
                            poll_failure=(
                                "invalid" if isinstance(exc, _InvalidEvalResponse) else _exception_failure(exc)
                            ),
                            error_code=code,
                        )
                    )

        if accepted is not None:
            # The POST is never sent again; only each row's status is read.
            all_results.extend(
                self._poll_async_rows(
                    accepted, eval_name, timeout or self._default_timeout,
                    deadline_seconds,
                )
            )

        if failed_inputs:
            logging.warning(f"Failed to evaluate {len(failed_inputs)} inputs out of {len(inputs)} total inputs")

        # Automatically enrich current span with evaluation results
        result = BatchRunResult(
            eval_results=all_results,
            stopped_status_code=stopped_status_code,
        )
        try:
            from fi.evals.otel.enrichment import enrich_span_with_batch_result, is_auto_enrichment_enabled
            if is_auto_enrichment_enabled():
                enriched_count = enrich_span_with_batch_result(result)
                if enriched_count > 0:
                    logging.debug(f"Enriched active span with {enriched_count} evaluation results")
        except ImportError:
            pass  # OTEL enrichment not available
        except Exception as e:
            logging.debug(f"Failed to enrich span with evaluation results: {e}")

        return result

    def _poll_async_rows(
        self,
        accepted: List[Optional[EvalResult]],
        eval_name: str,
        request_timeout: float,
        poll_timeout: float = _ASYNC_POLL_DEADLINE,
    ) -> List[EvalResult]:
        """Poll every accepted row until it finishes or the call's deadline passes.

        ``poll_timeout`` is the deadline in seconds for all rows together.
        Returns one result per accepted row, in the same order. Never raises
        and never sends the evaluation again: a row still running at the
        deadline comes back with ``output=None``, its ``eval_id`` and a reason
        saying it timed out after ``poll_timeout`` seconds and naming that id,
        so the caller can fetch it later. A row whose last read was an HTTP
        error comes back as a ``request_error`` naming that status and the
        response's content type.
        """
        deadline = self._clock() + poll_timeout
        results: List[Optional[EvalResult]] = [None] * len(accepted)
        names: Dict[int, str] = {}
        pending: Dict[int, str] = {}
        last_status: Dict[int, str] = {}
        # The HTTP error of a row's last read, while it is one.
        unread: Dict[int, str] = {}
        for index, row in enumerate(accepted):
            names[index] = getattr(row, "name", None) or eval_name
            eval_id = _present_eval_id(getattr(row, "eval_id", None))
            if eval_id is not None:
                pending[index] = eval_id
                last_status[index] = "pending"
            else:
                results[index] = EvalResult(
                    name=names[index],
                    output=None,
                    reason="EVALUATION_RESULT_INVALID: async acknowledgement is missing an eval_id.",
                    poll_failure="invalid",
                    runtime=0,
                    error_code=getattr(row, "error_code", None),
                )

        delay = _ASYNC_POLL_FIRST_DELAY
        while pending:
            remaining = deadline - self._clock()
            if remaining < 2:
                break
            self._sleep(min(delay, remaining))
            delay = min(delay * 2, _ASYNC_POLL_MAX_DELAY)
            for index, eval_id in list(pending.items()):
                remaining = deadline - self._clock()
                if remaining < 2:
                    break
                # requests applies connect and read timeouts separately.
                phase = max(1.0, min(request_timeout, remaining) / 2)
                status, row, failure = self._fetch_async_row(eval_id, names[index], (phase, phase))
                last_status[index] = status
                if failure is not None:
                    unread[index] = failure
                elif status != "status unavailable":
                    # A dropped connection does not clear an earlier HTTP error.
                    unread.pop(index, None)
                if row is not None:
                    results[index] = row
                    del pending[index]

        waited = _format_seconds(poll_timeout)
        for index, eval_id in pending.items():
            if index in unread:
                reason = (
                    f"Could not read the result of evaluation {eval_id}: {unread[index]} "
                    "until the deadline. It was not sent again; fetch it later with "
                    f"get_eval_result('{eval_id}')."
                )
                logging.getLogger(__name__).warning(reason)
                results[index] = EvalResult(
                    name=names[index],
                    output=None,
                    poll_failure="request_error",
                    reason=reason,
                    runtime=0,
                    eval_id=eval_id,
                )
                continue
            logging.getLogger(__name__).warning(
                f"Evaluation {eval_id} timed out after {waited} seconds and "
                f"did not finish (last status: {last_status[index]})"
            )
            results[index] = EvalResult(
                name=names[index],
                output=None,
                poll_failure="unfinished",
                reason=(
                    f"Evaluation {eval_id} timed out after {waited} seconds and "
                    f"did not finish (last status: {last_status[index]}). "
                    f"It was not sent again; fetch it later with get_eval_result('{eval_id}')."
                ),
                runtime=0,
                eval_id=eval_id,
            )
        return results

    def _fetch_async_row(
        self, eval_id: str, name: str, timeout: tuple[float, float]
    ) -> tuple[str, Optional[EvalResult], Optional[str]]:
        """Read once: (status, final row or None, HTTP error of this read or None).

        Only auth errors (401/403) and the backend's JSON error for an unknown
        eval_id (400) are final. Retry other HTTP and transport failures under
        the batch deadline, including 404 while a newly submitted id becomes
        visible and any error whose body is not that JSON error.
        """
        try:
            response = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=f"{self._base_url}/{Routes.get_eval_result.value}",
                    params={"eval_id": eval_id},
                    timeout=timeout,
                    # The poll loop is the retry, so a slow GET cannot outrun the deadline.
                    retry_attempts=1,
                ),
            )
        except Exception:
            return "status unavailable", None, None

        code = getattr(response, "status_code", None)
        if code != 200:
            if code in (401, 403) or (code == 400 and _is_missing_evaluation(response)):
                return f"HTTP {code}", EvalResult(
                    name=name,
                    output=None,
                    reason=f"Could not read the result of evaluation {eval_id}: HTTP {code}.",
                    poll_failure="request_error",
                    runtime=0,
                    eval_id=eval_id,
                ), None
            return f"HTTP {code}", None, _http_failure(response, code)

        try:
            body = response.json()
        except (ValueError, OSError):
            return "unreadable status", None, None
        payload = body.get("result") if isinstance(body, dict) else None
        raw_status = payload.get("eval_status") if isinstance(payload, dict) else None
        status = _STATUS_MAP.get(raw_status) if isinstance(raw_status, str) else None
        inner = payload.get("result") if isinstance(payload, dict) else None
        if (status is None or body.get("status", True) is not True
                or (status == "completed" and not isinstance(inner, dict))):
            return "invalid", EvalResult(
                name=name, output=None, runtime=0, eval_id=eval_id,
                reason=f"EVALUATION_RESULT_INVALID: invalid result for evaluation {eval_id}.",
                poll_failure="invalid",
            ), None
        if status in ("pending", "processing"):
            return status, None, None
        record = inner if isinstance(inner, dict) else payload

        try:
            if status == "completed":
                # The blocking parser maps the record, so a polled row has the
                # same fields and defaults ("" for a missing name, reason or
                # output_type; runtime and model as received), except that a
                # missing eval_id is filled with the polled id.
                row, = EvalResponseHandler.convert_to_batch_results(
                    {"result": [{"evaluations": [record]}]}
                ).eval_results
                if not row.eval_id:
                    row = row.model_copy(update={"eval_id": eval_id})
                return status, row, None
            # Failed: the same shape as a refused or failed synchronous row.
            # A denial gets the status the backend would have answered a
            # blocking request with: 429 for a rate limit, 402 for a usage limit.
            denial = record.get("denial")
            status_code = None
            if isinstance(denial, dict):
                denial_code = str(denial.get("code") or "").lower()
                status_code = 429 if denial_code == "rate_limited" else 402
            message = record.get("error_message") or record.get("reason")
            if not message and isinstance(inner, str):
                message = inner
            return status, EvalResult(
                name=_optional_str(record.get("name")) or name,
                output=None,
                reason=str(message) if message else f"Evaluation {eval_id} failed",
                poll_failure="failed",
                runtime=_as_runtime(record.get("runtime")),
                output_type=_optional_str(record.get("output_type")),
                eval_id=str(record.get("eval_id") or eval_id),
                model=_optional_str(record.get("model")),
                status_code=status_code,
                # Only the row's own record carries its code: never the poll
                # result around it (a row without a record has no code).
                error_code=(
                    _error_code(inner.get("error_code"))
                    if isinstance(inner, dict) else None
                ),
            ), None
        except Exception as exc:
            return status, EvalResult(
                name=name,
                output=None,
                reason=f"Could not parse the result of evaluation {eval_id}: {exc}",
                poll_failure="invalid",
                runtime=0,
                eval_id=eval_id,
            ), None


    def get_eval_result(self, eval_id: str):
        """
        Get the raw evaluation status payload by ID (unparsed).

        For a higher-level handle that understands the status envelope
        and can be awaited, see :py:meth:`get_execution`.

        A non-2xx response raises the error the evaluation request raises for
        that status: ``InvalidAuthError`` for 403, otherwise an
        ``EvaluationHTTPError`` (``EvaluationBadRequestError`` for 400,
        ``EvaluationRefused`` for another 4xx but 408) carrying the status,
        the content type and the server's error code. Its message is fixed and
        never includes the response body.
        """
        url = f"{self._base_url}/{Routes.get_eval_result.value}"
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=url,
                params={"eval_id": eval_id},
                timeout=self._default_timeout,
            ),
        )
        if not 200 <= response.status_code < 300:
            # A result read submits nothing, so no batch-denial check applies.
            EvalResponseHandler._raise_http_error(
                response, _error_body(response), message=_RESULT_READ_FAILED
            )

        return response.json()

    # ------------------------------------------------------------------
    # Async submission / execution handles
    # ------------------------------------------------------------------

    def submit(
        self,
        eval_templates: Union[str, type[EvalTemplate]],
        inputs: Dict[str, Any],
        *,
        model_name: Optional[str] = None,
        custom_eval_name: Optional[str] = None,
        trace_eval: bool = False,
        error_localizer: bool = False,
        timeout: Optional[int] = None,
        **kwargs: Any,
    ) -> Execution:
        """
        Submit an eval for async execution and return an :class:`Execution`
        handle immediately. Use ``handle.wait()`` or
        :py:meth:`get_execution` to poll for completion.

        This is the non-blocking equivalent of :py:meth:`evaluate` —
        internally it always sets ``is_async=True`` so the backend records
        the evaluation and starts a worker without holding the HTTP
        connection open.
        """

        def _extract_name(t: Any) -> Optional[str]:
            if isinstance(t, str):
                return t
            if isinstance(t, EvalTemplate):
                return t.eval_name
            if inspect.isclass(t) and issubclass(t, EvalTemplate):
                return t.eval_name
            return None

        eval_name = _extract_name(
            eval_templates[0] if isinstance(eval_templates, list) else eval_templates
        )
        if eval_name is None:
            raise TypeError(
                "Unsupported eval_templates argument. "
                "Expect eval template class/obj or name str."
            )

        payload = {
            "eval_name": eval_name,
            "inputs": inputs,
            "model": model_name,
            "span_id": kwargs.get("span_id"),
            "custom_eval_name": custom_eval_name,
            "trace_eval": trace_eval,
            "is_async": True,
            "error_localizer": error_localizer,
        }

        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=f"{self._base_url}/{Routes.evaluatev2.value}",
                json=payload,
                timeout=timeout or self._default_timeout,
            ),
        )
        body = response.json() if hasattr(response, "json") else {}

        # Backend responds with:
        #   {"status": true,  "result": [{"evaluations": [{name, output_type, eval_id}]}]}
        # on success, or
        #   {"status": false, "result": {...error dict...}}
        # on validation failure.
        if not body.get("status", True):
            raise RuntimeError(
                f"Async submit rejected by backend: {body.get('result')}"
            )

        results = body.get("result") or []
        if not isinstance(results, list) or not results:
            raise RuntimeError(
                f"Async submit did not return a result list (response: {body})"
            )
        evaluations = results[0].get("evaluations") or []
        first_eval = evaluations[0] if evaluations else {}
        execution_id = first_eval.get("eval_id")
        if not execution_id:
            raise RuntimeError(
                f"Async submit did not return an eval_id (response: {body})"
            )

        handle = Execution(
            id=str(execution_id),
            kind="eval",
            status="pending",
        )
        handle._refresher = lambda eid=execution_id: self._refresh_eval_execution(eid)
        return handle

    def get_execution(self, execution_id: str) -> Execution:
        """
        Fetch the latest state of an async single-eval execution by ID.

        Returns an :class:`Execution` handle with an attached refresher
        closure — call ``handle.wait()`` to block until completion.
        """
        handle = self._refresh_eval_execution(execution_id)
        handle._refresher = (
            lambda eid=execution_id: self._refresh_eval_execution(eid)
        )
        return handle

    def _refresh_eval_execution(self, execution_id: str) -> Execution:
        url = f"{self._base_url}/{Routes.get_eval_result.value}"
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=url,
                params={"eval_id": execution_id},
                timeout=self._default_timeout,
            ),
        )
        if getattr(response, "status_code", 200) >= 400:
            EvalInfoResponseHandler._handle_error(response)
        body = response.json() if hasattr(response, "json") else {}
        # Envelope: {"status": true, "result": {"eval_status": ..., "result": <body|str>}}
        payload = body.get("result") or {}
        status = _normalize_status(payload.get("eval_status"))
        raw_result = payload.get("result")
        error_message = payload.get("error_message")

        parsed_result: Any = None
        error_localizer: Optional[Dict[str, Any]] = None
        if isinstance(raw_result, dict):
            # Completed / failed state — full eval record.
            error_message = raw_result.get("error_message") or error_message
            reason = raw_result.get("reason")
            if status == "failed" and not reason:
                reason = _optional_str(error_message)
            parsed_result = EvalResult(
                name=raw_result.get("name", ""),
                output=raw_result.get("output", raw_result.get("value")),
                reason=reason,
                poll_failure="failed" if status == "failed" else None,
                runtime=raw_result.get("runtime", 0),
                output_type=raw_result.get("output_type"),
                eval_id=str(raw_result.get("eval_id", execution_id)),
                model=raw_result.get("model"),
                error_localizer_enabled=raw_result.get("error_localizer_enabled"),
                error_localizer=raw_result.get("error_localizer"),
                skipped_step=raw_result.get("skipped_step"),
                refusal_code=_error_code(raw_result.get("error_code")) or _error_code(raw_result.get("refusal_code")),
                error_code=_error_code(raw_result.get("error_code")),
            )
            error_localizer = raw_result.get("error_localizer")
        # else: raw_result is a human-readable string like "Evaluation is
        # being processed." — leave parsed_result as None.

        return Execution(
            id=str(execution_id),
            kind="eval",
            status=status,
            result=parsed_result,
            error_message=error_message,
            error_localizer=error_localizer,
        )


    def _configure_evaluations(
        self,
        eval_templates: str,
        inputs: Dict[str, Any],
        platform: str,
        custom_eval_name: str,
        model_name: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Configure evaluations on a specified platform.

        This will not return any evaluation results, but rather a
        confirmation message from the backend.

        Args:
            eval_config: The evaluation configuration dictionary.
            platform: The platform to which the evaluations should be sent.
            timeout: Optional timeout for the API request.
            **kwargs: Additional configuration parameters to be sent with the request.

        Returns:
            A dictionary containing the backend's response message.
        """
        try:
            from fi.evals.otel_utils import _get_current_otel_span
            
            if platform == "langfuse":
                kwargs["langfuse_secret_key"] = self.langfuse_secret_key
                kwargs["langfuse_public_key"] = self.langfuse_public_key
                kwargs["langfuse_host"] = self.langfuse_host

            current_span = _get_current_otel_span()
            if current_span:
                span_context = current_span.get_span_context()
                if span_context.is_valid:
                    span_id = format(span_context.span_id, "016x")
                    trace_id = format(span_context.trace_id, "032x")
                    kwargs["span_id"] = span_id
                    kwargs["trace_id"] = trace_id
                
            # Check if span_id and trace_id are present in kwargs
            if "span_id" not in kwargs or "trace_id" not in kwargs:
                logging.warning(
                    "span_id and/or trace_id not found in kwargs ."
                    "Please run this function within a span context."
                )
                return

            api_payload = {
                "eval_config": {
                    "eval_templates": eval_templates,
                    "inputs": inputs,
                    "model_name": model_name
                },
                "custom_eval_name": custom_eval_name,
                "platform": platform,
                **kwargs,
            }
            
            response = self.request(
                config=RequestConfig(
                    method=HttpMethod.POST,
                    url=f"{self._base_url}/{Routes.configure_evaluations.value}",
                    json=api_payload,
                    timeout=self._default_timeout,
                ),
            )

            if response.status_code != 200:
                logging.warning(
                    f"Received non-200 status code from backend: {response.status_code}. "
                    f"Response: {response.text}"
                )

            return response.json()
        
        except ImportError:
            logging.exception(
                "Future AGI SDK not found. "
                "Please install 'fi-instrumentation-otel' to use these evaluations."
            )
            return


    def _get_eval_info(self, eval_name: str) -> Dict[str, Any]:
        cached = self._eval_info_cache.get(eval_name)
        if cached is not None:
            return cached

        url = (
            self._base_url
            + "/"
            + Routes.get_eval_templates.value
        )
        response = self.request(
            config=RequestConfig(method=HttpMethod.GET, url=url),
            response_handler=EvalInfoResponseHandler,
        )
        eval_info = next((item for item in response if item["name"] == eval_name), None)
        if eval_info is None:
            raise KeyError(f"Evaluation template '{eval_name}' not found in registry")
        if not eval_info:
            raise Exception(f"Evaluation template with name '{eval_name}' not found")
        self._eval_info_cache[eval_name] = eval_info
        return eval_info

    def list_evaluations(self):
        """
        Fetch information about all available evaluation templates by getting eval_info
        for each template class defined in templates.py.

        Returns:
            List[Dict[str, Any]]: List of evaluation template information dictionaries
        """
        config = RequestConfig(method=HttpMethod.GET,
                                url=f"{self._base_url}/{Routes.get_eval_templates.value}")
                                
        response = self.request(config=config, response_handler=EvalInfoResponseHandler)

        return response
    

    def evaluate_pipeline(
            self,
            project_name: str,
            version : str,
            eval_data : List[Dict[str, Any]],
    ):
        api_payload = {
            "project_name": project_name,
            "version": version,
            "eval_data": eval_data
        }

        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=f"{self._base_url}/{Routes.evaluate_pipeline.value}",
                json=api_payload,
                timeout=self._default_timeout,
            ),
        )
    
        return response.json()
    
    
    def get_pipeline_results(
            self,
            project_name: str,
            versions : List[str],
    ):
        
        if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
            raise TypeError("versions must be a list of strings")
        
        api_payload = {
            "project_name": project_name,
            "versions": ",".join(versions),
        }

        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=f"{self._base_url}/{Routes.evaluate_pipeline.value}",
                params=api_payload,
                timeout=self._default_timeout,
            ),
        )

        return response.json()


# Top-level convenience for the common "list everything" case.
# The main ``evaluate()`` entrypoint is imported from ``fi.evals.core``.
def list_evaluations():
    return Evaluator().list_evaluations()


