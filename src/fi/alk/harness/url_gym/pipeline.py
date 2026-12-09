"""Source-less URL-to-Gym capture -> classify -> replay-compile orchestration pipeline."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fi.alk.harness.agent_type_check import EXIT_REFUSED
from fi.alk.harness.browser_environment import (
    ProxyMode,
    RemoteBrowserConfig,
    remote_browser_config,
)
from fi.alk.harness.bundle_v2 import SecretPurpose
from fi.alk.harness.failure_file import write_failure_file
from fi.alk.harness.job import FailureDomain, HarnessFailure, HarnessStage
from fi.alk.harness.json_file import write_json_atomic
from fi.alk.harness.outbound import redact_outbound_text
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.secrets import runtime_configuration_value
from fi.alk.harness.visual_evidence import _strip_url_secrets

from .blueprint import (
    URL_GYM_PROVENANCE_FILENAME,
    CaptureFailureCode,
    CaptureFailureError,
    SiteBlueprint,
    UrlGymMode,
    UrlGymTrack,
)
from .classify import classify_track
from .compile_replay import (
    _assert_no_symlinks,
    build_url_gym_provenance,
    compile_replay_world,
)
from . import scrub
from .contract import canonical_host_for_slug, synthesize_contract
from .determinism import DEFAULT_LOCALE, DEFAULT_TIMEZONE
from .explorer import Explorer
from .scrub import assert_sealed_artifact_clean

DEFAULT_HOSTED_SECRETS_PATH = Path("/run/futureagi/secrets.json")
_GENERIC_CREDENTIAL_USERNAMES = frozenset(
    {
        "admin",
        "administrator",
        "root",
        "user",
        "test",
        "demo",
        "guest",
        "info",
        "support",
        "system",
        "owner",
        "staff",
        "member",
        "operator",
        "default",
        "anonymous",
    }
)


def _extract_credential_secret_values(
    auth_credential: Mapping[str, Any] | None,
) -> list[str]:
    """Delegate to ``scrub.extract_credential_secret_values`` (SSOT) with a matching fallback."""
    if not isinstance(auth_credential, Mapping):
        return []
    extractor = getattr(scrub, "extract_credential_secret_values", None)
    if callable(extractor):
        return [str(v) for v in extractor(auth_credential) if isinstance(v, str) and v]

    out: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str) and val and val not in out:
            out.append(val)

    username = auth_credential.get("username")
    if (
        isinstance(username, str)
        and len(username.strip()) >= 4
        and username.strip().lower() not in _GENERIC_CREDENTIAL_USERNAMES
    ):
        _add(username)
    for key in (
        "password",
        "token",
        "api_key",
        "secret",
        "access_token",
        "session_token",
        "bearer",
    ):
        _add(auth_credential.get(key))
    cookies = auth_credential.get("cookies")
    if isinstance(cookies, Sequence) and not isinstance(cookies, (str, bytes)):
        for item in cookies:
            if isinstance(item, Mapping):
                _add(item.get("value"))
    for nested_key in ("local_storage", "headers"):
        nested = auth_credential.get(nested_key)
        if isinstance(nested, Mapping):
            for val in nested.values():
                _add(val)
    return out


@dataclass(frozen=True)
class ResolvedWebsiteSecrets:
    """In-memory resolved secrets for one website capture run (never persisted to disk)."""

    auth_credential: dict[str, Any] | None = None
    provider_api_key: str = ""
    provider_proxy_url: str | None = None
    secret_values: tuple[str, ...] = ()


async def _await_if_needed(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _extract_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _read_secrets_file(path: Path | None) -> dict[str, str]:
    """Non-destructive read of a mounted JSON secrets file (``alias -> value``)."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k): str(v)
        for k, v in raw.items()
        if isinstance(k, str) and v is not None and str(v)
    }


def _ref_purpose_value(ref: Any) -> str:
    raw = ref.get("purpose") if isinstance(ref, Mapping) else getattr(ref, "purpose", None)
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _ref_key_value(ref: Any) -> str:
    raw = ref.get("key") if isinstance(ref, Mapping) else getattr(ref, "key", None)
    return str(raw or "").strip()


