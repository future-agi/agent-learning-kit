"""Run hosted ALK authoring inside the Daytona guest without exposing job secrets.

Generation credentials are materialized only into this process environment.  Target-agent values
remain in ``secrets.json`` for the later process-runtime boundary.  Vertex regions are deliberately
split: Gemini's ``GOOGLE_CLOUD_LOCATION`` is agent/runtime configuration, while Claude on Vertex
uses ``CLOUD_ML_REGION`` (default ``us-east5``).
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from . import observability
from .authoring_entrypoint import main as authoring_main
from .backends import GOOGLE_ADK_APPROVAL_ENV
from .failure_file import write_failure_file
from .failure_reasons import (
    FailureReason,
    build_failure_cause_payload,
    reason_of,
)
from .model_route import (
    DIRECT_GATEWAY_API_KEY_ENV,
    DIRECT_GATEWAY_URL_ENV,
    ModelRoute,
)
from .privilege import IsolationUnavailable, disable_dumpable, establish_isolation
from .secrets import mark_controller_process

logger = logging.getLogger(__name__)

_SECRETS_PATH = Path("/run/futureagi/secrets.json")
_ADC_PATH = Path("/work/.authoring-credentials/google.json")
_TARGET_SECRETS_PATH = Path("/run/futureagi/authoring-target-secrets.json")
_SIMULATOR_SECRETS_PATH = Path("/run/futureagi/simulator-secrets.json")
# The platform reads this after exit 78: C1 v2 schema with closed cause/reason codes only.
_FAILURE_CAUSE_PATH = Path("/run/futureagi/failure-cause.json")
_ALK_DIST_NAME = "agent-learning-kit"
# Matches git SHAs from ALK_BUILD_ID (Dockerfile.hosted / scripts/e2b-template.py),
# optionally suffixed with -dirty / -desktop, while rejecting the non-sha Dockerfile default.
_KIT_SHA_RE = re.compile(r"^([0-9a-f]{7,40})(?:-(?:dirty|desktop))*$")
_TARGET_CREDENTIAL_NAMES = {"RETELL_API_KEY", "VAPI_API_KEY"}
_PASSTHROUGH = {
    "AGENTCC_API_KEY",
    "AGENTCC_BASE_URL",
    GOOGLE_ADK_APPROVAL_ENV,
    # Not a credential: authoring writes the scenarios, so the switch has to reach it.
    "ALK_VOICEMAIL_SCENARIOS",
    "ALK_BACKGROUND_NOISE",
    "ALK_BACKGROUND_NOISE_CATALOG",
    "ALK_CLAUDE_GATEWAY_URL",
    "ALK_CLAUDE_GATEWAY_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_VERTEX_REGION",
    "CLOUD_ML_REGION",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "OPENAI_API_KEY",
}


def _load_values(path: Path) -> dict[str, str]:
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict):
        raise ValueError("hosted secrets document must be an object")
    return {
        str(name): str(value)
        for name, value in body.items()
        if isinstance(name, str) and isinstance(value, str) and value
    }


def _platform_simulator_values(values: dict[str, str]) -> dict[str, str]:
    """Canonicalize only platform-owned aliases; never use customer target values."""
    prefix = "SIMULATOR_"
    return {
        name.removeprefix(prefix): value
        for name, value in values.items()
        if name.startswith(prefix)
    }


# In secrets.json only names a customer can't declare may be kept, and the backend refuses only
# SIMULATOR_*. A customer may store a secret under FI_HARNESS_PROJECT, FI_BASE_URL or
# GOOGLE_CLOUD_PROJECT, so under those names it is masked there; the gateway file still carries
# the platform's own values for them, and they come through from it.
_PLATFORM_ONLY_SETTINGS = frozenset(
    name for name in observability.NON_SECRET_SETTINGS if name.startswith("SIMULATOR_")
)


def _span_secret_values(
    all_values: dict[str, str], gateway_values: dict[str, str]
) -> tuple[str, ...]:
    """The values spans replace whole: everything in both files, except the platform settings a
    span keeps. Each file is read on its own and the tuples joined, so a name in both masks both
    values."""
    normalized_gateway = observability.normalize_platform_observability_aliases(
        gateway_values
    )
    return (
        *observability.declared_values(all_values, _PLATFORM_ONLY_SETTINGS),
        *observability.declared_values(normalized_gateway),
    )


def _configure_generation_environment(values: dict[str, str]) -> None:
    for name in _PASSTHROUGH:
        if values.get(name):
            os.environ[name] = values[name]

    adc_json = values.get("GOOGLE_APPLICATION_CREDENTIALS_JSON")
    if adc_json:
        parsed = json.loads(adc_json)
        if not isinstance(parsed, dict):
            raise ValueError(
                "GOOGLE_APPLICATION_CREDENTIALS_JSON must contain an object"
            )
        _ADC_PATH.parent.mkdir(parents=True, exist_ok=True)
        _ADC_PATH.write_text(
            json.dumps(parsed, separators=(",", ":")), encoding="utf-8"
        )
        _ADC_PATH.chmod(0o600)
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(_ADC_PATH)

    project = values.get("ANTHROPIC_VERTEX_PROJECT_ID") or values.get(
        "GOOGLE_CLOUD_PROJECT"
    )
    if project and (adc_json or values.get("GOOGLE_APPLICATION_CREDENTIALS")):
        os.environ.setdefault("CLAUDE_CODE_USE_VERTEX", "1")
        os.environ.setdefault("ANTHROPIC_VERTEX_PROJECT_ID", project)
        # Never derive this from GOOGLE_CLOUD_LOCATION: that is Gemini/agent configuration and
        # commonly us-central1, where Claude Sonnet is not servable.
        os.environ.setdefault(
            "CLOUD_ML_REGION",
            values.get("ANTHROPIC_VERTEX_REGION")
            or values.get("CLOUD_ML_REGION")
            or "us-east5",
        )


# Unprefixed, so read from the platform gateway channel only (never customer secrets.json).
_OBSERVABILITY_PASSTHROUGH = {
    "HARNESS_OBSERVABILITY",
    "HARNESS_OBSERVABILITY_API_KEY",
    "HARNESS_OBSERVABILITY_PROJECT",
    "HARNESS_OBSERVABILITY_SECRET_KEY",
    "HARNESS_OBSERVABILITY_URL",
}


def _configure_observability_environment(gateway_values: dict[str, str]) -> None:
    values = observability.normalize_platform_observability_aliases(gateway_values)
    for name in _OBSERVABILITY_PASSTHROUGH:
        if values.get(name):
            os.environ[name] = values[name]


def _authoring_output_dir(forwarded: list[str]) -> Path | None:
    """Locate the ``--output`` directory from forwarded authoring CLI arguments."""
    for index, token in enumerate(forwarded):
        if token == "--output" and index + 1 < len(forwarded):
            return Path(forwarded[index + 1]).resolve()
        if token.startswith("--output="):
            value = token.partition("=")[2]
            if value:
                return Path(value).resolve()
    return None


def _authoring_job_context(
    forwarded: list[str],
) -> tuple[str, str, dict, str | None]:
    """The ids authoring reports under, and the job's provider. It is a separate process and is
    handed none of its own."""
    for candidate in forwarded:
        if candidate.startswith("-"):
            continue
        try:
            body = json.loads(Path(candidate).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or (
            "job_id" not in body and not isinstance(body.get("agent"), dict)
        ):
            continue
        telemetry = (body.get("metadata") or {}).get("telemetry") or {}
        agent = body.get("agent") if isinstance(body.get("agent"), dict) else {}
        connector = str(agent.get("connector") or "").strip().lower()
        provider = {
            "vapi": "vapi",
            "retell": "retell",
            "retell_chat": "retell",
        }.get(connector)
        return (
            str(body.get("job_id") or ""),
            str(body.get("run_id") or ""),
            telemetry,
            provider,
        )
    return "", "", {}, None


def _kit_version() -> str:
    try:
        return importlib.metadata.version(_ALK_DIST_NAME)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _kit_sha() -> str | None:
    raw = (os.environ.get("ALK_BUILD_ID") or "").strip().lower()
    if raw:
        match = _KIT_SHA_RE.fullmatch(raw)
        if match:
            return match.group(1)
    return None


def _write_failure_cause(
    cause: str | None,
    reason: FailureReason | None = None,
) -> None:
    """Record the closed failure cause and typed reason (C1 v2) for the platform.

    The agent's processes have stopped by now; removing the path first and creating it
    exclusively with mode 0600 means nothing they left there, a file or a symlink, survives
    as the answer. Never changes the exit code.
    """
    try:
        payload = build_failure_cause_payload(
            cause,
            reason,
            kit_version=_kit_version(),
            kit_sha=_kit_sha(),
        )
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        _FAILURE_CAUSE_PATH.unlink(missing_ok=True)
        fd = os.open(_FAILURE_CAUSE_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
    except OSError as exc:
        print(f"could not record the failure cause: {exc}", file=sys.stderr)


def configure_authoring_credentials() -> tuple[dict[str, str], dict[str, str]]:
    """Put the platform's generation credentials in this process's environment; return every
    value the secrets channel holds, and the gateway's values."""
    # This process authors the environment but never runs the submitted target. Do not let a
    # launcher-provided parent environment accidentally bypass the target-secrets file boundary
    # or carry the direct-gateway channel in process environment variables.
    for name in (
        *_TARGET_CREDENTIAL_NAMES,
        DIRECT_GATEWAY_URL_ENV,
        DIRECT_GATEWAY_API_KEY_ENV,
    ):
        os.environ.pop(name, None)
    all_values = _load_values(_SECRETS_PATH)
    values = _platform_simulator_values(all_values)
    # The launch-time fallback authoring command runs before hosted_entrypoint consumes this
    # control-plane channel. Read only the allowlisted platform-owned authoring values and leave
    # the file for hosted_entrypoint to consume and delete. Never copy customer target credentials
    # here. ALK_AUTHORING_GATEWAY_API_KEY is deliberately not read from this file: the platform
    # keeps it out of simulator-secrets.json (the run phase reads that file) and exports it as
    # environment to the authoring steps only. Environment is its one channel.
    try:
        raw_gateway_values = _load_values(_SIMULATOR_SECRETS_PATH)
    except (OSError, ValueError):
        raw_gateway_values = {}
    gateway_values = observability.normalize_platform_observability_aliases(
        raw_gateway_values
    )
    values.update(
        {
            name: gateway_values[name]
            for name in (
                "AGENTCC_API_KEY",
                "AGENTCC_BASE_URL",
                GOOGLE_ADK_APPROVAL_ENV,
                "ALK_BACKGROUND_NOISE",
                "ALK_BACKGROUND_NOISE_CATALOG",
            )
            if gateway_values.get(name)
        }
    )
    _configure_generation_environment(values)
    _configure_observability_environment(gateway_values)
    return all_values, gateway_values


