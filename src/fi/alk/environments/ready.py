"""Seal the ready environments a release ships, one archive each, with the list naming them.

    python -m fi.alk.environments.ready --out DIR --postgres-dsn DSN [--jobs N] [--world NAME ...]
    python -m fi.alk.environments.ready --write-splits [--world NAME ...]

The ready environments are the vertical environments of this package's README; the MCP
capabilities and the `appointment_booking` reference are not customer-facing. Each world is built
and sealed as its own `build` would, with the suite proved on PostgreSQL, then packed as
`ready-environment-<name>.tar.gz` holding `environment/` and `suite/`. `ready-environments.json` lists each
archive with its SHA-256 and both release digests. A world that cannot be sealed is held back: the list
names it under `held_back` with the reason, and the other worlds still ship. The release workflow attaches all of them to a
GitHub release, and the platform registers what the list names on every deploy.

Worlds are sealed `--jobs` at a time (`ALK_READY_JOBS`; default the smaller of 4 and the CPU count),
each in its own process: a seal proves its suite in its own databases (`alk_proof_<random>`), roles
and temporary folders and writes only its own archive, so seals share nothing but the server. The
list is the same whatever the number and order they finish in. A line on stderr says when each world
starts and how long it took.

Each ready suite commits its canonical train/test assignments in `suite/splits.json`;
sealing validates that source ledger, so a release never moves a split. `--write-splits`
updates the ledger after scenarios are added or removed. Release sealing still proves
every scenario before publishing.

Archives are reproducible: the same source seals to the same digests and packs to the same bytes,
so a world that did not change between releases is not registered again.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import importlib
import io
import json
import os
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from fi.alk.environments.designed import build_environment, build_suite
from fi.alk.harness.releases import ReleaseError

SCHEMA = "futureagi.ready-environments.v1"
MANIFEST = "ready-environments.json"
READY_ENVIRONMENTS = (
    "automotive_services",
    "banking",
    "clinic_scheduling",
    "education_administration",
    "finance_operations",
    "hospitality",
    "hr",
    "insurance",
    "internal_it",
    "internal_knowledge",
    "logistics_delivery",
    "procurement",
    "property_management",
    "retail",
    "saas_subscriptions",
    "sales_intake",
    "service_scheduling",
    "taskly_site",
    "telecommunications",
    "travel_aviation",
    "utilities",
)
# The platform refuses the whole list when one archive is past these, so a release fails here
# first. They mirror future-agi's simulate/services/ready_environments.py: keep them equal.
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 512 * 1024 * 1024
MAX_FILES = 20_000


def archive_name(world: str) -> str:
    return f"ready-environment-{world}.tar.gz"


def pack(sealed: Path) -> bytes:
    """`sealed/environment` and `sealed/suite` as a reproducible tar.gz: sorted regular files,
    no owners, times or modes beyond 0644. Refused past the platform's unpacked limits."""
    raw = io.BytesIO()
    count = total = 0
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for part in ("environment", "suite"):
            for path in sorted((sealed / part).rglob("*")):
                if path.is_symlink():
                    raise ReleaseError(
                        "ready_environment_invalid", f"{path} is a symlink"
                    )
                if not path.is_file():
                    continue
                content = path.read_bytes()
                count += 1
                total += len(content)
                if count > MAX_FILES or total > MAX_UNPACKED_BYTES:
                    raise ReleaseError(
                        "ready_environment_too_large",
                        f"the archive unpacks to more than {MAX_FILES} files"
                        f" or {MAX_UNPACKED_BYTES} bytes",
                    )
                info = tarfile.TarInfo(path.relative_to(sealed).as_posix())
                info.size, info.mtime, info.mode = len(content), 0, 0o644
                tar.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue(), mtime=0)


def _source(world: str) -> Path:
    """The source folder of a ready world."""
    if world not in READY_ENVIRONMENTS:
        raise ReleaseError(
            "ready_environment_unknown", f"{world} is not a ready environment"
        )
    return Path(importlib.import_module(f"fi.alk.environments.{world}").__file__).parent


def write_splits(world: str) -> Path:
    """Write reviewed canonical assignments without running the release proofs."""
    here = _source(world)
    from fi.alk.environments.splits import write

    return write(here / "suite", f"{world}_base")