def _require_declared_secret_ref(
    alias: str,
    *,
    secret_refs: Mapping[str, Any],
    expected_purpose: SecretPurpose,
) -> Any:
    cleaned = alias.strip()
    ref = secret_refs.get(cleaned)
    if ref is None:
        raise ValueError(f"undeclared_secret_alias: {cleaned}")
    if _ref_purpose_value(ref) != expected_purpose.value:
        if expected_purpose is SecretPurpose.TARGET_SITE_LOGIN:
            raise RuntimeError(
                f"website_auth_secret_ref_purpose_invalid: {cleaned!r} must have purpose "
                f"{expected_purpose.value!r}"
            )
        raise RuntimeError(
            f"website_provider_secret_purpose_invalid: {cleaned!r} must have purpose "
            f"{expected_purpose.value!r}"
        )
    return ref


def _lookup_secret_value(
    alias: str,
    *,
    secret_refs: Mapping[str, Any],
    file_secrets: Mapping[str, str],
    environment: Mapping[str, str],
) -> str:
    """Resolve a declared secret alias without ever reading undeclared host env vars."""
    cleaned = alias.strip()
    if not cleaned:
        return ""
    ref = secret_refs.get(cleaned)
    if ref is None:
        return ""
    if cleaned in file_secrets:
        return file_secrets[cleaned]
    ref_key = _ref_key_value(ref)
    if ref_key and ref_key in file_secrets:
        return file_secrets[ref_key]
    from_runtime = runtime_configuration_value(cleaned, environment=environment)
    if from_runtime:
        return from_runtime
    if ref_key:
        from_ref_runtime = runtime_configuration_value(ref_key, environment=environment)
        if from_ref_runtime:
            return from_ref_runtime
    return ""


def _resolve_website_secrets(
    job: Any,
    website: Any,
    *,
    remote_cfg: RemoteBrowserConfig | None = None,
    secrets_path: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> ResolvedWebsiteSecrets:
    """Resolve ``TARGET_SITE_LOGIN`` credentials and ``BROWSER_PROVIDER`` keys in memory.

    All resolved secret strings (login credential values and provider keys) are collected
    into ``secret_values`` so both the Explorer scrub pass and ``compile_replay_world``
    sealed-artifact scan verify zero leakage. Every referenced alias MUST be explicitly
    declared in ``job.agent.secret_refs`` with the matching purpose.
    """
    env = environment if environment is not None else os.environ
    file_secrets: dict[str, str] = {}
    # Load default hosted mount first, then overlay an explicit secrets_path if provided.
    file_secrets.update(_read_secrets_file(DEFAULT_HOSTED_SECRETS_PATH))
    if secrets_path is not None:
        file_secrets.update(_read_secrets_file(Path(secrets_path)))

    agent = getattr(job, "agent", None)
    raw_refs = getattr(agent, "secret_refs", None)
    secret_refs: Mapping[str, Any] = raw_refs if isinstance(raw_refs, Mapping) else {}

    collected_secrets: list[str] = []

    def _record_secret(value: str | None) -> None:
        if isinstance(value, str) and value and value not in collected_secrets:
            collected_secrets.append(value)

    # Collect all BROWSER_PROVIDER secret values for leak scanning regardless of provider path.
    for alias, ref in secret_refs.items():
        if _ref_purpose_value(ref) == SecretPurpose.BROWSER_PROVIDER.value:
            val = _lookup_secret_value(
                str(alias),
                secret_refs=secret_refs,
                file_secrets=file_secrets,
                environment=env,
            )
            _record_secret(val)

    # Resolve remote browser provider API key & optional BYO proxy URL.
    provider_api_key = ""
    provider_proxy_url: str | None = None
    if remote_cfg is not None:
        cred_alias = (remote_cfg.credential_alias or "").strip()
        if cred_alias:
            _require_declared_secret_ref(
                cred_alias,
                secret_refs=secret_refs,
                expected_purpose=SecretPurpose.BROWSER_PROVIDER,
            )
            provider_api_key = _lookup_secret_value(
                cred_alias,
                secret_refs=secret_refs,
                file_secrets=file_secrets,
                environment=env,
            )
            _record_secret(provider_api_key)
        proxy_alias = (remote_cfg.proxy_url_alias or "").strip()
        if remote_cfg.proxy_mode == ProxyMode.BYO and proxy_alias:
            _require_declared_secret_ref(
                proxy_alias,
                secret_refs=secret_refs,
                expected_purpose=SecretPurpose.BROWSER_PROVIDER,
            )
            resolved_proxy = _lookup_secret_value(
                proxy_alias,
                secret_refs=secret_refs,
                file_secrets=file_secrets,
                environment=env,
            )
            if resolved_proxy:
                provider_proxy_url = resolved_proxy
                _record_secret(resolved_proxy)

    # Resolve optional TARGET_SITE_LOGIN credential JSON.
    auth_credential: dict[str, Any] | None = None
    auth_alias = str(getattr(website, "auth_secret_alias", None) or "").strip()
    if auth_alias:
        _require_declared_secret_ref(
            auth_alias,
            secret_refs=secret_refs,
            expected_purpose=SecretPurpose.TARGET_SITE_LOGIN,
        )
        raw_auth = _lookup_secret_value(
            auth_alias,
            secret_refs=secret_refs,
            file_secrets=file_secrets,
            environment=env,
        )
        if not raw_auth:
            raise RuntimeError(
                f"website_auth_secret_missing: could not resolve target_site_login secret {auth_alias!r}"
            )
        try:
            parsed_auth = json.loads(raw_auth)
        except ValueError as exc:
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"auth secret {auth_alias!r} is not valid JSON",
            ) from exc
        if not isinstance(parsed_auth, Mapping) or not parsed_auth:
            raise CaptureFailureError(
                CaptureFailureCode.UNSUPPORTED_AUTH,
                f"auth secret {auth_alias!r} must be a non-empty JSON object",
            )
        auth_credential = dict(parsed_auth)
        for item in _extract_credential_secret_values(auth_credential):
            _record_secret(item)

    return ResolvedWebsiteSecrets(
        auth_credential=auth_credential,
        provider_api_key=provider_api_key,
        provider_proxy_url=provider_proxy_url,
        secret_values=tuple(collected_secrets),
    )


