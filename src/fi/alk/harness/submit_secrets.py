"""Select declared credentials without exposing their values in diagnostics."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from fi.alk._mode import NEVER_UPLOADED_PREFIXES

from .secrets import runner_name_reserved


@dataclass(frozen=True)
class SecretPlan:
    values: dict[str, str] = field(repr=False)
    files: dict[str, Path] = field(repr=False)
    skipped: list[str]


def plan_secrets(source: Path, environ: Mapping[str, str]) -> SecretPlan:
    from .cli import _declared_connection_env_names

    values, files, skipped = {}, {}, []
    for name in _declared_connection_env_names(source, include_reserved=True):
        value = environ.get(name, '')
        if (
            name.startswith(NEVER_UPLOADED_PREFIXES)
            or name.upper().startswith("SIMULATOR_")
            or runner_name_reserved(name)
            or not value.strip()
        ):
            skipped.append(name)
            continue
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = source / path
        try:
            is_file = path.is_file()
        except OSError:
            is_file = False
        if is_file:
            files[name] = path
        else:
            values[name] = value
    return SecretPlan(values, files, skipped)


def describe(plan: SecretPlan) -> str:
    if not plan.values and not plan.files:
        return 'not uploaded: ' + ', '.join(sorted(plan.skipped)) if plan.skipped else 'No secrets uploaded.'
    message = 'uploading secrets: ' + (', '.join(sorted(plan.values)) or 'none')
    if plan.files:
        message += ' (files: ' + ', '.join(sorted(plan.files)) + ')'
    if plan.skipped:
        message += '; not uploaded: ' + ', '.join(sorted(plan.skipped))
    return message
