"""Live proofs made while scenarios are still being written, and the rule for keeping one.

Off unless `ALK_OVERLAP_LIVE_PROOF=1`. The early review already holds the real stack up while writers work. With the
switch on it provisions spare instances beside the one it reads, and saved cases are proved on those. A writer never
waits: nothing here is called from a submit, saved folders are found by listing them.

A result is kept only with a stamp of everything it was proved on: the runtime the stack was sealed from, the case's
own folder, the sub-goals it names, the actors file, and what made the proof. A live pass proves every case whose
stamp is not the one its inputs give now, so a case proved before the world, the runtime or the case changed is
proved again, and every case ends with a proof from the final state.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import shutil
import threading
import uuid
from collections.abc import Awaitable, Mapping
from pathlib import Path
from typing import Any

from . import live_proof
from .actors import ACTORS_FILE
from .catalogue import CATALOGUE
from .job import actors_on, current_actors_switch

SWITCH_ENV = "ALK_OVERLAP_LIVE_PROOF"
LANES_ENV = "ALK_OVERLAP_LIVE_PROOF_LANES"
# Each kept result with its stamp, one line per proof, the latest line for a case winning. Named like the live proofs
# file, so it is never an input a case is proved on.
KEPT = ".futureagi-overlap-proofs.jsonl"
# Set on a result proved on a spare instance while the suite was still being written.
DURING_WRITING = "proved_during_writing"
POLL_SECONDS = 5.0
# Proofs made by another process are never kept: its kit and prover may differ.
_PROCESS = uuid.uuid4().hex


def enabled() -> bool:
    return os.environ.get(SWITCH_ENV) == "1"


def off_line(why: str) -> None:
    print(f"overlap live proof: off for this build: {why}", flush=True)


def lanes() -> int:
    """Spare instances proving while writers work: 1 unless set, 0 when set to 0 or less, and with the review's own
    never more than a live pass may use (`ALK_VALIDATION_INSTANCES`), so none where that is 1."""
    raw = str(os.environ.get(LANES_ENV) or "").strip()
    if not raw:
        asked = 1
    else:
        try:
            asked = int(raw)
        except ValueError:
            asked = 1
    if asked <= 0:
        return 0
    return min(asked, live_proof.prove_concurrency() - 1)


def spare_lanes(manifest: Any) -> int:
    """Spare instances the early review provisions: none, saying why, where no proof made on one could be reused. An
    agent with declared workers seals every scenario's worker limits into its runtime, so the runtime a case is
    proved on while the suite is written is never the one it ends on."""
    from .call_runner import WORKER_LIMITS_FILE

    if any(one["path"] == WORKER_LIMITS_FILE for one in manifest.model_dump(mode="json").get("files") or []):
        off_line("the agent declares workers, so its sealed runtime changes with every case written")
        return 0
    count = lanes()
    if not count:
        why = (
            "validation is held to one runtime instance"
            if live_proof.prove_concurrency() <= 1
            else f"{LANES_ENV} is set to 0 or less"
        )
        off_line(why)
    return count


def runtime_key(manifest: Any) -> str:
    """The sealed runtime a stack runs, less what differs only by the cases written so far: the scenario folders and
    the sub-goal catalogue, which each stamp covers case by case."""
    core = manifest.model_dump(mode="json")
    core.pop("digest", None)
    core["files"] = [
        one for one in core.get("files") or [] if one["path"] != CATALOGUE and not one["path"].startswith("scenarios/")
    ]
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode("utf-8")).hexdigest()


def stamps(root: Path, runtime: str) -> dict[str, str]:
    """For each case under `root`, the digest of everything its live proof is made from."""
    from .authoring_runtime_validation import _harness_version, proof_inputs

    inputs = proof_inputs(root)
    actors = Path(root) / ACTORS_FILE
    shared = {
        "runtime": runtime,
        "shared": inputs["shared"],
        "actors_file": hashlib.sha256(actors.read_bytes()).hexdigest() if actors.is_file() else None,
        "kit_version": _harness_version(),
        "actors": actors_on(current_actors_switch()),
        "process": _PROCESS,
    }
    return {
        key: hashlib.sha256(
            json.dumps(
                {**shared, "case": digest, "goals": {name: inputs["goals"].get(name) for name in inputs["uses"][key]}},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        for key, digest in inputs["cases"].items()
    }


def has_kept(authoring: Path) -> bool:
    """Whether overlap proving kept at least one clean proof for this build."""
    return bool(_kept(authoring))


def _kept(authoring: Path) -> dict[str, Any]:
    """Each case's latest kept `{stamp, result}`; a line that cannot be read is skipped, so its case is proved."""
    kept: dict[str, Any] = {}
    try:
        lines = (Path(authoring) / KEPT).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return kept
    for line in lines:
        try:
            one = json.loads(line)
            kept[one["key"]] = one
        except (ValueError, KeyError, TypeError):
            continue
    return kept


def keep(authoring: Path, wanted: Mapping[str, str], results: Mapping[str, Any]) -> None:
    """Keep each clean pass with the stamp its case had when it was proved, one appended line per case. A result
    that failed, was refused, assumed a step or errored is never kept, so its case is proved again."""
    lines = [
        json.dumps({"key": key, "stamp": wanted[key], "result": result}) + "\n"
        for key, result in results.items()
        if key in wanted and _clean(result)
    ]
    if lines:
        with (Path(authoring) / KEPT).open("a", encoding="utf-8") as handle:
            handle.write("".join(lines))