def seal(world: str, out: Path, *, postgres_dsn: str) -> dict[str, Any]:
    """Build and seal one ready world, write its archive into `out` and return its list entry."""
    here = _source(world)
    from fi.alk.environments.splits import SCHEMA as SPLIT_SCHEMA
    from fi.alk.environments.splits import check

    try:
        check(here / "suite", f"{world}_base")
    except (ValueError, TypeError, OSError) as exc:
        raise ReleaseError("ready_environment_splits_invalid", str(exc)) from exc
    with tempfile.TemporaryDirectory(prefix=f"ready-{world}-") as scratch:
        sealed = Path(scratch)
        environment = build_environment(here, sealed / "environment")
        suite = build_suite(
            here,
            sealed / "suite",
            sealed / "environment",
            postgres_dsn=postgres_dsn,
            trusted_source=True,
        )
        body = pack(sealed)
    if len(body) > MAX_ARCHIVE_BYTES:
        raise ReleaseError(
            "ready_environment_too_large",
            f"{world} packs to {len(body)} bytes, over {MAX_ARCHIVE_BYTES}",
        )
    name = archive_name(world)
    (out / name).write_bytes(body)
    return {
        "name": world,
        "archive": name,
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "environment": environment,
        "suite": suite,
        "split_schema": SPLIT_SCHEMA,
    }


# What one seal came to: its list entry, or the reason it is held back, and the seconds it took.
Outcome = tuple[dict[str, Any] | None, str | None, float]


def default_jobs() -> int:
    """`ALK_READY_JOBS`, else the smaller of 4 and the CPU count."""
    value = os.environ.get("ALK_READY_JOBS", "").strip()
    return int(value) if value else min(4, os.cpu_count() or 1)


