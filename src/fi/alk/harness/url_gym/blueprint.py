"""Typed blueprint and failure-code contracts for Lane 2 (URL-to-Gym).

All models are frozen Pydantic v2 models with ``extra="forbid"`` so malformed
blueprints or unexpected fields fail loud at validation time.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SITE_BLUEPRINT_SCHEMA_VERSION = "alk.site-blueprint.v1"
URL_GYM_PROVENANCE_FILENAME = "url-gym-provenance.json"
URL_GYM_PROVENANCE_SCHEMA_VERSION = "alk.url-gym-provenance.v1"


class UrlGymMode(str, Enum):
    AUTO = "auto"
    REPLAY = "replay"
    HYBRID = "hybrid"
    CLONE = "clone"


class UrlGymTrack(str, Enum):
    REPLAY = "replay"
    HYBRID = "hybrid"
    CLONE = "clone"


class CaptureWritePolicy(str, Enum):
    BLOCK = "block"
    SANDBOX_TENANT = "sandbox_tenant"


class CaptureFailureCode(str, Enum):
    """Non-retryable capture failure codes emitted on ``harness.stage.failed``."""

    MFA_REQUIRED = "capture_mfa_required"
    BOT_WALL = "capture_bot_wall"
    UNSUPPORTED_AUTH = "capture_unsupported_auth"


class CaptureFailureError(RuntimeError):
    """Raised by the Explorer when site capture hits a non-retryable capture failure."""

    def __init__(
        self,
        code: CaptureFailureCode,
        detail: str,
        *,
        stage: str = "capturing_site",
    ) -> None:
        self.code = code
        self.detail = detail
        self.stage = stage
        self.retryable = False
        super().__init__(f"{code.value}: {detail}")


class Origin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str
    scheme: Literal["http", "https"] = "https"
    port: int = Field(default=443, ge=1, le=65535)


class Exchange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int = Field(ge=0)
    method: str
    url: str
    origin: str
    path: str
    query: tuple[tuple[str, str], ...] = ()
    req_headers: dict[str, str] = Field(default_factory=dict)
    req_body_ref: str | None = None
    status: int = Field(ge=0, le=599)
    resp_headers: dict[str, str] = Field(default_factory=dict)
    resp_body_ref: str | None = None
    mime: str = ""
    resource_type: str = ""
    state_id: int | None = None
    seq: int = Field(default=0, ge=0)


class StateCapture(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int = Field(ge=0)
    url: str
    path_template: str
    title: str = ""
    screenshot_ref: str = ""
    ax_tree_ref: str = ""
    dom_skeleton_ref: str = ""
    dhash: str = ""


class InteractionFlow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    seed: str = ""
    steps: tuple[dict[str, Any], ...] = ()
    url_before: str = ""
    url_after: str = ""
    exchanges: tuple[int, ...] = ()
    dom_diff: dict[str, Any] = Field(default_factory=dict)


class MutationProbe(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    url: str
    origin: str
    path: str
    req_headers: dict[str, str] = Field(default_factory=dict)
    req_body_ref: str | None = None
    content_type: str = ""
    response_observed: bool = False
    status: int | None = None
    resp_body_ref: str | None = None
    state_id: int | None = None


class VolatileRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    volatile_params: tuple[str, ...] = ()
    volatile_json_paths: tuple[str, ...] = ()
    volatile_headers: tuple[str, ...] = ()
    token_sort_params: tuple[str, ...] = ()


class DesignTokens(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    palette: tuple[str, ...] = ()
    fonts: tuple[str, ...] = ()
    spacing: tuple[str, ...] = ()
    landmarks: dict[str, dict[str, str]] = Field(default_factory=dict)


class OpenApiDigest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = ""
    version: str = ""
    servers: tuple[str, ...] = ()
    operations: tuple[dict[str, Any], ...] = ()
    schemas: dict[str, dict[str, Any]] = Field(default_factory=dict)


class ReplaySelfCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    states_checked: int = Field(default=0, ge=0)
    csp_violations: int = Field(default=0, ge=0)
    cache_misses: int = Field(default=0, ge=0)
    total_requests: int = Field(default=0, ge=0)
    max_dhash_delta: int = Field(default=0, ge=0)
    per_state: tuple[dict[str, Any], ...] = ()


class SiteBlueprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["alk.site-blueprint.v1"] = SITE_BLUEPRINT_SCHEMA_VERSION
    target_url: str
    canonical_slug: str
    capture_epoch_ms: int = Field(ge=0)
    prng_seed: int = Field(ge=0)
    origins: tuple[Origin, ...] = ()
    states: tuple[StateCapture, ...] = ()
    exchanges: tuple[Exchange, ...] = ()
    flows: tuple[InteractionFlow, ...] = ()
    mutations: tuple[MutationProbe, ...] = ()
    volatile_params: VolatileRules = Field(default_factory=VolatileRules)
    design_tokens: DesignTokens = Field(default_factory=DesignTokens)
    spa_fallback_prefixes: tuple[str, ...] = ()
    realtime_required: bool = False
    openapi: OpenApiDigest | None = None
    robots_disallowed: tuple[str, ...] = ()
    truncated: bool = False
    self_check: ReplaySelfCheck | None = None


__all__ = [
    "CaptureFailureCode",
    "CaptureFailureError",
    "CaptureWritePolicy",
    "DesignTokens",
    "Exchange",
    "InteractionFlow",
    "MutationProbe",
    "OpenApiDigest",
    "Origin",
    "ReplaySelfCheck",
    "SITE_BLUEPRINT_SCHEMA_VERSION",
    "SiteBlueprint",
    "StateCapture",
    "URL_GYM_PROVENANCE_FILENAME",
    "URL_GYM_PROVENANCE_SCHEMA_VERSION",
    "UrlGymMode",
    "UrlGymTrack",
    "VolatileRules",
]
