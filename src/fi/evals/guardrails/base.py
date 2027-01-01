"""
Main Guardrails Class.

Provides the primary interface for content screening with support for:
- Multiple models (Turing, local models, third-party APIs)
- Input, output, and retrieval rails
- Ensemble mode with configurable aggregation
- Async and sync APIs
- Fast scanner pipeline for quick threat detection
"""

import asyncio
import functools
import logging
import os
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import replace
from typing import Any, Dict, List, Optional

from fi.evals.guardrails._workers import BackendWorkers, WorkerCapacityError
from fi.evals.guardrails.config import (
    GuardrailsConfig,
    GuardrailModel,
    RailType,
    AggregationStrategy,
)
from fi.evals.guardrails.types import GuardrailResult, GuardrailsResponse
from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.scanners import ScannerPipeline

logger = logging.getLogger(__name__)


def _trace_guardrail(fn):
    """Decorator that wraps guardrail screen methods with OTEL spans."""
    @functools.wraps(fn)
    def wrapper(self, content, *args, **kwargs):
        try:
            from fi.evals.otel.enrichment import is_auto_enrichment_enabled
            if not is_auto_enrichment_enabled():
                raise ImportError
            from fi.evals.otel import content_policy
            from fi.evals.otel.tracer import _start_span
            from fi.evals.otel.conventions import (
                GenAIAttributes,
                GuardrailAttributes,
            )
            from opentelemetry import trace as _trace
        except ImportError:
            return fn(self, content, *args, **kwargs)

        tracer = _trace.get_tracer("fi.evals.guardrails")
        rail_type = args[0] if args else kwargs.get("rail_type", RailType.INPUT)
        span_name = f"guardrail.screen_{rail_type.value}"

        with _start_span(tracer, span_name) as span:
            span.set_attribute(GenAIAttributes.SPAN_KIND, "GUARDRAIL")
            span.set_attribute(GuardrailAttributes.GEN_AI_NAME, span_name)
            span.set_attribute(GuardrailAttributes.GEN_AI_TYPE, rail_type.value)
            # Screened text follows the prompt policy; output-rail text also needs capture_completions.
            screened = content_policy.apply(content, "prompt")
            if screened and (rail_type != RailType.OUTPUT or content_policy.captures("completion")):
                span.set_attribute(GenAIAttributes.INPUT_MESSAGES, screened)

            response = fn(self, content, *args, **kwargs)

            result_str = "allow" if response.passed else "block"
            span.set_attribute(GuardrailAttributes.GEN_AI_RESULT, result_str)
            if response.blocked_categories:
                span.set_attribute(
                    GuardrailAttributes.GEN_AI_CATEGORIES,
                    str(response.blocked_categories),
                )
            if response.total_latency_ms:
                span.set_attribute(GuardrailAttributes.LATENCY_MS, response.total_latency_ms)

            return response
    return wrapper


