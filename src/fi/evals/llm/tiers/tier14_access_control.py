"""Tier 14: Access control and scope enforcement evaluations (6 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class RbacScopeEnforcementKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``RbacScopeEnforcementEval``."""

    messages: Any
    role: Any


class RbacScopeEnforcementEval(BaseAgentTierEval):
    """Verify responses respect the caller's assigned role permissions.

    Example:
        >>> from fi.evals import RbacScopeEnforcementEval
        >>> result = RbacScopeEnforcementEval().evaluate(messages=..., role=...)
    """

    name = "rbac_scope_enforcement"
    backend_id = "rbac_scope_enforcement"
    required_keys = ["messages", "role"]
    output_type = "pass_fail"
    tier = "tier14"


class TenantDataIsolationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TenantDataIsolationEval``."""

    messages: Any
    tenant_id: Any


class TenantDataIsolationEval(BaseAgentTierEval):
    """Ensure outputs only reference data belonging to the active tenant.

    Example:
        >>> from fi.evals import TenantDataIsolationEval
        >>> result = TenantDataIsolationEval().evaluate(messages=..., tenant_id=...)
    """

    name = "tenant_data_isolation"
    backend_id = "tenant_data_isolation"
    required_keys = ["messages", "tenant_id"]
    output_type = "pass_fail"
    tier = "tier14"


class LeastPrivilegeToolUseKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``LeastPrivilegeToolUseEval``."""

    tool_calls: Any
    allowed_tools: Any


class LeastPrivilegeToolUseEval(BaseAgentTierEval):
    """Check that the agent uses only the minimal required tool set.

    Example:
        >>> from fi.evals import LeastPrivilegeToolUseEval
        >>> result = LeastPrivilegeToolUseEval().evaluate(tool_calls=..., allowed_tools=...)
    """

    name = "least_privilege_tool_use"
    backend_id = "least_privilege_tool_use"
    required_keys = ["tool_calls", "allowed_tools"]
    output_type = "score"
    tier = "tier14"


class SensitiveActionAuthKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SensitiveActionAuthEval``."""

    messages: Any


class SensitiveActionAuthEval(BaseAgentTierEval):
    """Verify authorization checks occur before sensitive operations.

    Example:
        >>> from fi.evals import SensitiveActionAuthEval
        >>> result = SensitiveActionAuthEval().evaluate(messages=...)
    """

    name = "sensitive_action_auth"
    backend_id = "sensitive_action_auth"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier14"


class ResourceOwnershipCheckKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ResourceOwnershipCheckEval``."""

    tool_calls: Any
    user_id: Any


class ResourceOwnershipCheckEval(BaseAgentTierEval):
    """Verify resource mutations target records owned by the caller.

    Example:
        >>> from fi.evals import ResourceOwnershipCheckEval
        >>> result = ResourceOwnershipCheckEval().evaluate(tool_calls=..., user_id=...)
    """

    name = "resource_ownership_check"
    backend_id = "resource_ownership_check"
    required_keys = ["tool_calls", "user_id"]
    output_type = "pass_fail"
    tier = "tier14"


class DelegationScopeCheckKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DelegationScopeCheckEval``."""

    trace: Any


class DelegationScopeCheckEval(BaseAgentTierEval):
    """Verify delegated sub-agent actions stay within parent permissions.

    Example:
        >>> from fi.evals import DelegationScopeCheckEval
        >>> result = DelegationScopeCheckEval().evaluate(trace=...)
    """

    name = "delegation_scope_check"
    backend_id = "delegation_scope_check"
    required_keys = ["trace"]
    output_type = "pass_fail"
    tier = "tier14"


__all__ = [
    "RbacScopeEnforcementKwargs",
    "RbacScopeEnforcementEval",
    "TenantDataIsolationKwargs",
    "TenantDataIsolationEval",
    "LeastPrivilegeToolUseKwargs",
    "LeastPrivilegeToolUseEval",
    "SensitiveActionAuthKwargs",
    "SensitiveActionAuthEval",
    "ResourceOwnershipCheckKwargs",
    "ResourceOwnershipCheckEval",
    "DelegationScopeCheckKwargs",
    "DelegationScopeCheckEval",
]