async def capture_website(
    website: Any,
    destination: Path,
    job: Any,
    *,
    session_factory: Callable[..., Any] | None = None,
    resolved_secrets: ResolvedWebsiteSecrets | None = None,
    secrets_path: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> tuple[SiteBlueprint, Path]:
    """Execute the URL-to-Gym Explorer against a remote cloud browser (or test ``session_factory``).

    Local Chromium fallback on the harness host is strictly forbidden: if neither
    ``job.metadata["remote_browser"]`` nor an explicit test ``session_factory`` is
    supplied, this fails loud with ``RuntimeError("website_capture_requires_remote_browser: ...")``.
    """
    from fi.alk.harness.browser_door import BrowserSession

    capture_dir = Path(destination) / "url-gym-capture"
    capture_dir.mkdir(parents=True, exist_ok=True)

    meta = getattr(job, "metadata", None)
    remote_cfg = remote_browser_config(meta) if isinstance(meta, Mapping) else None

    if session_factory is None and remote_cfg is None:
        raise RuntimeError(
            "website_capture_requires_remote_browser: website capture requires "
            "metadata.remote_browser configuration; local Chromium fallback on the "
            "harness host is forbidden"
        )

    secrets = (
        resolved_secrets
        if resolved_secrets is not None
        else _resolve_website_secrets(
            job,
            website,
            remote_cfg=remote_cfg,
            secrets_path=secrets_path,
            environment=environment,
        )
    )

    opened_handles: list[tuple[Any, Any, Any]] = []

    def _open_remote_session(cfg: RemoteBrowserConfig, *, extra_tags: Mapping[str, str] | None = None) -> BrowserSession:
        from fi.alk.harness import cloud_browser
        from fi.alk.harness.cdp_transport import CdpWebSocketTransport

        provider_factory = cloud_browser.resolve(cfg.provider)
        tags: dict[str, str] = {"alk_job": str(getattr(job, "job_id", "") or "")}
        if extra_tags:
            tags.update(extra_tags)
        provider = provider_factory(
            cfg,
            secrets.provider_api_key,
            proxy_url=secrets.provider_proxy_url,
            work_dir=capture_dir,
            tags=tags,
        )
        cloud_session = provider.open()
        try:
            browser_session = BrowserSession(
                capture_dir,
                transport_factory=lambda: CdpWebSocketTransport(
                    cloud_session.ws_url, headers=cloud_session.headers
                ),
            )
            browser_session.start()
        except BaseException:
            provider.close(cloud_session)
            raise
        opened_handles.append((provider, cloud_session, browser_session))
        return browser_session

    def _open_injected_session(*, stealth: bool) -> Any:
        assert session_factory is not None
        browser_session = session_factory(capture_dir, stealth=stealth)
        starter = getattr(browser_session, "start", None)
        if callable(starter):
            starter()
        opened_handles.append((None, None, browser_session))
        return browser_session

    try:
        if session_factory is not None:
            session = _open_injected_session(stealth=False)

            def _retry_injected_stealth() -> Any:
                return _open_injected_session(stealth=True)

            retry_with_stealth: Callable[[], Any] = _retry_injected_stealth
        else:
            assert remote_cfg is not None
            session = _open_remote_session(remote_cfg)
            initial_provider = opened_handles[-1][0]

            def _retry_with_stealth() -> BrowserSession:
                caps = initial_provider.capabilities
                stealth_cfg = replace(
                    remote_cfg,
                    stealth="advanced",
                    solve_captcha=True if caps.captcha else remote_cfg.solve_captcha,
                    proxy_mode=(
                        ProxyMode.PROVIDER_RESIDENTIAL
                        if remote_cfg.proxy_mode == ProxyMode.NONE
                        and caps.residential_proxy
                        else remote_cfg.proxy_mode
                    ),
                )
                return _open_remote_session(
                    stealth_cfg, extra_tags={"alk_stealth_retry": "1"}
                )

            retry_with_stealth = _retry_with_stealth

        explorer_instance = Explorer(
            session,
            capture_dir,
            requested_max_states=website.max_states,
            extra_origins=tuple(website.extra_origins),
            capture_write_policy=website.capture_write_policy,
            auth_credential=secrets.auth_credential,
            secret_values=secrets.secret_values,
            openapi_spec=website.openapi_spec,
            retry_with_stealth=retry_with_stealth,
        )
        blueprint = await asyncio.to_thread(explorer_instance.explore, website.url)
        return blueprint, capture_dir
    finally:
        for provider, cloud_session, browser_session in reversed(opened_handles):
            try:
                stopper = getattr(browser_session, "stop", None)
                if callable(stopper):
                    stopper()
            finally:
                if provider is not None and cloud_session is not None:
                    provider.close(cloud_session)


def _normalize_capture_output(
    raw_capture: Any,
    destination: Path,
) -> tuple[SiteBlueprint, Path]:
    capture_dir = destination / "url-gym-capture"
    if isinstance(raw_capture, SiteBlueprint):
        return raw_capture, capture_dir
    if (
        isinstance(raw_capture, tuple)
        and len(raw_capture) == 2
        and isinstance(raw_capture[0], SiteBlueprint)
    ):
        return raw_capture[0], Path(raw_capture[1])
    if isinstance(raw_capture, Mapping) and "blueprint" in raw_capture:
        raw_bp = raw_capture["blueprint"]
        blueprint = (
            raw_bp
            if isinstance(raw_bp, SiteBlueprint)
            else SiteBlueprint.model_validate(raw_bp)
        )
        raw_dir = (
            raw_capture.get("capture_dir")
            or raw_capture.get("blobs_dir")
            or raw_capture.get("root")
        )
        if raw_dir:
            capture_dir = Path(raw_dir)
        return blueprint, capture_dir
    if hasattr(raw_capture, "blueprint"):
        raw_bp = raw_capture.blueprint
        blueprint = (
            raw_bp
            if isinstance(raw_bp, SiteBlueprint)
            else SiteBlueprint.model_validate(raw_bp)
        )
        raw_dir = (
            getattr(raw_capture, "capture_dir", None)
            or getattr(raw_capture, "blobs_dir", None)
            or getattr(raw_capture, "root", None)
        )
        if raw_dir:
            capture_dir = Path(raw_dir)
        return blueprint, capture_dir
    return SiteBlueprint.model_validate(raw_capture), capture_dir


def _classify_exception_for_stage(
    exc: Exception,
    stage: str,
    *,
    secret_values: Sequence[str],
) -> tuple[int, str, str, FailureDomain]:
    """Derive ``(status, code, redacted_detail, failure_domain)`` for any stage failure."""
    if isinstance(exc, CaptureFailureError):
        detail = redact_outbound_text(exc.detail, extra_secret_values=secret_values)
        return EXIT_REFUSED, exc.code.value, detail, FailureDomain.ENVIRONMENT
    if isinstance(exc, ReleaseError):
        detail = redact_outbound_text(exc.detail, extra_secret_values=secret_values)
        return EXIT_REFUSED, exc.code, detail, FailureDomain.ENVIRONMENT

    raw_msg = str(exc) or type(exc).__name__
    detail = redact_outbound_text(raw_msg, extra_secret_values=secret_values)
    if isinstance(exc, ValueError) and raw_msg.startswith("url_gym_mode_infeasible:"):
        return EXIT_REFUSED, "url_gym_mode_infeasible", detail, FailureDomain.ENVIRONMENT
    if isinstance(exc, ValueError) and raw_msg.startswith("undeclared_secret_alias:"):
        return EXIT_REFUSED, "undeclared_secret_alias", detail, FailureDomain.PLATFORM_SYNC
    if isinstance(exc, RuntimeError) and raw_msg.startswith(
        "website_capture_requires_remote_browser:"
    ):
        return (
            EXIT_REFUSED,
            "website_capture_requires_remote_browser",
            detail,
            FailureDomain.ENVIRONMENT,
        )
    if isinstance(exc, RuntimeError) and raw_msg.startswith(
        ("website_auth_secret_", "website_provider_secret_")
    ):
        code = raw_msg.split(":", 1)[0].strip()
        return EXIT_REFUSED, code, detail, FailureDomain.PLATFORM_SYNC
    return 1, f"{stage}_failed", detail, FailureDomain.ENVIRONMENT


def _stage_enum(stage: str) -> HarnessStage:
    if stage == "capturing_site":
        return HarnessStage.CAPTURING_SITE
    if stage == "classifying_site":
        return HarnessStage.CLASSIFYING_SITE
    if stage == "compiling_replay":
        return HarnessStage.COMPILING_REPLAY
    return HarnessStage.BUILDING_ENVIRONMENT


def _emit_stage_failure(
    emit: Callable[..., None],
    destination: Path,
    stage: str,
    exc: Exception,
    *,
    secret_values: Sequence[str],
) -> None:
    status, code, detail, domain = _classify_exception_for_stage(
        exc, stage, secret_values=secret_values
    )
    emit(
        "harness.stage.failed",
        stage,
        status=status,
        code=code,
        detail=detail,
        retryable=False,
    )
    write_failure_file(
        HarnessFailure(
            domain=domain,
            stage=_stage_enum(stage),
            code=code,
            message=detail,
            retryable=False,
        ),
        destination,
    )


async def run_website_capture_pipeline(
    job: Any,
    destination: Path,
    *,
    emit: Callable[..., None],
    explorer: Callable[..., Any] | None = None,
    classifier: Callable[..., Any] | None = None,
    contract_synthesizer: Callable[..., Any] | None = None,
    replay_compiler: Callable[..., Any] | None = None,
    session_factory: Callable[..., Any] | None = None,
    secrets_path: Path | None = None,
    environment: Mapping[str, str] | None = None,
    write_overlay: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the source-less URL-to-Gym capture -> classify -> replay-compile pipeline."""
    website = getattr(getattr(job, "source", None), "website", None)
    if website is None:
        raise ValueError("source_locator_missing: website")

    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root_provenance_path = destination / URL_GYM_PROVENANCE_FILENAME
    provenance_path = destination / "generic-harness" / URL_GYM_PROVENANCE_FILENAME
    # Clear any stale provenance artifacts before running so failures never leave stale data.
    root_provenance_path.unlink(missing_ok=True)
    provenance_path.unlink(missing_ok=True)
    safe_target_url = _strip_url_secrets(website.url)

    meta = getattr(job, "metadata", None)
    remote_cfg = remote_browser_config(meta) if isinstance(meta, Mapping) else None
    resolved_secrets = ResolvedWebsiteSecrets()

    # 1. capturing_site
    emit("harness.stage.started", "capturing_site", target_url=safe_target_url)
    try:
        # Resolve secrets inside the capturing_site stage so missing/invalid credentials emit
        # a terminal harness.stage.failed event.
        if explorer is None or website.auth_secret_alias or remote_cfg is not None:
            resolved_secrets = _resolve_website_secrets(
                job,
                website,
                remote_cfg=remote_cfg,
                secrets_path=secrets_path,
                environment=environment,
            )
        if explorer is not None:
            raw_capture = await _await_if_needed(explorer(website, destination, job))
        else:
            raw_capture = await capture_website(
                website,
                destination,
                job,
                session_factory=session_factory,
                resolved_secrets=resolved_secrets,
                secrets_path=secrets_path,
                environment=environment,
            )
        blueprint, capture_dir = _normalize_capture_output(raw_capture, destination)
    except Exception as exc:
        _emit_stage_failure(
            emit,
            destination,
            "capturing_site",
            exc,
            secret_values=resolved_secrets.secret_values,
        )
        raise

    emit(
        "harness.stage.completed",
        "capturing_site",
        status=0,
        states=len(blueprint.states),
        exchanges=len(blueprint.exchanges),
        origins=len(blueprint.origins),
    )

    # 2. classifying_site
    emit("harness.stage.started", "classifying_site", requested_mode=website.mode)
    try:
        requested_mode = UrlGymMode(website.mode)
        if classifier is not None:
            decision = await _await_if_needed(classifier(blueprint, requested_mode))
        else:
            decision = classify_track(
                blueprint,
                requested_mode,
                blueprint_root=capture_dir,
            )

        track = (
            decision.track
            if isinstance(decision.track, UrlGymTrack)
            else UrlGymTrack(str(decision.track))
        )

        # P1-14: Wave 4 must fail loud on hybrid without a write overlay rather than
        # silently compiling plain replay while telling the agent to mutate non-existent endpoints.
        if track is UrlGymTrack.HYBRID and not write_overlay:
            raise ValueError("url_gym_mode_infeasible:hybrid_overlay_unavailable")

        if contract_synthesizer is not None:
            contract = await _await_if_needed(contract_synthesizer(blueprint, decision))
        else:
            contract = synthesize_contract(blueprint, decision)

        contract_payload = (
            contract.model_dump(mode="json")
            if hasattr(contract, "model_dump")
            else dict(contract)
        )
        write_json_atomic(destination / "contract.json", contract_payload)
    except Exception as exc:
        _emit_stage_failure(
            emit,
            destination,
            "classifying_site",
            exc,
            secret_values=resolved_secrets.secret_values,
        )
        raise

    needs_replay_compile = track in (UrlGymTrack.REPLAY, UrlGymTrack.HYBRID)
    canonical_host = canonical_host_for_slug(blueprint.canonical_slug)

    def _write_canonical_provenance(payload: Mapping[str, Any]) -> None:
        write_json_atomic(provenance_path, dict(payload))
        if not root_provenance_path.is_file():
            write_json_atomic(root_provenance_path, dict(payload))
        if resolved_secrets.secret_values:
            try:
                assert_sealed_artifact_clean(
                    provenance_path, resolved_secrets.secret_values
                )
                assert_sealed_artifact_clean(
                    root_provenance_path, resolved_secrets.secret_values
                )
            except Exception:
                provenance_path.unlink(missing_ok=True)
                root_provenance_path.unlink(missing_ok=True)
                raise

    # 3. compiling_replay (when REPLAY or HYBRID with write_overlay)
    compile_result: Any = None
    if needs_replay_compile:
        emit(
            "harness.stage.completed",
            "classifying_site",
            status=0,
            track=track.value,
            reasons=list(getattr(decision, "reasons", ()) or ()),
        )
        emit("harness.stage.started", "compiling_replay", track=track.value)
        try:
            if replay_compiler is not None:
                compile_result = await _await_if_needed(
                    replay_compiler(
                        blueprint,
                        decision,
                        destination,
                        capture_dir,
                        job,
                    )
                )
            else:
                compile_result = compile_replay_world(
                    blueprint,
                    capture_dir,
                    destination,
                    decision=decision,
                    secret_values=resolved_secrets.secret_values,
                    requested_mode=website.mode,
                    write_overlay=write_overlay,
                )

            # Use the canonical provenance written by compile_replay_world when available;
            # otherwise build the exact same canonical schema AFTER verifying clean bundle.
            compiled_url_gym = _extract_attr_or_key(compile_result, "url_gym")
            if root_provenance_path.is_file() and isinstance(compiled_url_gym, Mapping):
                provenance = dict(compiled_url_gym)
            else:
                _assert_no_symlinks(destination)
                assert_sealed_artifact_clean(
                    destination, resolved_secrets.secret_values
                )
                provenance = build_url_gym_provenance(
                    blueprint,
                    decision,
                    canonical_host=str(
                        _extract_attr_or_key(compile_result, "canonical_host")
                        or canonical_host
                    ),
                    archive_digest=(
                        _extract_attr_or_key(compile_result, "archive_digest")
                        or (
                            compiled_url_gym.get("archive_digest")
                            if isinstance(compiled_url_gym, Mapping)
                            else None
                        )
                    ),
                    requested_mode=website.mode,
                    structural_score=(
                        _extract_attr_or_key(compile_result, "structural_score")
                        or (
                            compiled_url_gym.get("structural_score")
                            if isinstance(compiled_url_gym, Mapping)
                            else None
                        )
                    ),
                    structural_scores=(
                        compiled_url_gym.get("structural_scores")
                        if isinstance(compiled_url_gym, Mapping)
                        else None
                    ),
                )
            _write_canonical_provenance(provenance)
        except Exception as exc:
            provenance_path.unlink(missing_ok=True)
            root_provenance_path.unlink(missing_ok=True)
            _emit_stage_failure(
                emit,
                destination,
                "compiling_replay",
                exc,
                secret_values=resolved_secrets.secret_values,
            )
            raise
    else:
        # CLONE track: still scan destination before writing canonical provenance.
        try:
            _assert_no_symlinks(destination)
            assert_sealed_artifact_clean(destination, resolved_secrets.secret_values)
            provenance = build_url_gym_provenance(
                blueprint,
                decision,
                canonical_host=canonical_host,
                archive_digest=None,
                requested_mode=website.mode,
            )
            _write_canonical_provenance(provenance)
        except Exception as exc:
            provenance_path.unlink(missing_ok=True)
            root_provenance_path.unlink(missing_ok=True)
            _emit_stage_failure(
                emit,
                destination,
                "classifying_site",
                exc,
                secret_values=resolved_secrets.secret_values,
            )
            raise

    # Merge authored URL-to-Gym & offline surface metadata into job.metadata and <destination>/job.json.
    target_host = (urlsplit(blueprint.target_url).hostname or "").lower()
    default_aliases: dict[str, str] = {}
    for origin in blueprint.origins:
        host = (origin.host or "").strip().lower()
        if host and host not in default_aliases:
            default_aliases[host] = canonical_host
    if target_host and target_host not in default_aliases:
        default_aliases[target_host] = canonical_host

    browser_determinism = _extract_attr_or_key(
        compile_result, "browser_determinism"
    ) or {
        "capture_epoch_ms": int(blueprint.capture_epoch_ms),
        "seed": int(blueprint.prng_seed) & 0xFFFFFFFF,
        "timezone": DEFAULT_TIMEZONE,
        "locale": DEFAULT_LOCALE,
    }
    browser_first_page = _strip_url_secrets(
        str(
            _extract_attr_or_key(compile_result, "browser_first_page")
            or blueprint.target_url
        )
    )

    url_gym_meta = dict(provenance)
    url_gym_meta.setdefault("mode", website.mode)

    if isinstance(meta, dict):
        meta["browser_determinism"] = dict(browser_determinism)
        meta["browser_first_page"] = browser_first_page
        meta["browser_local_world"] = True
        meta["url_gym"] = url_gym_meta
        meta.pop("remote_browser", None)
        if meta.get("browser_egress_policy") not in (None, "strict"):
            meta.pop("browser_egress_policy", None)
        if needs_replay_compile:
            simulated_sites = _extract_attr_or_key(
                compile_result, "simulated_sites"
            ) or [canonical_host]
            site_host_aliases = (
                _extract_attr_or_key(compile_result, "site_host_aliases")
                or default_aliases
            )
            meta["simulated_sites"] = list(simulated_sites)
            meta["site_host_aliases"] = {
                str(k): str(v) for k, v in dict(site_host_aliases).items()
            }
        if hasattr(job, "model_dump_json"):
            (destination / "job.json").write_text(
                job.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )

    if needs_replay_compile:
        emit(
            "harness.stage.completed",
            "compiling_replay",
            status=0,
            track=track.value,
            archive_digest=provenance.get("archive_digest"),
        )
    else:
        emit(
            "harness.stage.completed",
            "classifying_site",
            status=0,
            track=track.value,
            reasons=list(getattr(decision, "reasons", ()) or ()),
        )

    return {
        "blueprint": blueprint,
        "decision": decision,
        "contract": contract,
        "compile_result": compile_result,
        "provenance": provenance,
        "provenance_path": provenance_path,
    }


__all__ = [
    "DEFAULT_HOSTED_SECRETS_PATH",
    "ResolvedWebsiteSecrets",
    "capture_website",
    "run_website_capture_pipeline",
]
