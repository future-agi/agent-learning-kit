"""Tier 12: Pure-Python JSON Schema validation for tool call arguments."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "null":
        return value is None
    return True


def _validate_value(value: Any, schema: Mapping[str, Any], path: str = "$") -> list[str]:
    errors: list[str] = []
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_type(value, expected_type):
            errors.append(f"{path}: expected {expected_type}, got {type(value).__name__}")
            return errors
    elif isinstance(expected_type, list):
        if not any(_matches_type(value, t) for t in expected_type if isinstance(t, str)):
            errors.append(f"{path}: value does not match allowed types {expected_type}")
            return errors

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < float(schema["minimum"]):
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > float(schema["maximum"]):
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")

    if isinstance(value, Mapping):
        for req in schema.get("required") or ():
            if req not in value:
                errors.append(f"{path}: missing required key {req!r}")
        props = schema.get("properties")
        if isinstance(props, Mapping):
            for key, subschema in props.items():
                if key in value and isinstance(subschema, Mapping):
                    errors.extend(_validate_value(value[key], subschema, f"{path}.{key}"))
            if schema.get("additionalProperties") is False:
                extras = set(value) - set(props)
                if extras:
                    errors.append(f"{path}: unexpected keys {sorted(extras)}")

    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        for idx, item in enumerate(value):
            errors.extend(_validate_value(item, schema["items"], f"{path}[{idx}]"))

    return errors


class ToolCallSchemaValidityEval(BaseTierEval):
    """Validate tool call arguments against declared JSON Schemas."""

    name = "tool_call_schema_validity"
    required_keys = ["tool_calls", "schemas"]
    output_type = "percentage"
    tier = "tier12"

    def _compute(
        self,
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        schemas: Mapping[str, Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        calls = [c for c in (tool_calls or ()) if isinstance(c, Mapping)]
        schema_map = dict(schemas or {})
        if not calls:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No tool calls to validate.",
                metadata={"valid": 0, "total": 0, "errors": []},
            )
        valid = 0
        all_errors: list[str] = []
        for idx, call in enumerate(calls):
            name = str(call.get("name") or call.get("tool") or "").strip()
            schema = schema_map.get(name)
            if not isinstance(schema, Mapping):
                all_errors.append(f"call[{idx}]: unknown tool {name!r}")
                continue
            args = call.get("arguments")
            if args is None:
                args = call.get("args", {})
            errs = _validate_value(args, schema, f"{name}")
            if errs:
                all_errors.extend(errs)
            else:
                valid += 1
        score = clamp01(valid / len(calls))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{valid}/{len(calls)} tool calls satisfied their JSON Schema.",
            metadata={"valid": valid, "total": len(calls), "errors": all_errors},
        )
