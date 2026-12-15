"""OpenAPI and MCP tool parsers with cycle-safe ``$ref`` resolution."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import JsonValue

from ..releases import ToolDefinition
from ..source_model import SourceAction
from .models import strip_example_values

_OPENAPI_METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")
_VALID_JSON_SCHEMA_TYPES = frozenset(
    {"string", "integer", "number", "boolean", "array", "object", "null"}
)
_MAX_SCHEMA_DEPTH = 4
_MAX_SCHEMA_NODES = 500
_MAX_REF_HOPS = 16


def _canonical_tool_name(
    raw: str, used: set[str], *, allow_hyphen: bool = False
) -> str:
    pattern = r"[^A-Za-z0-9_-]+" if allow_hyphen else r"[^A-Za-z0-9_]+"
    cleaned = re.sub(pattern, "_", raw)
    if not allow_hyphen:
        cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip("_-")
    if not cleaned:
        cleaned = "tool"
    if not re.match(r"^[A-Za-z_]", cleaned):
        cleaned = f"t_{cleaned}"
    base = cleaned[:64]
    candidate = base
    suffix = 2
    while candidate in used:
        tag = f"_{suffix}"
        candidate = f"{base[: 64 - len(tag)]}{tag}"
        suffix += 1
    used.add(candidate)
    return candidate


def _resolve_ref(
    schema: Any,
    root: Mapping[str, Any],
    seen: frozenset[str] = frozenset(),
    budget: list[int] | None = None,
) -> tuple[dict[str, Any], frozenset[str]]:
    """Resolve local JSON Pointer ``$ref``s, returning ``(resolved, updated_seen)``.

    Caps hop chains at ``_MAX_REF_HOPS``, counts each resolution against ``budget``,
    breaks cycles deterministically with ``{"type": "object"}``, and preserves
    sibling ``description`` keys (OpenAPI 3.1 / JSON Schema 2020-12).
    """
    if not isinstance(schema, Mapping):
        return {"type": "string"}, seen

    current: Mapping[str, Any] = schema
    active_seen = seen
    outer_description: str | None = None
    remaining_hops = _MAX_REF_HOPS

    while isinstance(current, Mapping) and isinstance(current.get("$ref"), str):
        ref = current["$ref"]
        if (
            outer_description is None
            and isinstance(current.get("description"), str)
            and current["description"].strip()
        ):
            outer_description = current["description"].strip()

        if not ref.startswith("#/"):
            break
        if ref in active_seen or remaining_hops <= 0:
            fallback: dict[str, Any] = {"type": "object"}
            if outer_description is not None:
                fallback["description"] = outer_description
            return fallback, active_seen
        if budget is not None:
            if budget[0] <= 0:
                fallback = {"type": "object"}
                if outer_description is not None:
                    fallback["description"] = outer_description
                return fallback, active_seen
            budget[0] -= 1

        node: Any = root
        for segment in ref[2:].split("/"):
            segment = segment.replace("~1", "/").replace("~0", "~")
            if isinstance(node, Mapping) and segment in node:
                node = node[segment]
            else:
                node = None
                break
        active_seen = active_seen | {ref}
        remaining_hops -= 1
        if not isinstance(node, Mapping):
            fallback = {"type": "object"}
            if outer_description is not None:
                fallback["description"] = outer_description
            return fallback, active_seen
        current = node

    resolved = dict(current)
    if outer_description is not None:
        resolved["description"] = outer_description
    return resolved, active_seen


def _sanitize_json_schema(
    schema: Any,
    root: Mapping[str, Any],
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
    budget: list[int] | None = None,
) -> dict[str, JsonValue]:
    if budget is None:
        budget = [_MAX_SCHEMA_NODES]
    if budget[0] <= 0:
        return {"type": "object"}
    budget[0] -= 1
    if depth >= _MAX_SCHEMA_DEPTH:
        return {"type": "object"}

    resolved, active_seen = _resolve_ref(schema, root, seen, budget=budget)
    resolved_desc = (
        resolved["description"].strip()
        if isinstance(resolved.get("description"), str)
        and resolved["description"].strip()
        else None
    )

    # Collapse single/multi-branch combinators into a cycle-safe, depth- and node-bounded schema.
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = resolved.get(combinator)
        if isinstance(branches, list) and branches:
            if combinator == "allOf":
                merged_props: dict[str, JsonValue] = {}
                merged_req: list[str] = []
                for branch in branches:
                    if budget[0] <= 0:
                        break
                    sanitized = _sanitize_json_schema(
                        branch, root, active_seen, depth + 1, budget
                    )
                    if sanitized.get("type") == "object" and isinstance(
                        sanitized.get("properties"), dict
                    ):
                        merged_props.update(sanitized["properties"])
                        for req in sanitized.get("required") or []:
                            if isinstance(req, str) and req not in merged_req:
                                merged_req.append(req)
                if merged_props:
                    out_all: dict[str, JsonValue] = {
                        "type": "object",
                        "properties": merged_props,
                    }
                    if merged_req:
                        out_all["required"] = merged_req
                    if resolved_desc is not None:
                        out_all["description"] = resolved_desc
                    return out_all
                single = _sanitize_json_schema(
                    branches[0], root, active_seen, depth + 1, budget
                )
                if resolved_desc is not None and "description" not in single:
                    single["description"] = resolved_desc
                return single
            sanitized_branches: list[JsonValue] = []
            for branch in branches:
                if budget[0] <= 0:
                    break
                sanitized_branches.append(
                    _sanitize_json_schema(branch, root, active_seen, depth + 1, budget)
                )
            out_comb: dict[str, JsonValue] = {
                combinator: sanitized_branches or [{"type": "object"}]
            }
            if resolved_desc is not None:
                out_comb["description"] = resolved_desc
            return out_comb

    out: dict[str, Any] = {}
    schema_type = resolved.get("type")
    if isinstance(schema_type, str):
        if schema_type == "file":
            out["type"] = "string"
        elif schema_type in _VALID_JSON_SCHEMA_TYPES:
            out["type"] = schema_type
        else:
            out["type"] = "string"
    elif isinstance(schema_type, list):
        valid_types = [t for t in schema_type if t in _VALID_JSON_SCHEMA_TYPES]
        out["type"] = valid_types if valid_types else "string"
    elif "properties" in resolved:
        out["type"] = "object"
    elif "items" in resolved:
        out["type"] = "array"
    else:
        out["type"] = "string"

    if isinstance(resolved.get("description"), str) and resolved["description"].strip():
        out["description"] = resolved["description"].strip()
    if isinstance(resolved.get("enum"), list) and resolved["enum"]:
        out["enum"] = resolved["enum"]

    if out.get("type") == "object" or "properties" in resolved:
        raw_props = resolved.get("properties")
        out["type"] = "object"
        if isinstance(raw_props, Mapping):
            props: dict[str, JsonValue] = {}
            for prop_name, prop_schema in raw_props.items():
                if budget[0] <= 0:
                    break
                props[str(prop_name)] = _sanitize_json_schema(
                    prop_schema, root, active_seen, depth + 1, budget
                )
            out["properties"] = props
            raw_req = resolved.get("required")
            if isinstance(raw_req, list):
                req = [str(item) for item in raw_req if str(item) in props]
                if req:
                    out["required"] = req
        addl = resolved.get("additionalProperties")
        if isinstance(addl, bool):
            out["additionalProperties"] = addl
        elif isinstance(addl, Mapping) and budget[0] > 0:
            out["additionalProperties"] = _sanitize_json_schema(
                addl, root, active_seen, depth + 1, budget
            )
    elif out.get("type") == "array":
        out["items"] = _sanitize_json_schema(
            resolved.get("items"), root, active_seen, depth + 1, budget
        )

    return out


def parse_openapi_tools(
    spec: Mapping[str, Any],
) -> tuple[list[ToolDefinition], list[SourceAction]]:
    """Extract canonical ``ToolDefinition`` and ``SourceAction`` lists from OpenAPI/Swagger."""
    paths = spec.get("paths")
    if not isinstance(paths, Mapping):
        return [], []

    tools: list[ToolDefinition] = []
    actions: list[SourceAction] = []
    used_names: set[str] = set()

    for path in sorted(paths):
        path_item = paths[path]
        if not isinstance(path_item, Mapping):
            continue
        shared_params = (
            path_item.get("parameters")
            if isinstance(path_item.get("parameters"), list)
            else []
        )
        methods_upper = {str(k).upper(): v for k, v in path_item.items()}
        for method in _OPENAPI_METHODS:
            operation = methods_upper.get(method)
            if not isinstance(operation, Mapping):
                continue

            label = f"{method} {path}"
            slug_source = f"{method.lower()}_{re.sub(r'[{}]', '', path).lower()}"
            name = _canonical_tool_name(slug_source, used_names, allow_hyphen=False)
            description = (
                str(
                    operation.get("summary") or operation.get("description") or ""
                ).strip()
                or label
            )

            properties: dict[str, JsonValue] = {}
            required: list[str] = []
            op_budget = [_MAX_SCHEMA_NODES]

            op_params = (
                operation.get("parameters")
                if isinstance(operation.get("parameters"), list)
                else []
            )
            for raw_param in [*shared_params, *op_params]:
                param, param_seen = _resolve_ref(raw_param, spec, budget=op_budget)
                param_in = str(param.get("in") or "")
                param_name = str(param.get("name") or "").strip()
                if not param_name:
                    continue
                if param_in == "body" and isinstance(param.get("schema"), Mapping):
                    body_schema = _sanitize_json_schema(
                        param["schema"], spec, param_seen, 0, op_budget
                    )
                    if body_schema.get("type") == "object" and isinstance(
                        body_schema.get("properties"), dict
                    ):
                        for b_key, b_val in body_schema["properties"].items():
                            properties[b_key] = b_val
                        for b_req in body_schema.get("required") or []:
                            if isinstance(b_req, str) and b_req not in required:
                                required.append(b_req)
                    else:
                        properties[param_name] = body_schema
                        if param.get("required") and param_name not in required:
                            required.append(param_name)
                    continue

                param_schema = _sanitize_json_schema(
                    param.get("schema") or {"type": param.get("type", "string")},
                    spec,
                    param_seen,
                    0,
                    op_budget,
                )
                if (
                    isinstance(param.get("description"), str)
                    and param["description"].strip()
                    and "description" not in param_schema
                ):
                    param_schema["description"] = param["description"].strip()
                properties[param_name] = param_schema
                if (
                    param.get("required") or param_in == "path"
                ) and param_name not in required:
                    required.append(param_name)

            request_body = operation.get("requestBody")
            if isinstance(request_body, Mapping):
                body, body_seen = _resolve_ref(request_body, spec, budget=op_budget)
                content = body.get("content")
                if isinstance(content, Mapping):
                    media = content.get("application/json")
                    if not isinstance(media, Mapping):
                        media = next(
                            (v for v in content.values() if isinstance(v, Mapping)),
                            None,
                        )
                    if isinstance(media, Mapping) and isinstance(
                        media.get("schema"), Mapping
                    ):
                        body_schema = _sanitize_json_schema(
                            media["schema"], spec, body_seen, 0, op_budget
                        )
                        if body_schema.get("type") == "object" and isinstance(
                            body_schema.get("properties"), dict
                        ):
                            for b_key, b_val in body_schema["properties"].items():
                                properties[b_key] = b_val
                            for b_req in body_schema.get("required") or []:
                                if isinstance(b_req, str) and b_req not in required:
                                    required.append(b_req)
                        else:
                            properties["body"] = body_schema
                            if body.get("required") and "body" not in required:
                                required.append("body")

            parameters: dict[str, JsonValue] = {
                "type": "object",
                "properties": properties,
            }
            if required:
                parameters["required"] = required

            cleaned_parameters = strip_example_values(parameters)
            mutates = method != "GET"
            tool_def = ToolDefinition(
                name=name,
                description=description,
                parameters=cleaned_parameters,
                mutates_state=mutates,
            )
            tools.append(tool_def)
            actions.append(
                SourceAction(
                    name=tool_def.name,
                    input_schema=dict(tool_def.parameters),
                    implementation_kind="openapi",
                    implementation_ref=label,
                    effect="mutating" if mutates else "read_only",
                )
            )
    return tools, actions


def parse_mcp_tools(
    tools_payload: Sequence[Mapping[str, Any]],
) -> tuple[list[ToolDefinition], list[SourceAction]]:
    """Extract canonical ``ToolDefinition`` and ``SourceAction`` lists from MCP ``tools/list``."""
    tools: list[ToolDefinition] = []
    actions: list[SourceAction] = []
    used_names: set[str] = set()
    for entry in tools_payload:
        if not isinstance(entry, Mapping):
            continue
        raw_name = str(entry.get("name") or "").strip()
        if not raw_name:
            continue
        name = _canonical_tool_name(raw_name, used_names, allow_hyphen=True)
        description = str(entry.get("description") or "").strip() or raw_name
        raw_schema = entry.get("inputSchema") or entry.get("input_schema")
        if isinstance(raw_schema, Mapping):
            # Pass raw_schema as root so local #/$defs/... pointers resolve cleanly.
            parameters = _sanitize_json_schema(raw_schema, raw_schema)
            if parameters.get("type") != "object":
                parameters = {
                    "type": "object",
                    "properties": {"input": parameters},
                }
        else:
            parameters = {"type": "object", "properties": {}}

        annotations = entry.get("annotations")
        read_only = (
            bool(annotations.get("readOnlyHint"))
            if isinstance(annotations, Mapping)
            and annotations.get("readOnlyHint") is not None
            else False
        )
        cleaned_parameters = strip_example_values(parameters)
        mutates = not read_only
        tool_def = ToolDefinition(
            name=name,
            description=description,
            parameters=cleaned_parameters,
            mutates_state=mutates,
        )
        tools.append(tool_def)
        actions.append(
            SourceAction(
                name=tool_def.name,
                input_schema=dict(tool_def.parameters),
                implementation_kind="mcp",
                implementation_ref=raw_name,
                effect="mutating" if mutates else "read_only",
            )
        )
    return tools, actions


def merge_discovered_tools(
    *groups: tuple[Sequence[ToolDefinition], Sequence[SourceAction]],
) -> tuple[list[ToolDefinition], list[SourceAction]]:
    """Combine tools and actions across sources, deterministically namespacing collisions."""
    merged_tools: list[ToolDefinition] = []
    merged_actions: list[SourceAction] = []
    used: set[str] = set()
    for tool_group, action_group in groups:
        actions_by_name = {action.name: action for action in action_group}
        for tool in tool_group:
            action = actions_by_name.get(tool.name)
            source_kind = (
                action.implementation_kind if action is not None else "discovered"
            )
            if tool.name not in used:
                used.add(tool.name)
                merged_tools.append(tool)
                if action is not None:
                    merged_actions.append(action)
                else:
                    merged_actions.append(
                        SourceAction(
                            name=tool.name,
                            input_schema=dict(tool.parameters),
                            implementation_kind=source_kind,
                            implementation_ref=tool.name,
                            effect="mutating" if tool.mutates_state else "read_only",
                        )
                    )
                continue
            namespaced = _canonical_tool_name(
                f"{source_kind}_{tool.name}", used, allow_hyphen=True
            )
            merged_tools.append(tool.model_copy(update={"name": namespaced}))
            if action is not None:
                merged_actions.append(action.model_copy(update={"name": namespaced}))
            else:
                merged_actions.append(
                    SourceAction(
                        name=namespaced,
                        input_schema=dict(tool.parameters),
                        implementation_kind=source_kind,
                        implementation_ref=tool.name,
                        effect="mutating" if tool.mutates_state else "read_only",
                    )
                )
    return merged_tools, merged_actions