def _log(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _took(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes}m{seconds:02d}s"


def _seal_one(world: str, out: Path, postgres_dsn: str) -> Outcome:
    """Seal one world; a `ReleaseError` holds it back, anything else aborts the release. Runs in
    a worker process, so it returns the reason rather than raising: a `ReleaseError` does not
    survive pickling."""
    _log(f"sealing {world}")
    started = time.monotonic()
    try:
        entry = seal(world, out, postgres_dsn=postgres_dsn)
    except ReleaseError as exc:
        return None, f"{exc.code}: {exc.detail}", time.monotonic() - started
    return entry, None, time.monotonic() - started


def _executor(jobs: int) -> concurrent.futures.Executor:
    """Seals are CPU bound (each proves a hundred scenarios in Python), so each runs in its own
    process. Spawned, not forked: a fork would copy the handler pool's threads and pipes."""
    import multiprocessing

    return concurrent.futures.ProcessPoolExecutor(
        max_workers=jobs, mp_context=multiprocessing.get_context("spawn")
    )


def _seal_all(
    worlds: tuple[str, ...], out: Path, *, postgres_dsn: str, jobs: int
) -> list[Outcome]:
    """Each world's outcome, in the order of `worlds`. As one sealed in sequence: a world that
    raises anything but a `ReleaseError` aborts the release; the worlds not started yet are
    cancelled, the ones running finish (dropping their databases) and the first such error, in the
    order of `worlds`, is raised."""
    if jobs < 1:
        raise ValueError("jobs must be at least 1")
    jobs = min(jobs, len(worlds)) or 1
    total, started = len(worlds), time.monotonic()
    outcomes: dict[str, Outcome] = {}

    def done(world: str, outcome: Outcome) -> None:
        outcomes[world] = outcome
        entry, reason, seconds = outcome
        where = f"in {_took(seconds)} ({len(outcomes)}/{total})"
        _log(
            f"sealed {world} {where}"
            if entry is not None
            else f"held back {world} {where}: {(reason or '').splitlines()[0]}"
        )

    _log(f"sealing {total} ready environments, {jobs} at a time")
    if jobs == 1:
        for world in worlds:
            done(world, _seal_one(world, out, postgres_dsn))
    else:
        failures: dict[str, BaseException] = {}
        with _executor(jobs) as pool:
            futures = {
                pool.submit(_seal_one, world, out, postgres_dsn): world
                for world in worlds
            }
            for future in concurrent.futures.as_completed(futures):
                world = futures[future]
                if future.cancelled():
                    continue
                try:
                    done(world, future.result())
                except BaseException as exc:  # noqa: BLE001 - re-raised below
                    failures[world] = exc
                    _log(f"failed {world}: {exc!r}; cancelling the worlds not started")
                    for other in futures:
                        other.cancel()
        if failures:
            raise failures[next(world for world in worlds if world in failures)]
    _log(
        f"sealed {sum(entry is not None for entry, _, _ in outcomes.values())} of {total}"
        f" ready environments in {_took(time.monotonic() - started)}"
    )
    return [outcomes[world] for world in worlds]


def publish(
    out: Path,
    *,
    postgres_dsn: str,
    version: str,
    revision: str,
    worlds: tuple[str, ...] = READY_ENVIRONMENTS,
    jobs: int = 1,
) -> dict[str, Any]:
    """Seal `worlds` into `out`, `jobs` at a time, and write the list; `out` must be empty or
    missing. The list names them in the order of `worlds` whatever order they finish in."""
    if not postgres_dsn:
        raise ReleaseError(
            "ready_environment_unproved",
            "a ready environment is proved on PostgreSQL: pass a DSN",
        )
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ReleaseError("ready_environment_invalid", f"{out} is not empty")
    # A world that cannot be sealed is held back from this release with its reason; the others
    # still ship. A release with nothing to ship fails.
    outcomes = _seal_all(worlds, out, postgres_dsn=postgres_dsn, jobs=jobs)
    environments = [entry for entry, _, _ in outcomes if entry is not None]
    held_back = {
        world: reason
        for world, (_, reason, _) in zip(worlds, outcomes)
        if reason is not None
    }
    if not environments:
        raise ReleaseError(
            "ready_environment_none",
            f"every ready world was held back: {json.dumps(held_back, sort_keys=True)}",
        )
    manifest = {
        "schema_version": SCHEMA,
        "alk_version": version,
        "alk_source_revision": revision,
        "environments": environments,
        "held_back": held_back,
    }
    (out / MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fi.alk.environments.ready")
    parser.add_argument("--out", type=Path, help="empty or missing directory")
    parser.add_argument(
        "--write-splits",
        action="store_true",
        help="write each world's sealed suite/splits.json back into its source, and nothing else",
    )
    parser.add_argument(
        "--postgres-dsn",
        default=os.environ.get("ALK_RELEASE_POSTGRES_DSN"),
        help="role that may create databases; every suite is proved on PostgreSQL",
    )
    parser.add_argument("--version", default="", help="the kit version these ship with")
    parser.add_argument(
        "--revision", default="", help="the kit commit these are built from"
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="worlds sealed at once, each in its own process (default: $ALK_READY_JOBS, else"
        " the smaller of 4 and the CPU count); 1 seals them one after another",
    )
    parser.add_argument(
        "--world",
        action="append",
        choices=READY_ENVIRONMENTS,
        help="seal only this world (repeatable); default: every ready world",
    )
    args = parser.parse_args(argv)
    worlds = tuple(args.world or READY_ENVIRONMENTS)
    if args.write_splits:
        try:
            for world in worlds:
                print(write_splits(world))
        except (ValueError, TypeError) as exc:
            print(json.dumps({"error": "suite_splits_invalid", "detail": str(exc)}), file=sys.stderr)
            return 1
        except ReleaseError as exc:
            print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
            return 1
        return 0
    if args.out is None:
        parser.error("--out is required")
    try:
        jobs = default_jobs() if args.jobs is None else args.jobs
    except ValueError:
        parser.error("ALK_READY_JOBS must be a whole number")
    if jobs < 1:
        parser.error("--jobs must be at least 1")
    try:
        manifest = publish(
            args.out,
            postgres_dsn=args.postgres_dsn or "",
            version=args.version,
            revision=args.revision,
            worlds=worlds,
            jobs=jobs,
        )
    except ReleaseError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 1
    for world, reason in manifest["held_back"].items():
        print(
            f"::warning::{world} is held back from this release: {reason}",
            file=sys.stderr,
        )
    print(json.dumps({world["name"]: world["sha256"] for world in manifest["environments"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