def _resolve_backend_route(gateway_values: Mapping[str, str]) -> tuple[str, str]:
    for source in (gateway_values, os.environ):
        for url_key, api_key in (
            ("ALK_CLAUDE_GATEWAY_URL", "ALK_CLAUDE_GATEWAY_API_KEY"),
            ("AGENTCC_BASE_URL", "AGENTCC_API_KEY"),
        ):
            url = (source.get(url_key) or "").strip()
            token = (source.get(api_key) or "").strip()
            if url and token:
                return url, token
    return "", ""


def start_model_route(gateway_values: Mapping[str, str]) -> ModelRoute | None:
    """Start the loopback model forwarder when direct-gateway values are present."""
    direct_url = (gateway_values.get(DIRECT_GATEWAY_URL_ENV) or "").strip()
    direct_key = (gateway_values.get(DIRECT_GATEWAY_API_KEY_ENV) or "").strip()
    if not direct_url or not direct_key:
        return None
    backend_url, backend_key = _resolve_backend_route(gateway_values)
    if not backend_url or not backend_key:
        return None
    try:
        route = ModelRoute(
            gateway_base_url=direct_url,
            gateway_api_key=direct_key,
            backend_base_url=backend_url,
            backend_api_key=backend_key,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        logger.warning(
            "could not start direct model route (%s); continuing on backend route",
            type(exc).__name__,
        )
        return None
    os.environ["ALK_CLAUDE_GATEWAY_URL"] = route.base_url
    os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] = route.local_token
    os.environ["AGENTCC_BASE_URL"] = route.base_url
    os.environ["AGENTCC_API_KEY"] = route.local_token
    return route


