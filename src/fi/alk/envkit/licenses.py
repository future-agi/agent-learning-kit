from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Final

__all__ = [
    "HostingPolicy",
    "LICENSE_TABLE",
    "LicenseDecision",
    "LicenseRule",
    "LicenseViolationError",
    "evaluate_licenses",
    "lookup_license",
    "validate_fork_licenses",
]


class HostingPolicy(str, Enum):
    HOSTED = "hosted"
    PRIVATE = "private"
    BYO_ONLY = "byo_only"
    REFUSED = "refused"


class LicenseViolationError(ValueError):
    """Raised when a fork breaks the base environment's licence obligations."""


@dataclass(frozen=True)
class LicenseRule:
    spdx: str
    hosting: HostingPolicy
    notice_required: bool
    forks_keep_licence: bool


@dataclass(frozen=True)
class _PolicyCapabilities:
    allow_local: bool
    local_warning: bool
    allow_certify: bool
    allow_private_push: bool
    allow_public_push: bool


@dataclass(frozen=True)
class LicenseDecision:
    hosting: HostingPolicy
    notice_required: bool
    forks_keep_licence: bool
    allow_local: bool
    local_warning: bool
    allow_certify: bool
    allow_private_push: bool
    allow_public_push: bool
    package_license: str
    data_licenses: tuple[str, ...] = ()
    refused_licenses: tuple[str, ...] = ()


_HOSTING_STRICTNESS: Final[dict[HostingPolicy, int]] = {
    HostingPolicy.HOSTED: 0,
    HostingPolicy.PRIVATE: 1,
    HostingPolicy.BYO_ONLY: 2,
    HostingPolicy.REFUSED: 3,
}

_POLICY_CAPABILITIES: Final[dict[HostingPolicy, _PolicyCapabilities]] = {
    HostingPolicy.HOSTED: _PolicyCapabilities(
        allow_local=True,
        local_warning=False,
        allow_certify=True,
        allow_private_push=True,
        allow_public_push=True,
    ),
    HostingPolicy.PRIVATE: _PolicyCapabilities(
        allow_local=True,
        local_warning=False,
        allow_certify=True,
        allow_private_push=True,
        allow_public_push=False,
    ),
    HostingPolicy.BYO_ONLY: _PolicyCapabilities(
        allow_local=True,
        local_warning=False,
        allow_certify=True,
        allow_private_push=False,
        allow_public_push=False,
    ),
    HostingPolicy.REFUSED: _PolicyCapabilities(
        allow_local=True,
        local_warning=True,
        allow_certify=False,
        allow_private_push=False,
        allow_public_push=False,
    ),
}


def _build_closed_table() -> Mapping[str, LicenseRule]:
    permissive_hosted = (
        "Apache-2.0",
        "MIT",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "ISC",
        "CC0-1.0",
        "CC-BY-4.0",
        "CDLA-Permissive-2.0",
        "ODC-By-1.0",
    )
    share_alike_hosted = (
        "CC-BY-SA-4.0",
        "ODbL-1.0",
    )
    private_only = ("LicenseRef-Proprietary",)
    byo_only = (
        "CC-BY-NC-4.0",
        "CC-BY-NC-SA-4.0",
    )
    explicitly_refused = ("CC-BY-ND-4.0",)

    entries: dict[str, LicenseRule] = {}
    for spdx in permissive_hosted:
        entries[spdx] = LicenseRule(
            spdx=spdx,
            hosting=HostingPolicy.HOSTED,
            notice_required=True,
            forks_keep_licence=False,
        )
    for spdx in share_alike_hosted:
        entries[spdx] = LicenseRule(
            spdx=spdx,
            hosting=HostingPolicy.HOSTED,
            notice_required=True,
            forks_keep_licence=True,
        )
    for spdx in private_only:
        entries[spdx] = LicenseRule(
            spdx=spdx,
            hosting=HostingPolicy.PRIVATE,
            notice_required=False,
            forks_keep_licence=False,
        )
    for spdx in byo_only:
        entries[spdx] = LicenseRule(
            spdx=spdx,
            hosting=HostingPolicy.BYO_ONLY,
            notice_required=True,
            forks_keep_licence=False,
        )
    for spdx in explicitly_refused:
        entries[spdx] = LicenseRule(
            spdx=spdx,
            hosting=HostingPolicy.REFUSED,
            notice_required=False,
            forks_keep_licence=False,
        )
    return MappingProxyType(entries)


