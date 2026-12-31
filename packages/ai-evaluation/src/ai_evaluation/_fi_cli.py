"""Retirement notice for the ``fi`` command that ``ai-evaluation<=1.1.0`` installed.

Those releases declared ``fi = fi.cli.main:main`` but did not ship ``fi/cli/output``, so every
``fi`` call crashed with ``ModuleNotFoundError``. Upgrading to this release replaces that broken
script with this one, which explains the migration instead of crashing.

Standard library only: an in-place upgrade from ``ai-evaluation<=1.1.0`` deletes the ``fi/`` files
it shared with ``agent-learning-kit``, so this module must not import ``fi``, typer or rich.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from ai_evaluation import MIGRATION_COMMAND

# A help flag anywhere (`fi run --help`) or a version/help request as the first argument
# prints the notice and exits 0. Everything else is a real command and exits 1.
HELP_ARGS = frozenset({"-h", "--help"})
FIRST_ARG_INFO = frozenset({"-v", "--version", "help"})

NOTICE = (
    "fi: this command came from the retired 'ai-evaluation' package and no longer runs "
    "evaluations.\n"
    "'ai-evaluation' has merged into 'agent-learning-kit'. To migrate, run:\n"
    f"  {MIGRATION_COMMAND}\n"
    "and 'pip install --force-reinstall --no-deps futureagi' if futureagi is installed.\n"
    "Afterwards the evaluation CLI runs as 'python -m fi.cli.main' and the Python API as\n"
    "'from fi.evals import Evaluator'.\n"
    "Looking for the Future AGI platform CLI, which is also called 'fi'? Uninstalling "
    "ai-evaluation removes this script so that one is found on your PATH."
)


def main(argv: Sequence[str] | None = None) -> int:
    """Print the retirement notice.

    Returns 0 for no arguments or a help/version request. Returns 1 for any other command, so
    scripts and CI gates that still call ``fi run ...`` fail instead of passing silently.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    info_only = not args or args[0] in FIRST_ARG_INFO or any(arg in HELP_ARGS for arg in args)
    print(NOTICE, file=sys.stdout if info_only else sys.stderr)
    return 0 if info_only else 1


if __name__ == "__main__":  # pragma: no cover - exercised through the console script
    raise SystemExit(main())