def unproven(authoring: Path, wanted: Mapping[str, str]) -> tuple[set[str], set[str]]:
    """The cases this live pass must prove, and the results to drop first. A case is left out only when the result
    kept for it carries the stamp its inputs give now; that result is laid into the live proofs file."""
    kept = _kept(authoring)
    current = {key: kept[key]["result"] for key, stamp in wanted.items() if (kept.get(key) or {}).get("stamp") == stamp}
    live_proof.write_live(authoring, current)
    recorded = {*live_proof.load_live(authoring), *live_proof.load_unplayed(authoring)}
    print(f"overlap live proof: {len(current)} of {len(wanted)} cases keep a proof made on these inputs", flush=True)
    return set(wanted) - set(current), recorded - set(current)


def _unsafe(spare: list, work: Path) -> str | None:
    """Why this build proves nothing beside its review, or None. Proofs need an instance the review does not read,
    proven isolated from it: an agent that holds a fixed port, or serves as its own world, gets one instance."""
    if not spare:
        return "one runtime instance was provisioned, and the review reads it"
    try:
        from .authoring_runtime_validation import _world_isolation_status
        from .certification import CheckStatus

        built = json.loads((Path(work) / "artifacts" / "build.json").read_text(encoding="utf-8"))
        isolated = _world_isolation_status(built) is CheckStatus.PASSED
    except Exception:  # noqa: BLE001 - a build record in any unexpected shape turns the proofs off, never the review
        return "the runtime's build record cannot be read"
    return None if isolated else "the runtime instances are not proven isolated from each other"


def _snapshot(output: Path, staging: Path, seen: dict[str, tuple[int, int]], limit: int) -> int:
    """Copy up to `limit` saved case folders not yet tried as they are now, and the catalogue, into `staging`, which
    holds only them: what is proved and stamped is this copy, never a folder a writer may still change. Returns how
    many it copied. A case is tried again only when its scenario document is saved again, so a pass over a large
    suite costs one stat per case; a change to another of its files is caught by its stamp in the live pass."""
    shutil.rmtree(staging / "scenarios", ignore_errors=True)
    (staging / "scenarios").mkdir()
    try:
        with os.scandir(Path(output) / "scenarios") as listed:
            names = sorted(one.name for one in listed)
    except OSError:
        names = []
    copied = 0
    for name in names:
        folder = Path(output) / "scenarios" / name
        try:
            saved = (folder / "scenario.json").stat()
        except OSError:
            continue
        mark = (saved.st_mtime_ns, saved.st_size)
        if seen.get(name) == mark:
            continue
        shutil.copytree(folder, staging / "scenarios" / name)
        seen[name] = mark
        copied += 1
        if copied >= limit:
            break
    if (Path(output) / CATALOGUE).is_file():
        shutil.copyfile(Path(output) / CATALOGUE, staging / CATALOGUE)
    return copied


def _clean(result: Mapping[str, Any]) -> bool:
    """The reference passed and every control was played without an error."""
    return live_proof.reference_passed(result) and not any("error" in one for one in result.get("controls") or [])


async def prove_beside(
    reviewing: Awaitable[Any],
    *,
    output: Path,
    staging: Path,
    spare: list,
    provider: Any,
    factory: Any,
    work: Path,
    contract: Any,
    runtime: str,
    seed: int,
) -> None:
    """Await `reviewing`; until it ends, prove saved cases on the `spare` instances and keep the passes. A proof that
    cannot be made is left to the live pass after writing, and nothing here fails or delays the review."""
    review = asyncio.ensure_future(reviewing)
    why = _unsafe(spare, work)
    if why is not None:
        off_line(why)
    seen: dict[str, tuple[int, int]] = {}
    # The stamps kept so far, read once: this loop is the only writer of the file while it runs.
    proved = {} if why else {key: one.get("stamp") for key, one in _kept(output).items()}
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=max(len(spare), 1) + 1, thread_name_prefix="overlap-proof")
    stop = threading.Event()

    async def prove_some() -> bool:
        """Prove up to one newly saved case per spare instance; False with nothing to do, or memory short."""
        if live_proof._short_of_memory() or not await loop.run_in_executor(
            pool, _snapshot, output, staging, seen, len(spare)
        ):
            return False
        wanted = await loop.run_in_executor(pool, stamps, staging, runtime)
        todo = {key for key, stamp in wanted.items() if proved.get(key) != stamp}
        if todo:
            results = await live_proof.prove_live(
                authoring=staging,
                contract=contract,
                runtime=spare[0],
                runtimes=spare,
                provider=provider,
                factory=factory,
                work=work,
                seed=seed,
                keys=todo,
                executor=pool,
                stop=stop,
            )
            clean = {key: {**one, DURING_WRITING: True} for key, one in results.items() if _clean(one)}
            keep(output, wanted, clean)
            proved.update({key: wanted[key] for key in clean if key in wanted})
        return True

    failures = 0
    try:
        while why is None and not review.done() and failures < 3:
            batch = asyncio.ensure_future(prove_some())
            await asyncio.wait({review, batch}, return_when=asyncio.FIRST_COMPLETED)
            if not batch.done():
                # The review ended first. Signal in-flight steps to stop and drain the pool before provider.close.
                stop.set()
                batch.cancel()
                break
            try:
                idle = not batch.result()
                failures = 0
            except Exception as exc:  # noqa: BLE001 - the live pass after writing proves whatever this did not
                failures += 1
                idle = True
                print(f"overlap live proof: a batch was not proved ({type(exc).__name__})", flush=True)
            if idle:
                await asyncio.wait({review}, timeout=POLL_SECONDS)
    finally:
        stop.set()
        await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)
    await review