LICENSE_TABLE: Final[Mapping[str, LicenseRule]] = _build_closed_table()


def _validate_spdx_inputs(
    package_license: str,
    data_licenses: Sequence[str],
) -> tuple[str, ...]:
    if not isinstance(package_license, str):
        raise TypeError("package_license must be a str")
    if isinstance(data_licenses, (str, bytes)):
        raise TypeError("data_licenses must be a sequence of SPDX strings, not str")
    validated: list[str] = []
    for spdx in data_licenses:
        if not isinstance(spdx, str):
            raise TypeError("every entry in data_licenses must be a str")
        validated.append(spdx)
    return tuple(validated)


def lookup_license(spdx: str) -> LicenseRule:
    """Resolve one SPDX identifier against the closed licence table."""
    if not isinstance(spdx, str):
        raise TypeError("spdx must be a str")
    rule = LICENSE_TABLE.get(spdx)
    if rule is not None:
        return rule
    return LicenseRule(
        spdx=spdx,
        hosting=HostingPolicy.REFUSED,
        notice_required=False,
        forks_keep_licence=False,
    )


def evaluate_licenses(
    package_license: str,
    data_licenses: Sequence[str] = (),
) -> LicenseDecision:
    """Compute the strictest hosting policy across package and data licences."""
    validated_data = _validate_spdx_inputs(package_license, data_licenses)
    all_spdx = (package_license, *validated_data)
    rules = tuple(lookup_license(spdx) for spdx in all_spdx)

    hosting = max(
        (rule.hosting for rule in rules),
        key=lambda policy: _HOSTING_STRICTNESS[policy],
    )
    if hosting is HostingPolicy.REFUSED:
        notice_required = False
        forks_keep_licence = False
    else:
        notice_required = any(rule.notice_required for rule in rules)
        forks_keep_licence = any(rule.forks_keep_licence for rule in rules)

    refused_licenses = tuple(
        dict.fromkeys(
            rule.spdx for rule in rules if rule.hosting is HostingPolicy.REFUSED
        )
    )
    capabilities = _POLICY_CAPABILITIES[hosting]

    return LicenseDecision(
        hosting=hosting,
        notice_required=notice_required,
        forks_keep_licence=forks_keep_licence,
        allow_local=capabilities.allow_local,
        local_warning=capabilities.local_warning,
        allow_certify=capabilities.allow_certify,
        allow_private_push=capabilities.allow_private_push,
        allow_public_push=capabilities.allow_public_push,
        package_license=package_license,
        data_licenses=validated_data,
        refused_licenses=refused_licenses,
    )


def validate_fork_licenses(
    *,
    base_package_license: str,
    fork_package_license: str,
    base_data_licenses: Sequence[str] = (),
    fork_data_licenses: Sequence[str] = (),
) -> LicenseDecision:
    """Validate that a fork preserves share-alike, base data, and hosting rules."""
    base_decision = evaluate_licenses(base_package_license, base_data_licenses)
    fork_decision = evaluate_licenses(fork_package_license, fork_data_licenses)

    if base_decision.hosting is HostingPolicy.REFUSED:
        raise LicenseViolationError(
            f"cannot fork base with refused licences: {', '.join(base_decision.refused_licenses)}"
        )
    if fork_decision.hosting is HostingPolicy.REFUSED:
        raise LicenseViolationError(
            f"fork declares refused licences: {', '.join(fork_decision.refused_licenses)}"
        )

    base_package_rule = lookup_license(base_package_license)
    if (
        base_package_rule.forks_keep_licence
        and fork_package_license != base_package_license
    ):
        raise LicenseViolationError(
            f"fork of share-alike package licence {base_package_license!r} "
            f"must keep {base_package_license!r}, got {fork_package_license!r}"
        )

    missing_data_licenses = [
        spdx
        for spdx in base_decision.data_licenses
        if spdx not in fork_decision.data_licenses
    ]
    if missing_data_licenses:
        raise LicenseViolationError(
            f"fork must keep all base data licences; missing: {', '.join(missing_data_licenses)}"
        )

    if (
        _HOSTING_STRICTNESS[fork_decision.hosting]
        < _HOSTING_STRICTNESS[base_decision.hosting]
    ):
        raise LicenseViolationError(
            f"fork hosting policy {fork_decision.hosting.value!r} cannot be less "
            f"strict than base hosting policy {base_decision.hosting.value!r}"
        )

    return fork_decision
