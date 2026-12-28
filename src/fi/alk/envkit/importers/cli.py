"""CLI subcommands for ``alk env import`` and ``alk env fetch``."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Final

import httpx

from fi.alk import _mode
from fi.alk._user_agent import with_alk_user_agent
from fi.alk.envkit import hub
from fi.alk.envkit.refs import RefError, parse_ref
from fi.alk.harness import platform as harness_platform

from . import detect_ecosystem, get_importer
from .contracts import (
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    UpstreamImportError,
)
from .fetch import HttpFetcher, probe_upstream, redact_text, resolve_floating_ref
from .pins import parse_pinned_ref

__all__ = [
    "DEFAULT_FETCH_TIMEOUT_SECONDS",
    "PREPARE_ENDPOINT_TEMPLATE",
    "ImporterCommand",
    "dispatch_cli_subcommand",
    "fetch_hub_environment",
    "import_upstream",
    "register_cli_subcommands",
]

PREPARE_ENDPOINT_TEMPLATE: Final[str] = (
    "/simulate/api/hub/environments/{handle}/{name}/prepare/"
)
DEFAULT_FETCH_TIMEOUT_SECONDS: Final[float] = 300.0
_DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = 1.0
_MIN_POLL_INTERVAL_SECONDS: Final[float] = 0.05
_MAX_POLL_INTERVAL_SECONDS: Final[float] = 5.0
_SLUG_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9-]+")

_READY_STATUSES: Final[frozenset[str]] = frozenset(
    {"ready", "sealed", "available", "completed"}
)
_PENDING_STATUSES: Final[frozenset[str]] = frozenset(
    {"preparing", "materializing", "certifying", "pending", "queued", "in_progress", "accepted"}
)
_BYO_STATUSES: Final[frozenset[str]] = frozenset({"byo_only", "byo", "pointer_only"})
_GONE_STATUSES: Final[frozenset[str]] = frozenset({"tombstoned", "gone", "not_found"})
_FAILED_STATUSES: Final[frozenset[str]] = frozenset({"refused", "rejected", "failed", "error"})


class ImporterCommand(str, Enum):
    IMPORT = "import"
    FETCH = "fetch"


def _default_dest_name(repo: str, subpath: str) -> str:
    raw_tail = subpath.rsplit("/", 1)[-1] if subpath else repo.split("/", 1)[-1]
    slug = _SLUG_SAFE_RE.sub("-", raw_tail.lower()).strip("-")
    return slug or "imported-env"


def import_upstream(
    raw_ref: str,
    *,
    ecosystem: Ecosystem | str | None = None,
    dest: str | Path | None = None,
    accept_license: str | None = None,
    local_only: bool = False,
    fetcher: Fetcher | None = None,
    environ: Mapping[str, str] | None = None,
) -> ImportResult:
    """Materialize one strictly pinned external upstream ref into an envkit package."""
    if local_only:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Remote upstream import is refused under --local-only.",
            "Remove '--local-only' to fetch from Hugging Face or GitHub.",
            exit_code=2,
        )

    explicit_eco = (
        ecosystem
        if isinstance(ecosystem, Ecosystem)
        else (Ecosystem(ecosystem) if ecosystem is not None else None)
    )
    ref = parse_pinned_ref(raw_ref, ecosystem=explicit_eco)

    owns_fetcher = fetcher is None
    active_fetcher: Fetcher = (
        HttpFetcher(environ=environ) if fetcher is None else fetcher
    )
    try:
        if isinstance(active_fetcher, HttpFetcher):
            probe = probe_upstream(ref, fetcher=active_fetcher, environ=environ)
        else:
            files = active_fetcher.list_files(ref)
            probe = None
            if explicit_eco is None:
                from .contracts import UpstreamProbe

                probe = UpstreamProbe(
                    ref=ref,
                    file_paths=tuple(path for path, _size in files),
                )

        if explicit_eco is not None:
            resolved_eco = explicit_eco
        else:
            assert probe is not None
            detected = detect_ecosystem(probe)
            if detected is None:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Could not auto-detect ecosystem for {ref.canonical_ref}.",
                    "Pass '--ecosystem <harbor|mimo|nemo_gym|verifiers|skyrl_verl>' explicitly.",
                    exit_code=2,
                )
            resolved_eco = detected[0]

        pinned_ref = dataclasses.replace(ref, ecosystem=resolved_eco)
        importer = get_importer(resolved_eco)
        if dest is not None:
            dest_path = Path(dest).expanduser().resolve()
        else:
            dest_path = (
                Path.cwd() / _default_dest_name(pinned_ref.repo, pinned_ref.subpath)
            ).resolve()

        try:
            return importer.materialize(
                pinned_ref,
                dest_path,
                fetcher=active_fetcher,
                license_ack=accept_license,
                probe=probe,
            )
        except UpstreamImportError as exc:
            if "--license-ack" in exc.what or "--license-ack" in exc.next_step:
                raise UpstreamImportError(
                    exc.code,
                    exc.what.replace("--license-ack", "--accept-license"),
                    exc.next_step.replace("--license-ack", "--accept-license"),
                    exit_code=exc.exit_code,
                ) from None
            raise
    finally:
        if owns_fetcher and isinstance(active_fetcher, HttpFetcher):
            active_fetcher.close()


def _build_hub_prepare_headers(
    environ: Mapping[str, str],
) -> tuple[dict[str, str], tuple[str, ...]]:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    secret_values: list[str] = []

    hub_token = environ.get(hub.HUB_TOKEN_ENV_VAR, "").strip()
    if hub_token:
        headers["X-Omega-Hub-Token"] = hub_token
        secret_values.append(hub_token)
    else:
        api_key = ""
        secret_key = ""
        for name in harness_platform.API_KEY:
            candidate = environ.get(name, "").strip()
            if candidate:
                api_key = candidate
                break
        for name in harness_platform.SECRET_KEY:
            candidate = environ.get(name, "").strip()
            if candidate:
                secret_key = candidate
                break
        if api_key:
            headers["X-Api-Key"] = api_key
            secret_values.append(api_key)
            if secret_key:
                headers["X-Secret-Key"] = secret_key
                secret_values.append(secret_key)

    workspace_id = environ.get(harness_platform.WORKSPACE_ID, "").strip()
    if workspace_id:
        headers["X-Workspace-Id"] = workspace_id

    return with_alk_user_agent(headers), tuple(secret_values)


def _parse_retry_after(
    response: httpx.Response,
    body: Mapping[str, Any] | None,
) -> float:
    header_val = response.headers.get("retry-after")
    if header_val is not None:
        try:
            parsed = float(header_val.strip())
            if parsed > 0:
                return min(max(parsed, _MIN_POLL_INTERVAL_SECONDS), _MAX_POLL_INTERVAL_SECONDS)
        except ValueError:
            pass
    if isinstance(body, Mapping):
        body_val = body.get("retry_after_seconds", body.get("retry_after"))
        if isinstance(body_val, (int, float)) and not isinstance(body_val, bool) and body_val > 0:
            return min(max(float(body_val), _MIN_POLL_INTERVAL_SECONDS), _MAX_POLL_INTERVAL_SECONDS)
    return _DEFAULT_POLL_INTERVAL_SECONDS


def fetch_hub_environment(
    env_ref: str,
    *,
    base_url: str | None = None,
    dest: str | Path | None = None,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
    local_only: bool = False,
    environ: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> hub.PullResult:
    """Prepare a Hub environment on demand (Tier 2 pull-through), poll until ready, then pull."""
    active_env = os.environ if environ is None else environ
    if local_only:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Remote Hub fetch is refused under --local-only.",
            "Remove '--local-only' to prepare and pull from the Future AGI Hub.",
            exit_code=2,
        )
    if _mode.kill_switch_set(active_env):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Remote Hub fetch is refused while {_mode.KILL_SWITCH} is off.",
            f"Unset {_mode.KILL_SWITCH} to fetch from the Future AGI Hub.",
            exit_code=2,
        )
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Invalid --timeout value {timeout!r}: must be a positive number of seconds.",
            "Pass a positive number such as '--timeout 300'.",
            exit_code=2,
        )

    try:
        parsed_ref = parse_ref(env_ref)
    except RefError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"Invalid Hub environment reference {env_ref!r}: {exc}",
            "Pass an environment reference in '@handle/name' or '@handle/name@1.0.0' form.",
            exit_code=2,
        ) from exc

    resolved_base_url = hub._resolve_public_base_url(base_url, active_env)
    prepare_url = (
        resolved_base_url
        + PREPARE_ENDPOINT_TEMPLATE.format(
            handle=parsed_ref.handle,
            name=parsed_ref.name,
        )
    )
    request_body: dict[str, Any] = {}
    if parsed_ref.version is not None:
        request_body["version"] = parsed_ref.version

    headers, secret_values = _build_hub_prepare_headers(active_env)
    deadline = time.monotonic() + float(timeout)
    resolved_version = parsed_ref.version

    owns_client = client is None
    active_client = (
        httpx.Client(follow_redirects=False, timeout=min(30.0, float(timeout)))
        if client is None
        else client
    )

    try:
        while True:
            try:
                response = active_client.post(
                    prepare_url,
                    json=request_body,
                    headers=headers,
                )
            except (httpx.HTTPError, OSError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    redact_text(
                        f"Hub prepare request failed: {exc}",
                        secret_values,
                        environ=active_env,
                    ),
                    "Verify Hub connectivity and '--base-url', then retry.",
                    exit_code=2,
                ) from None

            body_obj: Mapping[str, Any] | None = None
            try:
                decoded = response.json()
                if isinstance(decoded, Mapping):
                    body_obj = decoded
            except ValueError:
                body_obj = None

            if response.status_code in (401, 403):
                raise UpstreamImportError(
                    ImportErrorCode.TOKEN_REQUIRED,
                    redact_text(
                        f"Hub prepare request rejected with HTTP {response.status_code} for {parsed_ref.canonical}.",
                        secret_values,
                        environ=active_env,
                    ),
                    "Export Hub/Platform credentials (FI_API_KEY/FI_SECRET_KEY or ALK_HUB_TOKEN) and retry.",
                    exit_code=2,
                )

            if response.status_code in (404, 410):
                raise UpstreamImportError(
                    ImportErrorCode.UPSTREAM_GONE,
                    f"Environment {parsed_ref.canonical} was not found on the Hub (HTTP {response.status_code}).",
                    "Verify the '@handle/name' reference and retry.",
                    exit_code=2,
                )

            if response.status_code in (429, 503):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise UpstreamImportError(
                        ImportErrorCode.FETCH_DENIED,
                        f"Timed out after {timeout:.1f}s waiting for {parsed_ref.canonical} to prepare (HTTP {response.status_code}).",
                        "Retry 'alk env fetch' with a higher '--timeout' value.",
                        exit_code=2,
                    )
                sleep(min(_parse_retry_after(response, body_obj), remaining))
                continue

            if response.status_code == 409 and isinstance(body_obj, Mapping):
                err_code = str(body_obj.get("code") or "").strip().upper()
                if err_code in ("BYO_ONLY", "LICENSE_BYO_ONLY"):
                    cli_cmd = str(body_obj.get("cli_command") or "").strip()
                    lic_spdx = str(body_obj.get("license_spdx") or "<SPDX>").strip() or "<SPDX>"
                    upstream_hint = str(
                        body_obj.get("canonical_ref")
                        or body_obj.get("upstream_ref")
                        or body_obj.get("upstream_url")
                        or "<upstream_ref>"
                    )
                    next_step = (
                        f"Import locally with '{cli_cmd} --accept-license {lic_spdx}'."
                        if cli_cmd
                        else f"Import locally with 'alk env import {upstream_hint} --accept-license {lic_spdx}'."
                    )
                    raise UpstreamImportError(
                        ImportErrorCode.LICENSE_ACK_REQUIRED,
                        f"Environment {parsed_ref.canonical} is a Tier 3 (BYO) pointer and cannot be hosted on Future AGI.",
                        next_step,
                        exit_code=2,
                    )

            if response.status_code not in (200, 202):
                detail = ""
                if isinstance(body_obj, Mapping):
                    raw_detail = body_obj.get("message") or body_obj.get("detail") or ""
                    if raw_detail:
                        detail = f": {raw_detail}"
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    redact_text(
                        f"Hub prepare failed with HTTP {response.status_code}{detail}",
                        secret_values,
                        environ=active_env,
                    ),
                    "Check the Hub environment status and retry.",
                    exit_code=2,
                )

            status_raw = ""
            if isinstance(body_obj, Mapping):
                status_raw = str(
                    body_obj.get("status") or body_obj.get("state") or ""
                ).strip().lower()
                resp_version = body_obj.get("version")
                if (
                    resolved_version is None
                    and isinstance(resp_version, str)
                    and resp_version.strip()
                ):
                    resolved_version = resp_version.strip()

            if response.status_code == 200 and (
                not status_raw or status_raw in _READY_STATUSES
            ):
                break

            if status_raw in _BYO_STATUSES:
                upstream_hint = (
                    str(body_obj.get("canonical_ref") or body_obj.get("upstream_ref") or "<upstream_ref>")
                    if isinstance(body_obj, Mapping)
                    else "<upstream_ref>"
                )
                raise UpstreamImportError(
                    ImportErrorCode.LICENSE_ACK_REQUIRED,
                    f"Environment {parsed_ref.canonical} is a Tier 3 (BYO) pointer and cannot be hosted on Future AGI.",
                    f"Import locally with 'alk env import {upstream_hint} --accept-license <SPDX>'.",
                    exit_code=2,
                )

            if status_raw in _GONE_STATUSES:
                raise UpstreamImportError(
                    ImportErrorCode.UPSTREAM_GONE,
                    f"Environment {parsed_ref.canonical} is no longer available (status={status_raw!r}).",
                    "Check for a newer pinned revision on the Hub.",
                    exit_code=2,
                )

            if status_raw in _FAILED_STATUSES:
                reason = ""
                if isinstance(body_obj, Mapping):
                    raw_reason = body_obj.get("reason") or body_obj.get("detail") or ""
                    if raw_reason:
                        reason = f": {raw_reason}"
                raise UpstreamImportError(
                    ImportErrorCode.NOT_CERTIFIABLE,
                    redact_text(
                        f"Hub preparation failed for {parsed_ref.canonical} (status={status_raw!r}){reason}.",
                        secret_values,
                        environ=active_env,
                    ),
                    "Inspect the upstream package or import locally with 'alk env import'.",
                    exit_code=2,
                )

            if response.status_code == 202 or status_raw in _PENDING_STATUSES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise UpstreamImportError(
                        ImportErrorCode.FETCH_DENIED,
                        f"Timed out after {timeout:.1f}s waiting for {parsed_ref.canonical} to prepare.",
                        "Retry 'alk env fetch' with a higher '--timeout' value.",
                        exit_code=2,
                    )
                sleep(min(_parse_retry_after(response, body_obj), remaining))
                continue

            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Unexpected Hub prepare status {status_raw!r} for {parsed_ref.canonical}.",
                "Update ALK or inspect the Hub prepare API response.",
                exit_code=2,
            )
    finally:
        if owns_client:
            active_client.close()

    pull_ref = (
        f"@{parsed_ref.handle}/{parsed_ref.name}@{resolved_version}"
        if resolved_version is not None
        else parsed_ref.canonical
    )
    return hub.pull_package(
        pull_ref,
        destination=dest,
        local_only=local_only,
        base_url=base_url,
        environ=active_env,
    )


def _cmd_import(parsed: argparse.Namespace) -> int:
    local_only = bool(getattr(parsed, "local_only", False))
    json_output = bool(getattr(parsed, "json_output", False))

    if bool(getattr(parsed, "resolve", False)):
        if local_only:
            raise UpstreamImportError(
                ImportErrorCode.FETCH_DENIED,
                "Remote ref resolution is refused under --local-only.",
                "Remove '--local-only' to resolve a floating upstream ref.",
                exit_code=2,
            )
        pinned_ref = resolve_floating_ref(parsed.ref)
        if json_output:
            print(
                json.dumps(
                    {
                        "status": "resolved",
                        "source_ref": parsed.ref,
                        "pinned_ref": pinned_ref,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(pinned_ref)
        return 0

    result = import_upstream(
        parsed.ref,
        ecosystem=parsed.ecosystem,
        dest=parsed.dest,
        accept_license=parsed.accept_license,
        local_only=local_only,
    )
    payload: dict[str, Any] = {
        "status": "imported",
        "package_dir": str(result.package_dir),
        "tier": int(result.tier),
        "certifiable": bool(result.certifiable),
        "pin": dict(result.pin),
        "notes": list(result.notes),
    }
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))
        print(
            f"alk env import: materialized {result.pin.get('repo', '')}@{str(result.pin.get('revision', ''))[:8]} "
            f"into {result.package_dir} (tier={int(result.tier)}, certifiable={result.certifiable}).",
            file=sys.stderr,
        )
    return 0


def _cmd_fetch(parsed: argparse.Namespace) -> int:
    local_only = bool(getattr(parsed, "local_only", False))
    json_output = bool(getattr(parsed, "json_output", False))
    result = fetch_hub_environment(
        parsed.env_ref,
        base_url=parsed.base_url,
        dest=parsed.dest,
        timeout=parsed.timeout,
        local_only=local_only,
    )
    if json_output:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        print(
            f"alk env fetch: unpacked {result.ref} into {result.destination} "
            f"(package_digest={result.package_digest}).",
            file=sys.stderr,
        )
    return 0


def register_cli_subcommands(
    subparsers: Any,
    add_local_only: Callable[..., None],
) -> None:
    """Register external importer subcommands (``import`` and ``fetch``) on ``alk env``."""
    p_import = subparsers.add_parser(
        ImporterCommand.IMPORT.value,
        help="Import a strictly pinned external RL environment (HF dataset/space or GitHub repo).",
    )
    add_local_only(p_import, is_subparser=True)
    p_import.add_argument(
        "ref",
        metavar="REF",
        help=(
            "Pinned upstream ref ('hf://datasets/<org>/<name>@<40hex>[#subpath]', "
            "'hf://spaces/<org>/<name>@<40hex>[#subpath]', or 'gh://<org>/<repo>@<40hex>[#subpath]'). "
            "Floating refs require '--resolve'."
        ),
    )
    p_import.add_argument(
        "--resolve",
        action="store_true",
        help="Resolve a floating ref (e.g. '@main' or branch) to an immutable 40-char commit SHA without importing.",
    )
    p_import.add_argument(
        "--ecosystem",
        choices=[eco.value for eco in Ecosystem],
        default=None,
        help="Explicit upstream ecosystem override (auto-detected from metadata probe when omitted).",
    )
    p_import.add_argument(
        "--dest",
        default=None,
        metavar="DIR",
        help="Destination directory for the materialized envkit package.",
    )
    p_import.add_argument(
        "--accept-license",
        default=None,
        metavar="SPDX",
        help="Explicit case-sensitive SPDX acknowledgement required for Tier 3 (BYO) upstreams (never persisted).",
    )
    p_import.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON output to stdout.",
    )

    p_fetch = subparsers.add_parser(
        ImporterCommand.FETCH.value,
        help="Prepare an on-demand Hub environment (Tier 2 pull-through) and pull it once ready.",
    )
    add_local_only(p_fetch, is_subparser=True)
    p_fetch.add_argument(
        "env_ref",
        metavar="@handle/name[@version]",
        help="Hub environment reference ('@handle/name' or '@handle/name@version').",
    )
    p_fetch.add_argument(
        "--base-url",
        default=None,
        help="Optional Hub API base URL override (defaults to HARNESS_PLATFORM_URL / FI_BASE_URL).",
    )
    p_fetch.add_argument(
        "--dest",
        default=None,
        metavar="DIR",
        help="Destination directory to unpack the pulled package into.",
    )
    p_fetch.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_FETCH_TIMEOUT_SECONDS,
        help=f"Maximum seconds to wait for Hub preparation (default: {int(DEFAULT_FETCH_TIMEOUT_SECONDS)}).",
    )
    p_fetch.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON output to stdout.",
    )


def dispatch_cli_subcommand(
    subcommand_name: str,
    parsed: argparse.Namespace,
) -> int | None:
    """Dispatch importer subcommands; return ``None`` if not handled here."""
    if subcommand_name == ImporterCommand.IMPORT.value:
        return _cmd_import(parsed)
    if subcommand_name == ImporterCommand.FETCH.value:
        return _cmd_fetch(parsed)
    return None