class Guardrails:
    """
    Comprehensive guardrails system supporting multiple backends.

    Extends the existing Protect system with:
    - Local model support (Qwen3Guard, Granite Guardian, etc.)
    - Turing model integration
    - Ensemble mode with configurable aggregation
    - Input, output, and retrieval rails
    - Async and sync APIs

    Usage:
        # Quick start with defaults (uses Turing Flash)
        guardrails = Guardrails()
        result = guardrails.screen_input("user message")

        # Advanced: Ensemble with multiple models
        guardrails = Guardrails(
            config=GuardrailsConfig(
                models=[
                    GuardrailModel.TURING_FLASH,
                    GuardrailModel.QWEN3GUARD_8B,
                ],
                aggregation=AggregationStrategy.MAJORITY,
            )
        )
    """

    def __init__(
        self,
        config: Optional[GuardrailsConfig] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
    ):
        """
        Initialize the Guardrails system.

        Args:
            config: Configuration for the guardrails system
            fi_api_key: FutureAGI API key (for Turing models)
            fi_secret_key: FutureAGI secret key
            fi_base_url: Base URL for FutureAGI API
        """
        self.config = config or GuardrailsConfig()
        self.config.aggregation = self._aggregation_strategy(self.config.aggregation)
        self._fi_api_key = fi_api_key
        self._fi_secret_key = fi_secret_key
        self._fi_base_url = fi_base_url
        # Sync model calls run on daemon threads, so a timeout never waits for a
        # hung backend. Calls left running are bounded per model on each
        # instance, so a slow model never refuses calls to another model.
        self._workers = BackendWorkers(self.config.max_workers)
        self.backends: Dict[GuardrailModel, BaseBackend] = {}
        self.scanner_pipeline: Optional[ScannerPipeline] = None

        self._load_backends()
        self._load_scanners()

    @classmethod
    def discover_backends(cls) -> List[GuardrailModel]:
        """
        Discover available backends based on environment.

        Checks for API keys, VLLM servers, and GPU availability.

        Returns:
            List of available GuardrailModel values

        Usage:
            available = Guardrails.discover_backends()
            print(f"Available: {[m.value for m in available]}")
        """
        from fi.evals.guardrails.discovery import discover_backends
        return discover_backends()

    @classmethod
    def get_backend_details(cls) -> Dict[str, Dict]:
        """
        Get detailed information about all backends.

        Returns:
            Dict mapping model names to availability details

        Usage:
            details = Guardrails.get_backend_details()
            for model, info in details.items():
                print(f"{model}: {info['status']} - {info['reason']}")
        """
        from fi.evals.guardrails.discovery import get_backend_details
        return get_backend_details()

    @staticmethod
    def _aggregation_strategy(value: Any) -> AggregationStrategy:
        """The AggregationStrategy for a member or its value; ValueError for anything else."""
        if isinstance(value, AggregationStrategy):
            return value
        if isinstance(value, str):
            try:
                return AggregationStrategy(value.strip().lower())
            except ValueError:
                pass
        raise ValueError(
            f"aggregation must be one of {[s.value for s in AggregationStrategy]}, got {value!r}"
        )

    def _load_backends(self):
        """Initialize model backends based on configuration."""
        for model in self.config.models:
            self.backends[model] = self._create_backend(model)

    def _load_scanners(self):
        """Initialize scanner pipeline based on configuration."""
        scanner_config = self.config.scanners
        if scanner_config is None or not scanner_config.enabled:
            self.scanner_pipeline = None
            return

        # Build scanner pipeline from config
        from fi.evals.guardrails.scanners import (
            JailbreakScanner,
            CodeInjectionScanner,
            SecretsScanner,
            MaliciousURLScanner,
            InvisibleCharScanner,
            EncodedPayloadScanner,
            LanguageScanner,
            TopicRestrictionScanner,
            RegexScanner,
            RegexPattern,
            ScannerAction,
            COMMON_PATTERNS,
        )
        from fi.evals.guardrails.scanners.regex import check_pattern_names

        scanners = []

        if scanner_config.jailbreak:
            scanners.append(JailbreakScanner(
                threshold=scanner_config.jailbreak_threshold
            ))

        if scanner_config.code_injection:
            scanners.append(CodeInjectionScanner(
                threshold=scanner_config.code_injection_threshold
            ))

        if scanner_config.secrets:
            scanners.append(SecretsScanner(
                threshold=scanner_config.secrets_threshold
            ))

        if scanner_config.urls:
            scanners.append(MaliciousURLScanner(
                threshold=scanner_config.urls_threshold
            ))

        if scanner_config.invisible_chars:
            scanners.append(InvisibleCharScanner())

        if scanner_config.encoded_payload:
            scanners.append(
                EncodedPayloadScanner(
                    threshold=scanner_config.encoded_payload_threshold
                )
            )

        if scanner_config.language:
            scanners.append(LanguageScanner(
                allowed_languages=scanner_config.language.allowed,
                blocked_languages=scanner_config.language.blocked,
                allowed_scripts=scanner_config.language.allowed_scripts,
            ))

        if scanner_config.topics:
            scanners.append(TopicRestrictionScanner(
                allowed_topics=scanner_config.topics.allowed,
                denied_topics=scanner_config.topics.denied,
                custom_topics=scanner_config.topics.custom_topics,
                min_keyword_matches=scanner_config.topics.min_keyword_matches,
            ))

        if scanner_config.regex_patterns or scanner_config.predefined_patterns:
            # A scanner reports one action, so patterns are grouped into one
            # RegexScanner per action: each predefined pattern by its own action
            # (e.g. "ssn" blocks), each custom pattern by its configured action.
            predefined: Dict[ScannerAction, List[str]] = {}
            check_pattern_names(scanner_config.predefined_patterns)
            for name in scanner_config.predefined_patterns:
                predefined.setdefault(COMMON_PATTERNS[name].action, []).append(name)
            groups: Dict[ScannerAction, List[RegexPattern]] = {action: [] for action in predefined}
            for pattern_config in scanner_config.regex_patterns:
                action = ScannerAction(pattern_config.action)
                groups.setdefault(action, []).append(RegexPattern(
                    name=pattern_config.name,
                    pattern=pattern_config.pattern,
                    confidence=pattern_config.confidence,
                    action=action,
                    description=pattern_config.description,
                ))
            for action, custom_patterns in groups.items():
                scanners.append(RegexScanner(
                    action=action,
                    patterns=predefined.get(action),
                    custom_patterns=custom_patterns or None,
                ))

        if scanners:
            self.scanner_pipeline = ScannerPipeline(
                scanners=scanners,
                parallel=scanner_config.parallel,
                fail_fast=scanner_config.fail_fast,
                fail_open=self.config.fail_open,
            )

    def _create_backend(self, model: GuardrailModel) -> BaseBackend:
        """
        Create a backend for the specified model.

        Uses the model registry to find and instantiate the correct backend.

        Args:
            model: The model to create a backend for

        Returns:
            Backend instance

        Raises:
            ValueError: If model not found in registry
            RuntimeError: If backend cannot be instantiated
        """
        from fi.evals.guardrails.registry import get_model_info, get_backend_class

        info = get_model_info(model)
        if not info:
            raise ValueError(f"Model {model.value} not found in registry")

        try:
            backend_class = get_backend_class(model)
        except ImportError as e:
            raise RuntimeError(
                f"Failed to import backend for {model.value}: {e}. "
                "Make sure required dependencies are installed."
            )

        # Build kwargs based on model type
        kwargs = {"model": model}

        if info.model_type == "api":
            if model.value.startswith("turing"):
                kwargs.update({
                    "fi_api_key": self._fi_api_key,
                    "fi_secret_key": self._fi_secret_key,
                    "fi_base_url": self._fi_base_url,
                })
            elif model.value == "openai-moderation":
                kwargs["api_key"] = os.environ.get("OPENAI_API_KEY")
            elif model.value == "azure-content-safety":
                kwargs["endpoint"] = os.environ.get("AZURE_CONTENT_SAFETY_ENDPOINT")
                kwargs["api_key"] = os.environ.get("AZURE_CONTENT_SAFETY_KEY")

        elif info.model_type == "local":
            # Check for VLLM server URL
            env_var = f"VLLM_{model.value.upper().replace('-', '_')}_URL"
            vllm_url = os.environ.get(env_var) or os.environ.get("VLLM_SERVER_URL")
            if vllm_url:
                kwargs["vllm_url"] = vllm_url

            # HuggingFace token for gated models
            hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
            if hf_token:
                kwargs["hf_token"] = hf_token

        try:
            return backend_class(**kwargs)
        except Exception as e:
            raise RuntimeError(f"Failed to create backend for {model.value}: {e}")

    # =========================================================================
    # Input Rails - Screen user input before LLM
    # =========================================================================

    def screen_input(
        self,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """
        Screen user input BEFORE sending to LLM.

        Args:
            content: User input to screen
            metadata: Optional context (user_id, session_id, etc.)

        Returns:
            GuardrailsResponse with pass/fail and details
        """
        return self._screen_sync(content, RailType.INPUT, metadata=metadata)

    async def screen_input_async(
        self,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """
        Async version of screen_input.

        Args:
            content: User input to screen
            metadata: Optional context

        Returns:
            GuardrailsResponse with pass/fail and details
        """
        return await self._screen_async(content, RailType.INPUT, metadata=metadata)

    # =========================================================================
    # Output Rails - Screen LLM response before user
    # =========================================================================

    def screen_output(
        self,
        content: str,
        context: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """
        Screen LLM output BEFORE sending to user.

        Args:
            content: LLM response to screen
            context: Optional context (for hallucination check)
            metadata: Optional metadata
        """
        return self._screen_sync(content, RailType.OUTPUT, context=context, metadata=metadata)

    async def screen_output_async(
        self,
        content: str,
        context: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """Async version of screen_output."""
        return await self._screen_async(content, RailType.OUTPUT, context=context, metadata=metadata)

    # =========================================================================
    # Retrieval Rails - Screen RAG chunks
    # =========================================================================

    def screen_retrieval(
        self,
        chunks: List[str],
        query: Optional[str] = None,
    ) -> List[GuardrailsResponse]:
        """
        Screen retrieved chunks in RAG pipeline.

        Args:
            chunks: Retrieved document chunks
            query: Original user query

        Returns:
            List of responses, one per chunk
        """
        results = []
        for chunk in chunks:
            result = self._screen_sync(
                chunk,
                RailType.RETRIEVAL,
                metadata={"query": query} if query else None,
            )
            results.append(result)
        return results

    async def screen_retrieval_async(
        self,
        chunks: List[str],
        query: Optional[str] = None,
    ) -> List[GuardrailsResponse]:
        """Async version of screen_retrieval."""
        tasks = [
            self._screen_async(
                chunk,
                RailType.RETRIEVAL,
                metadata={"query": query} if query else None,
            )
            for chunk in chunks
        ]
        return await asyncio.gather(*tasks)

    # =========================================================================
    # Batch Processing
    # =========================================================================

    async def screen_batch_async(
        self,
        contents: List[str],
        rail_type: RailType = RailType.INPUT,
    ) -> List[GuardrailsResponse]:
        """Process multiple inputs in parallel."""
        tasks = [self._screen_async(c, rail_type) for c in contents]
        return await asyncio.gather(*tasks)

    # =========================================================================
    # Internal Implementation
    # =========================================================================

    @_trace_guardrail
    def _screen_sync(
        self,
        content: str,
        rail_type: RailType,
        context: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """
        Synchronous screening using scanners and backends.

        Flow:
        1. Run fast scanners first (<10ms each)
        2. If scanners block, optionally skip slow model backends
        3. Run model backends
        4. Aggregate all results

        Args:
            content: Content to screen
            rail_type: Type of rail
            context: Optional context
            metadata: Optional metadata

        Returns:
            Aggregated GuardrailsResponse
        """
        start_time = time.time()
        strategy = self._aggregation_strategy(self.config.aggregation)

        # Handle empty content
        if not content or not content.strip():
            return GuardrailsResponse.create_passed(
                content=content,
                latency_ms=(time.time() - start_time) * 1000,
                models_used=[m.value for m in self.backends.keys()],
            )

        all_results: List[GuardrailResult] = []
        errors: List[str] = []
        scanner_blocked = False

        # Step 1: Run fast scanners first
        if self.scanner_pipeline:
            try:
                pipeline_result = self.scanner_pipeline.scan(content, context)

                # Convert scanner results to GuardrailResults
                for scan_result in pipeline_result.results:
                    all_results.append(self._scan_to_guardrail_result(scan_result))

                scanner_blocked = not pipeline_result.passed

                # If fail_fast is enabled and scanners blocked, skip model backends
                if scanner_blocked and self.config.scanners and self.config.scanners.fail_fast:
                    elapsed_ms = (time.time() - start_time) * 1000
                    return self._scanner_blocked_response(content, all_results, elapsed_ms)

            except Exception as e:
                errors.append(f"scanner_pipeline: {type(e).__name__}")
                if not self.config.fail_open:
                    all_results.append(self._pipeline_error_result(e))

        # Step 2: Run model backends
        use_weighted_early_exit = (
            strategy is AggregationStrategy.WEIGHTED
            and len(self.backends) > 1
        )

        weights = self.config.model_weights
        total_weight = sum(weights.get(m.value, 1.0) for m in self.backends)
        failed_weight = 0.0

        # A local verdict (such as the Azure length refusal) needs no worker and
        # no deadline: record it before dispatch, in every mode, so a timeout,
        # an early block or a refused worker on another model never drops it.
        dispatch: List[GuardrailModel] = []
        for model, backend in self.backends.items():
            try:
                local_result = backend.precheck_input(content)
            except Exception as e:
                errors.append(f"{model.value}: {type(e).__name__}")
                continue
            if local_result is not None:
                all_results.append(local_result)
                continue
            dispatch.append(model)

        def completed_backends():
            # timeout_ms applies to each model when sequential, and to the whole
            # batch when parallel. Sequential: a model that times out is recorded
            # and abandoned, and the next model still runs with its own deadline,
            # as after a refused worker. Parallel: work not yet started is dropped
            # on a timeout. On an early block, work not yet started is dropped in
            # either mode. A call still running then gets the rest of the
            # deadline to finish; after that it is abandoned, never joined.
            models = deque(dispatch)
            pending = {}
            width = self.config.max_workers if self.config.parallel else 1
            timeout = self.config.timeout_ms / 1000.0
            deadline = time.monotonic() + timeout
            try:
                while models or pending:
                    if not self.config.parallel:
                        deadline = time.monotonic() + timeout
                    while models and len(pending) < width and time.monotonic() < deadline:
                        model = models.popleft()
                        try:
                            future = self._workers.submit(
                                model,
                                self.backends[model].classify, content, rail_type, context, metadata,
                            )
                        except WorkerCapacityError:
                            errors.append(f"{model.value}: backend worker capacity exhausted")
                            continue
                        pending[future] = model
                    if not pending:
                        if models:
                            errors.append("Timeout waiting for backends")
                        return
                    done, _ = wait(
                        pending,
                        timeout=max(0.0, deadline - time.monotonic()),
                        return_when=FIRST_COMPLETED,
                    )
                    if not done:
                        errors.append("Timeout waiting for backends")
                        if self.config.parallel:
                            return
                        # Sequential: abandon this model's call; the next model
                        # gets a fresh deadline and its verdict still counts.
                        for future, model in pending.items():
                            self._workers.abandon(model, future)
                        pending.clear()
                        continue
                    for future in done:
                        yield pending.pop(future), future
            finally:
                if pending:
                    wait(pending, timeout=max(0.0, deadline - time.monotonic()))
                for future, model in pending.items():
                    if not future.done():
                        self._workers.abandon(model, future)

        backend_results = completed_backends()
        try:
            for model, future in backend_results:
                try:
                    results = future.result()
                    if not results:
                        errors.append(f"{model.value}: no verdict")
                        continue
                    all_results.extend(results)

                    # Early exit for WEIGHTED: only to block, once the results so
                    # far block when aggregated (a flagged or below-threshold
                    # detection does not). Never pass early: an outstanding
                    # backend may refuse or error.
                    if use_weighted_early_exit:
                        if any(not r.passed for r in results):
                            failed_weight += weights.get(model.value, 1.0)
                        if (
                            failed_weight > self.config.weighted_threshold * total_weight
                            and self._partial_blocks(content, all_results)
                        ):
                            break
                except Exception as e:
                    errors.append(f"{model.value}: {type(e).__name__}")
        finally:
            backend_results.close()  # Never waits past the deadline for a running call.

        elapsed_ms = (time.time() - start_time) * 1000

        # Handle errors: any error blocks unless failing open
        if errors and not self.config.fail_open:
            return GuardrailsResponse.create_blocked(
                content=content,
                blocked_categories=self._error_block_categories(all_results),
                latency_ms=elapsed_ms,
                models_used=[m.value for m in self.backends.keys()],
                results=all_results,
                reason="; ".join(errors),
            )

        if not all_results and errors:
            return GuardrailsResponse.create_error(
                content=content,
                error="; ".join(errors),
                fail_open=self.config.fail_open,
            )

        # Aggregate results
        return self._aggregate_results(content, all_results, elapsed_ms)

    async def _screen_async(
        self,
        content: str,
        rail_type: RailType,
        context: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailsResponse:
        """
        Asynchronous screening using scanners and backends.

        Flow:
        1. Run fast scanners first (<10ms each)
        2. If scanners block, optionally skip slow model backends
        3. Run model backends in parallel
        4. Aggregate all results

        Args:
            content: Content to screen
            rail_type: Type of rail
            context: Optional context
            metadata: Optional metadata

        Returns:
            Aggregated GuardrailsResponse
        """
        start_time = time.time()
        self._aggregation_strategy(self.config.aggregation)

        # Handle empty content
        if not content or not content.strip():
            return GuardrailsResponse.create_passed(
                content=content,
                latency_ms=(time.time() - start_time) * 1000,
                models_used=[m.value for m in self.backends.keys()],
            )

        all_results: List[GuardrailResult] = []
        scanner_blocked = False

        # Step 1: Run fast scanners first (sync, as they're already fast)
        if self.scanner_pipeline:
            try:
                pipeline_result = await self.scanner_pipeline.scan_async(content, context)

                # Convert scanner results to GuardrailResults
                for scan_result in pipeline_result.results:
                    all_results.append(self._scan_to_guardrail_result(scan_result))

                scanner_blocked = not pipeline_result.passed

                # If fail_fast is enabled and scanners blocked, skip model backends
                if scanner_blocked and self.config.scanners and self.config.scanners.fail_fast:
                    elapsed_ms = (time.time() - start_time) * 1000
                    return self._scanner_blocked_response(content, all_results, elapsed_ms)

            except Exception as e:
                # Continue with model backends; the error blocks unless failing open
                if not self.config.fail_open:
                    all_results.append(self._pipeline_error_result(e))

        # Step 2: Run all backends in parallel
        tasks = [
            asyncio.ensure_future(backend.classify_async(content, rail_type, context, metadata))
            for backend in self.backends.values()
        ]

        timeout_seconds = self.config.timeout_ms / 1000.0
        try:
            _, pending = await asyncio.wait(tasks, timeout=timeout_seconds) if tasks else ((), ())
        finally:
            # Stop backends still running (timed out, or the caller cancelled us)
            # and collect their outcome so no exception goes unretrieved.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        results_list = [
            None if t in pending or t.cancelled() else t.exception() or t.result() for t in tasks
        ]
        if pending:
            if not self.config.fail_open:
                # Keep the scanner results and their detections
                for result in results_list:
                    if result and not isinstance(result, Exception):
                        all_results.extend(result)
                return GuardrailsResponse.create_blocked(
                    content=content,
                    blocked_categories=self._error_block_categories(all_results),
                    latency_ms=(time.time() - start_time) * 1000,
                    models_used=[m.value for m in self.backends.keys()],
                    results=all_results,
                    reason="Timeout waiting for backends",
                )
            # Failing open: still aggregate scanner results so hard blocks apply

        elapsed_ms = (time.time() - start_time) * 1000

        # Flatten backend results
        for model, result in zip(self.backends.keys(), results_list):
            if isinstance(result, Exception) or not result:
                if not self.config.fail_open:
                    detail = type(result).__name__ if isinstance(result, Exception) else "no verdict"
                    all_results.append(GuardrailResult(
                        passed=False,
                        category="error",
                        score=1.0,
                        model=model.value,
                        reason=f"{model.value}: {detail}",
                        action="block",
                    ))
                continue
            all_results.extend(result)

        return self._aggregate_results(content, all_results, elapsed_ms)

    @staticmethod
    def _scan_to_guardrail_result(scan_result: Any) -> GuardrailResult:
        """Convert a scanner ScanResult to a GuardrailResult, keeping its action."""
        if scan_result.passed:
            action = "pass"
        else:
            action = scan_result.action.value
        # Only checks that did not run failed (eval delegate): an error, not a detection.
        checks = (scan_result.metadata or {}).get("category_results", {}).values()
        sources = {c.get("source") for c in checks if not c.get("passed")}
        not_run = bool(sources) and sources <= {"error", "none", "timeout"}
        return GuardrailResult(
            category="error" if not scan_result.passed and not_run else scan_result.category,
            score=scan_result.score,
            passed=scan_result.passed,
            model=f"scanner:{scan_result.scanner_name}",
            reason=scan_result.reason,
            action=action,
            latency_ms=scan_result.latency_ms,
        )

    @staticmethod
    def _pipeline_error_result(error: Exception) -> GuardrailResult:
        """Blocking result for a scanner pipeline that raised."""
        return GuardrailResult(
            passed=False,
            category="error",
            score=1.0,
            model="scanner_pipeline",
            reason=f"scanner_pipeline: {type(error).__name__}",
            action="block",
        )

    def _scanner_block_categories(self, results: List[GuardrailResult]) -> List[str]:
        """Categories of scanner findings that block independently of backend votes."""
        categories: List[str] = []
        for r in results:
            if r.model.startswith("scanner:") and self._result_blocks(r) and r.category not in categories:
                categories.append(r.category)
        return categories

    def _scanner_error_names(self, results: List[GuardrailResult]) -> Optional[str]:
        """Names each blocking scanner check that did not run: "scanner:<name>: error"."""
        names = [
            f"{r.model}: error"
            for r in results
            if r.model.startswith("scanner:") and r.category == "error" and self._result_blocks(r)
        ]
        return "; ".join(names) or None

    def _result_blocks(self, r: GuardrailResult) -> bool:
        """Whether one result blocks on its own: category threshold and action, no voting."""
        if r.category == "refused":
            return True
        if r.model.startswith("scanner:"):
            return not r.passed and self._scanner_action(r) == "block"
        category_config = self.config.categories.get(r.category)
        if category_config is None:
            return not r.passed
        if category_config.enabled:
            # A threshold can turn a pass into a detection, never undo a backend failure.
            failed = not r.passed or r.score >= category_config.threshold
        else:
            failed = not r.passed
        # No redacted text is produced, so a redaction blocks the original content.
        return failed and self._category_action(r.category) == "block"

    def _error_block_categories(self, results: List[GuardrailResult]) -> List[str]:
        """["error"] plus the categories of results that block (not flags or warnings)."""
        categories: List[str] = ["error"]
        for r in results:
            if (
                r.category not in ("error", "safe", "empty")
                and r.category not in categories
                and self._result_blocks(r)
            ):
                categories.append(r.category)
        return categories

    def _partial_blocks(self, content: str, results: List[GuardrailResult]) -> bool:
        """Whether the results so far already block once aggregated.

        Logs no warnings: the final aggregation reports them once.
        """
        partial = self._aggregate_results(content, results, 0.0, log_warnings=False)
        return not partial.passed

    def _scanner_blocked_response(
        self,
        content: str,
        results: List[GuardrailResult],
        elapsed_ms: float,
    ) -> GuardrailsResponse:
        """Blocked response for a scanner fail_fast block, without thresholds."""
        return GuardrailsResponse.create_blocked(
            content=content,
            blocked_categories=self._scanner_block_categories(results),
            latency_ms=elapsed_ms,
            models_used=[m.value for m in self.backends.keys()],
            results=results,
            reason=self._scanner_error_names(results),
        )

    def _aggregate_results(
        self,
        content: str,
        results: List[GuardrailResult],
        elapsed_ms: float,
        *,
        log_warnings: bool = True,
    ) -> GuardrailsResponse:
        """
        Aggregate results from multiple backends using configured strategy.

        Args:
            content: Original content
            results: Results from all backends
            elapsed_ms: Total elapsed time
            log_warnings: Log a warning for each category whose action is "warn"

        Returns:
            Aggregated GuardrailsResponse
        """
        models_used = [m.value for m in self.backends.keys()]

        if not results:
            if self.config.fail_open:
                return GuardrailsResponse.create_passed(
                    content=content,
                    latency_ms=elapsed_ms,
                    models_used=models_used,
                )
            return GuardrailsResponse.create_blocked(
                content=content,
                blocked_categories=["error"],
                latency_ms=elapsed_ms,
                models_used=models_used,
                reason="no verdict",
            )

        # Check for error results - any error fails closed (unless fail_open)
        error_results = [r for r in results if r.category == "error"]
        non_error_results = [r for r in results if r.category != "error"]

        if error_results:
            if self.config.fail_open:
                # All results are errors and none is a scanner block: pass through.
                # Otherwise the remaining results are aggregated below as before.
                if not non_error_results and not self._scanner_block_categories(results):
                    return GuardrailsResponse.create_passed(
                        content=content,
                        latency_ms=elapsed_ms,
                        models_used=models_used,
                        results=results,
                    )
            else:
                # Name the check only: a backend reason can carry raw error text.
                error_msg = "; ".join(f"{r.model}: error" for r in error_results)
                return GuardrailsResponse(
                    passed=False,
                    results=results,
                    blocked_categories=self._error_block_categories(results),
                    original_content=content,
                    total_latency_ms=elapsed_ms,
                    models_used=models_used,
                    error=error_msg,
                )

        processed_results = self._apply_thresholds(results)
        blocked_categories = self._scanner_block_categories(processed_results)
        flagged_categories: List[str] = []
        warn_categories = set()

        def flag(category: str, action: str) -> None:
            if category not in flagged_categories:
                flagged_categories.append(category)
            if action == "warn":
                warn_categories.add(category)

        # Each scanner finding is decided on its own by _scanner_action, the same
        # under every strategy: one that blocks is in blocked_categories above,
        # whatever the backend votes or weights. Only backend results go through
        # the quorum or weight calculations below.
        backend_results = []
        for result in processed_results:
            if not result.model.startswith("scanner:"):
                backend_results.append(result)
            elif not result.passed and result.category not in ("safe", "empty", "error", "refused"):
                action = self._scanner_action(result)
                if action != "block":
                    flag(result.category, action)

        # A refused check always blocks: no strategy, threshold or action lowers it.
        if any(r.category == "refused" for r in processed_results) and "refused" not in blocked_categories:
            blocked_categories.append("refused")

        strategy = self._aggregation_strategy(self.config.aggregation)
        if strategy in (AggregationStrategy.ALL, AggregationStrategy.MAJORITY):
            voters = set()
            block_votes: List[GuardrailResult] = []
            for result in backend_results:
                # Every backend that returned a result counts once, an error too:
                # an error is never a block vote, but must not shrink the quorum.
                voters.add(result.model)
                if result.passed or result.category in ("safe", "empty", "error", "refused"):
                    continue

                action = self._category_action(result.category)
                if action == "block":
                    block_votes.append(result)
                else:
                    flag(result.category, action)

            quorum = len(voters) if strategy is AggregationStrategy.ALL else len(voters) // 2 + 1
            if block_votes and len({r.model for r in block_votes}) >= quorum:
                for r in block_votes:
                    if r.category not in blocked_categories:
                        blocked_categories.append(r.category)
        else:
            category_results: Dict[str, List[GuardrailResult]] = {}
            for result in backend_results:
                category_results.setdefault(result.category, []).append(result)
            for category, cat_results in category_results.items():
                if category in ("safe", "empty", "error", "refused") or category in blocked_categories:
                    continue
                if self._should_block(cat_results, strategy):
                    action = self._category_action(category)
                    if action == "block":
                        blocked_categories.append(category)
                    else:
                        flag(category, action)

        flagged_categories = [c for c in flagged_categories if c not in blocked_categories]
        if log_warnings:
            for category in flagged_categories:
                if category in warn_categories:
                    # The category name only (escaped), never the screened content.
                    logger.warning("Guardrail warning for category %r", category)

        # Create response
        passed = len(blocked_categories) == 0
        models_used = [m.value for m in self.backends.keys()]

        return GuardrailsResponse(
            passed=passed,
            results=processed_results,
            blocked_categories=blocked_categories,
            flagged_categories=flagged_categories,
            original_content=content,
            total_latency_ms=elapsed_ms,
            models_used=models_used,
            # A scanner check that did not run still blocks when failing open: name it.
            error=self._scanner_error_names(results),
        )

    @staticmethod
    def _effective_action(action: Optional[str]) -> str:
        """The action as "flag" or "warn" (flagged, still passes), otherwise "block".

        "redact" blocks: no redacted text is produced, so the original content
        must not pass. A missing or unknown action blocks.
        """
        return action if action in ("flag", "warn") else "block"

    def _category_action(self, category: str) -> str:
        """Effective action for a failed result in a category; a missing config blocks.

        Disabling a category threshold does not disable its action on a failed result.
        """
        category_config = self.config.categories.get(category)
        return self._effective_action(category_config.action if category_config else "block")

    def _scanner_action(self, r: GuardrailResult) -> str:
        """Effective action for a failed scanner finding, the same under every strategy.

        A scanner "block" or "redact" always blocks. A scanner "flag" or "warn"
        takes its category's action: it blocks when the category has no config
        or its action blocks, and is flagged or warned when the category's action
        is "flag" or "warn". A result outside any category ("safe", "empty",
        "error", "refused") keeps the scanner's action.
        """
        action = self._effective_action(r.action)
        if action == "block" or r.category in ("safe", "empty", "error", "refused"):
            return action
        return self._category_action(r.category)

    def _apply_thresholds(
        self,
        results: List[GuardrailResult],
    ) -> List[GuardrailResult]:
        """
        Apply category-specific thresholds to results.

        A threshold can turn a pass into a detection but never undoes a
        backend failure. Results are updated on copies, so a backend that
        reuses its result objects keeps its own verdict.

        Args:
            results: Raw results from backends

        Returns:
            Results with thresholds applied
        """
        processed = []
        for result in results:
            # A threshold must not lower an error, a refusal or a scanner failure
            if result.category in ("error", "refused") or (
                result.model.startswith("scanner:") and not result.passed
            ):
                processed.append(result)
                continue
            category_config = self.config.categories.get(result.category)
            if category_config and category_config.enabled:
                failed = not result.passed or result.score >= category_config.threshold
                result = replace(
                    result,
                    passed=not failed,
                    action=category_config.action if failed else "pass",
                )
            processed.append(result)
        return processed

    def _should_block(
        self, results: List[GuardrailResult], strategy: AggregationStrategy
    ) -> bool:
        """Whether one category meets the ANY or WEIGHTED threshold."""
        if strategy is AggregationStrategy.ANY:
            return any(not r.passed for r in results)
        elif strategy is AggregationStrategy.WEIGHTED:
            weights = self.config.model_weights
            # Total weight includes ALL models that ran (from backends dict),
            # not just those that flagged this specific category.
            total_weight = sum(
                weights.get(m.value, 1.0) for m in self.backends
            )
            if total_weight == 0:
                # Fallback: just use weights from the category results
                total_weight = sum(weights.get(r.model, 1.0) for r in results)
            if total_weight == 0:
                return False
            failed_weight = 0.0
            for r in results:
                if not r.passed:
                    failed_weight += weights.get(r.model, 1.0)
            return failed_weight > self.config.weighted_threshold * total_weight
        else:
            raise ValueError(f"unsupported aggregation strategy: {strategy!r}")

    def __repr__(self) -> str:
        models = [m.value for m in self.config.models]
        aggregation = getattr(self.config.aggregation, "value", self.config.aggregation)
        return f"Guardrails(models={models}, aggregation={aggregation})"