def main(argv: list[str] | None = None) -> int:
    try:
        establish_isolation()
    except IsolationUnavailable as exc:
        # Infrastructure, not the environment (not 78): the platform retries within its budget.
        print(f"IsolationUnavailable: {exc}", file=sys.stderr, flush=True)
        return 2
    try:
        disable_dumpable()
    except OSError as exc:
        logger.warning("prctl(PR_SET_DUMPABLE, 0) failed: %s", exc)
    all_values, gateway_values = configure_authoring_credentials()
    model_route: ModelRoute | None = None
    try:
        model_route = start_model_route(gateway_values)
        # This process holds the platform's generation credentials, and authoring loads the customer's
        # .env into it: only through the same allowlist as the sandbox controller.
        mark_controller_process()
        target_values = {
            name: all_values[name]
            for name in _TARGET_CREDENTIAL_NAMES
            if all_values.get(name)
        }
        forwarded = list(argv) if argv is not None else sys.argv[1:]
        if target_values and "--target-secrets" not in forwarded:
            _TARGET_SECRETS_PATH.write_text(
                json.dumps(target_values, separators=(",", ":")), encoding="utf-8"
            )
            _TARGET_SECRETS_PATH.chmod(0o600)
            forwarded.extend(["--target-secrets", str(_TARGET_SECRETS_PATH)])
        if "--conversation-capabilities" in forwarded:
            os.environ["ALK_FOREGROUND_COORDINATOR"] = "1"
        job_id, run_id, telemetry, default_provider = _authoring_job_context(forwarded)
        if job_id:
            # Spans carry tool output, and a tool can print a key.
            span_secrets = _span_secret_values(all_values, gateway_values)
            if model_route is not None:
                span_secrets = (*span_secrets, model_route.local_token)
            observability.begin(
                job_id,
                run_id,
                telemetry,
                secret_values=span_secrets,
            )
            observability.stage("authoring")
        from . import input_requests
        from .authoring_runtime_validation import RuntimeValidationError
        from .input_needed import (
            EXIT_NEEDS_INPUT,
            BuildInputRequest,
            checkpoint_resume_point,
            missing_inputs_from_exception,
            write_input_needed,
        )
        from .input_requests import AwaitingInput, EXIT_AWAITING_INPUT
        from .outbound import redact_outbound_text

        input_requests.clear_request()
        output_dir = _authoring_output_dir(forwarded)

        def park(input_request: BuildInputRequest | None) -> int | None:
            if input_request is None or output_dir is None:
                return None
            write_input_needed(input_request, output_dir)
            print(
                "InputNeeded: " + redact_outbound_text(input_request.summary),
                file=sys.stderr,
                flush=True,
            )
            return EXIT_NEEDS_INPUT

        try:
            return authoring_main(forwarded, validate_runtime=True)
        except AwaitingInput as exc:
            print(f"awaiting input {exc.request.question_id}", flush=True)
            return EXIT_AWAITING_INPUT
        except RuntimeValidationError as exc:
            if exc.failure is None:
                parked = park(
                    missing_inputs_from_exception(
                        exc,
                        failed_stage="validating_environment",
                        resume_stage="validation",
                        default_provider=default_provider,
                    )
                )
                if parked is not None:
                    return parked
            elif output_dir is not None:
                try:
                    write_failure_file(exc.failure, output_dir)
                except OSError as write_exc:
                    print(
                        f"could not record the failure file: {write_exc}",
                        file=sys.stderr,
                    )
            print(
                "RuntimeValidationError: " + redact_outbound_text(str(exc)),
                file=sys.stderr,
            )
            _write_failure_cause(
                exc.cause.value if exc.cause else None,
                reason=reason_of(exc),
            )
            # EX_CONFIG: deterministic generated-environment failure, not retryable infra.
            return 78
        except Exception as exc:
            resume_stage, failed_stage = (
                checkpoint_resume_point(output_dir)
                if output_dir is not None
                else ("start", "reading_agent")
            )
            parked = park(
                missing_inputs_from_exception(
                    exc,
                    failed_stage=failed_stage,
                    resume_stage=resume_stage,
                    default_provider=default_provider,
                )
            )
            if parked is not None:
                return parked
            raise
    finally:
        if model_route is not None:
            model_route.close()
        observability.end()
        try:
            _ADC_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            _TARGET_SECRETS_PATH.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
