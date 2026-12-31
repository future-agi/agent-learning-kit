"""Run scenario code in a disposable interpreter against its assigned world."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import inspect
import json
import os
import random
import sys
from pathlib import Path
from typing import Any


def tuples(value: Any) -> Any:
    return tuple(tuples(item) for item in value) if isinstance(value, list) else value


async def main() -> None:
    from .checks import (
        VoiceRefNormalizedWorld,
        check_namespace,
        normalize_voice_ref_value,
    )
    from .isolated_process import CHANNEL_FD_ENV
    from .world.errors import (
        WorldError,
        WorldQueryRejected,
        WorldReadOnly,
        WorldReservedName,
        WorldStateTooLarge,
        WorldUnavailable,
        WorldUsageError,
    )
    from .check_evidence import check_calls
    from .world.handler_child import _World, decode, encode, guarded_builtins
    from .world.runtime import Call
    from .world.workspace_channel import WorkspaceClient
    from .world_door import EvidenceUnavailable

    payload = json.load(sys.stdin)
    state = payload["world"]
    rng = random.Random()
    rng.setstate(tuples(state["rng"]))
    http_client = None
    try:
        if state.get("kind") == "native_observation":
            from .world.observation import ObservationWorld
            world = ObservationWorld(
                state["world_index"], rng, state.get("endpoints", {}),
                observations=state.get("observations", {}),
                observation_state=state.get("observation_state"),
            )
            http_client = world
            http_client._restore_private_http_state(payload.get("private_http", {}))
            handle = world.read_only() if state["read_only"] else world
        else:
            channel = WorkspaceClient(int(os.environ[CHANNEL_FD_ENV]))

            class PhaseWorld(_World):
                def _ask(self, method, *args, **kwargs):
                    reply = channel.request(
                        "world", method=method, args=encode(args), kwargs=encode(kwargs)
                    )
                    value = decode(reply["reply"])
                    return Call(**value) if method == "call" else value

            handle = PhaseWorld({"capabilities": state["capabilities"]})
            handle.world_index = state["world_index"]
            handle.rng = rng

        # The same names a check is given while authoring (`same_id`), so a proved check runs the same here.
        allowed_imports = (
            () if payload["entry"] == "check" else ("fi.alk.harness.world.errors",)
        )
        namespace: dict[str, Any] = {
            **check_namespace(),
            "__builtins__": guarded_builtins(allowed=allowed_imports),
        }
        exec(compile(payload["source"], "<scenario-phase>", "exec"), namespace)  # noqa: S102 - isolated scenario execution
        voice_refs = tuple(payload.get("voice_refs") or ())
        check_handle: Any = (
            VoiceRefNormalizedWorld(handle, voice_refs) if voice_refs else handle
        )
        with ExitStack() as stack:
            args: list[Any] = [check_handle]
            if "calls" in payload:
                calls = tuple(Call(**call) for call in payload["calls"])
                if voice_refs:
                    calls = normalize_voice_ref_value(calls, voice_refs)
                args.append(stack.enter_context(check_calls(calls)))
            if "reference" in payload:
                args.append(payload["reference"])
            value = namespace[payload["entry"]](*args)
            if inspect.isawaitable(value):
                value = await value
        valid_verdict = value is None or isinstance(value, (bool, str))
        result = {
            "value": value if valid_verdict else None,
            "invalid_verdict": not valid_verdict,
            "rng": rng.getstate(),
        }
    except BaseException as exc:  # noqa: BLE001 - scenario exit must become a reported phase fault
        result = {
            "error": type(exc).__name__,
            "evidence_unavailable": isinstance(exc, EvidenceUnavailable),
            "world_error": next(
                (
                    kind.__name__
                    for kind in (
                        EvidenceUnavailable,
                        WorldUnavailable,
                        WorldStateTooLarge,
                        WorldReadOnly,
                        WorldReservedName,
                        WorldQueryRejected,
                        WorldUsageError,
                        WorldError,
                    )
                    if isinstance(exc, kind)
                ),
                None,
            ),
            "rng": rng.getstate(),
        }
    if http_client is not None:
        if isinstance(result.get("value"), str):
            result["value"] = http_client._redact_http_text(result["value"])
        try:
            result["private_http"] = http_client._private_http_state()
        except WorldUsageError:
            result = {
                "error": "WorldUsageError",
                "world_error": "WorldUsageError",
                "rng": rng.getstate(),
                "private_http": {},
            }
        result["http_events"] = http_client._drain_http_events()
    target = sys.argv[1]
    fd = int(target) if target.isdecimal() else os.open(
        Path(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    with os.fdopen(fd, "w") as stream:
        json.dump(result, stream)


if __name__ == "__main__":
    asyncio.run(main())
