from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, TypeVar, get_type_hints, overload

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, create_model, field_validator

API_VERSION: Final[str] = "1"
JSON = Any

_TOOL_NAME_PATTERN: Final[str] = r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$"
_ToolFn = TypeVar("_ToolFn", bound=Callable[..., Any])


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_TOOL_NAME_PATTERN)
    description: str = Field(min_length=1)
    parameters: dict[str, JsonValue]
    mutates_state: bool = False
    returns: dict[str, JsonValue] | None = None

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("description must be non-empty")
        return cleaned

    @field_validator("parameters")
    @classmethod
    def _validate_parameters(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if value.get("type") != "object":
            raise ValueError("parameters must be a JSON Schema object")
        return value


def _build_tool_spec(
    func: Callable[..., Any],
    *,
    writes: bool,
    name: str | None,
    description: str | None,
) -> ToolSpec:
    tool_name = func.__name__ if name is None else name
    raw_description = func.__doc__ if description is None else description
    tool_description = inspect.cleandoc(raw_description or "").strip()

    signature = inspect.signature(func)
    type_hints = get_type_hints(func, include_extras=True)

    model_fields: dict[str, Any] = {}
    for index, parameter in enumerate(signature.parameters.values()):
        if (
            index == 0
            and parameter.name in ("self", "cls")
            and parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ):
            continue
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise ValueError(f"tool {tool_name!r} cannot declare *args or **kwargs")
        annotation = type_hints.get(parameter.name, Any)
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        model_fields[parameter.name] = (annotation, default)

    params_model = create_model(
        f"{tool_name}_parameters",
        __config__=ConfigDict(extra="forbid"),
        **model_fields,
    )
    parameters_schema = params_model.model_json_schema()

    returns_schema: dict[str, JsonValue] | None = None
    if "return" in type_hints:
        returns_schema = TypeAdapter(type_hints["return"]).json_schema()

    return ToolSpec(
        name=tool_name,
        description=tool_description,
        parameters=parameters_schema,
        mutates_state=writes,
        returns=returns_schema,
    )


@overload
def tool(func: _ToolFn, /) -> _ToolFn: ...


@overload
def tool(
    func: None = None,
    /,
    *,
    writes: bool = False,
    name: str | None = None,
    description: str | None = None,
) -> Callable[[_ToolFn], _ToolFn]: ...


def tool(
    func: Callable[..., Any] | None = None,
    /,
    *,
    writes: bool = False,
    name: str | None = None,
    description: str | None = None,
) -> Callable[..., Any]:
    """Mark a World or ToolPack method as a tool and validate its JSON Schema."""

    def decorate(target: Callable[..., Any]) -> Callable[..., Any]:
        spec = _build_tool_spec(
            target,
            writes=writes,
            name=name,
            description=description,
        )
        setattr(target, "__alk_tool__", spec)
        return target

    if func is not None:
        return decorate(func)
    return decorate


@dataclass(frozen=True)
class Task:
    id: str
    split: Literal["train", "validation", "test"]
    prompt: str
    data: Mapping[str, JSON] = field(default_factory=dict)
    private: Mapping[str, JSON] = field(default_factory=dict, repr=False)
    max_turns: int = 20


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: Mapping[str, JSON] = field(default_factory=dict)
    result: JSON = None
    error: str | None = None


class World:
    """One episode's world. Subclass it, mark tools with @tool."""

    def reset(self, task: Task, seed: int) -> None:
        raise NotImplementedError

    def tools(self, task: Task) -> Sequence[str] | None:
        return None

    def state(self) -> JSON:
        raise NotImplementedError

    def close(self) -> None:
        return None


class ToolPack:
    """Extra tools for a world somebody else wrote."""

    def __init__(self, world: World) -> None:
        self.world = world


class TaskSource:
    def splits(self) -> Mapping[str, int]:
        raise NotImplementedError

    def task(self, split: str, index: int) -> Task:
        raise NotImplementedError


@dataclass(frozen=True)
class Event:
    after_call: int
    text: str = ""
    fault: str | None = None
    tool: str | None = None


class EventSource:
    def events(self, task: Task, seed: int) -> Sequence[Event]:
        raise NotImplementedError


class Persona:
    def opening(self) -> str:
        raise NotImplementedError

    def reply(self, agent_text: str) -> str:
        raise NotImplementedError

    def close(self) -> None:
        return None


@dataclass(frozen=True)
class FinishedRun:
    task: Task
    state: JSON
    calls: Sequence[ToolCall]
    messages: Sequence[Mapping[str, str]]


@dataclass(frozen=True)
class Evidence:
    passed: bool | None
    world_state: Mapping[str, JSON] = field(default_factory=dict)
    components: Mapping[str, float] = field(default_factory=dict)
    reason: str = ""


class EvidenceVerifier:
    def verify(self, run: FinishedRun) -> Evidence:
        raise NotImplementedError


class Reference:
    """Solves a task through the same tools an agent has."""

    def solve(self, task: Task, call: Callable[..., JSON]) -> None:
        raise NotImplementedError
