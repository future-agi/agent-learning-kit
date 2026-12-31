"""Shape of the release workflow: what runs when, in what order, with which secrets."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"
# PyPI's trusted publisher accepts uploads from this file name only.
RELEASE_WORKFLOW = WORKFLOWS / "publish-pypi.yml"
SDK_JOBS = {"sdk-check", "sdk-build", "sdk-publish"}

TEXT = RELEASE_WORKFLOW.read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(TEXT)
JOBS = WORKFLOW["jobs"]
# PyYAML reads the bare key `on` as the boolean True.
TRIGGERS = WORKFLOW.get("on", WORKFLOW.get(True))


def _needs(job: str) -> set[str]:
    needs = JOBS[job].get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def _transitive_needs(job: str) -> set[str]:
    dependencies = _needs(job)
    return dependencies | {
        ancestor
        for dependency in dependencies
        for ancestor in _transitive_needs(dependency)
    }


def _dump(job: str) -> str:
    return yaml.safe_dump(JOBS[job])


def _steps(job: str) -> list[dict]:
    return JOBS[job]["steps"]


def test_one_release_workflow():
    assert not (WORKFLOWS / "e2b-template.yml").exists()
    assert WORKFLOW["name"] == "Release"
    assert set(JOBS) == SDK_JOBS | {
        "validate",
        "release-pr",
        "template-publish",
        "deployment-bump",
        "ready-environments-check",
        "ready-environments-version",
        "ready-environments-publish",
        "ready-environments-pin",
    }


def test_triggers():
    assert TRIGGERS["push"]["branches"] == ["main"]
    assert "workflow_dispatch" in TRIGGERS
    paths = TRIGGERS["pull_request"]["paths"]
    for path in (
        ".github/workflows/publish-pypi.yml",
        "scripts/check_offline_quickstart.py",
        "scripts/e2b-template.py",
        "scripts/bump_deployment_values.py",
    ):
        assert path in paths


def test_sdk_jobs_run_on_push_only():
    assert JOBS["sdk-check"]["if"] == "github.event_name == 'push'"
    assert _needs("sdk-build") == {"validate", "sdk-check"}
    assert _needs("sdk-publish") == {"sdk-check", "sdk-build"}
    assert JOBS["sdk-publish"]["environment"] == "pypi"
    assert JOBS["sdk-publish"]["permissions"] == {
        "id-token": "write",
        "contents": "read",
    }


def test_offline_wheel_check_runs_on_minimum_and_hosted_python():
    assert JOBS["validate"]["strategy"]["matrix"]["python-version"] == [
        "3.10",
        "3.12",
    ]
    script = "\n".join(step.get("run", "") for step in _steps("validate"))
    assert "uv build" in script
    assert "uv venv .smoke --python ${{ matrix.python-version }}" in script
    assert "check_offline_quickstart.py --expect-wheel" in script


def test_uploads_and_template_builds_wait_for_approval():
    gated = {
        name: job["environment"] for name, job in JOBS.items() if "environment" in job
    }
    # Separate groups: PyPI trusts uploads from any job that runs in `pypi`.
    assert gated == {"sdk-publish": "pypi", "template-publish": "e2b-template"}


def test_template_does_not_wait_for_the_sdk_upload():
    assert _needs("template-publish") == {"validate", "sdk-check"}
    assert _needs("deployment-bump").isdisjoint(SDK_JOBS)
    assert _needs("sdk-check").isdisjoint(
        {"validate", "template-publish", "deployment-bump", "release-pr"}
    )


def test_every_release_mutation_waits_for_validation():
    for job in (
        "sdk-build",
        "sdk-publish",
        "release-pr",
        "template-publish",
        "deployment-bump",
    ):
        assert "validate" in _transitive_needs(job), job


def test_template_builds_only_for_a_release_or_a_manual_run():
    assert JOBS["template-publish"]["if"] == (
        "${{ !cancelled() && needs.validate.result == 'success'"
        " && github.ref == 'refs/heads/main'"
        " && (github.event_name == 'workflow_dispatch'"
        " || needs.sdk-check.outputs.publish == 'true') }}"
    )


def test_bump_pull_request_only_when_the_version_is_published():
    assert _needs("release-pr") == {"validate", "sdk-check"}
    assert JOBS["release-pr"]["if"] == "needs.sdk-check.outputs.publish == 'false'"
    assert "environment" not in JOBS["release-pr"]
    unpublished = "needs.sdk-check.outputs.publish == 'true'"
    assert JOBS["sdk-build"]["if"] == JOBS["sdk-publish"]["if"] == unpublished


def test_bump_targets_main_with_uv():
    script = "\n".join(step.get("run", "") for step in _steps("release-pr"))
    assert "uv version --bump patch --frozen" in script
    assert "git add pyproject.toml uv.lock" in script
    assert script.count("--base ") == script.count("--base main") == 2
    assert "--force" not in script


def test_no_merge_can_cancel_another_merges_template():
    assert "concurrency" not in WORKFLOW
    concurrency = JOBS["template-publish"]["concurrency"]
    assert "github.sha" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_deployment_pr_only_after_certification():
    assert _needs("deployment-bump") == {"template-publish"}
    assert JOBS["deployment-bump"]["if"] == (
        "${{ !cancelled() && needs.template-publish.result == 'success' }}"
    )
    assert "needs.template-publish.outputs.release" in _dump("deployment-bump")
    assert JOBS["template-publish"]["outputs"] == {
        "release": "${{ steps.release.outputs.json }}"
    }
    export = next(
        step for step in _steps("template-publish") if step.get("id") == "release"
    )
    names = [step.get("name") for step in _steps("template-publish")]
    assert names.index("Build, publish, and certify") < names.index(export["name"])
    # Inside `echo "...$(jq ...)"` a failing jq would still exit 0 and export nothing.
    assert (
        export["run"].splitlines()[0]
        == 'json="$(jq -c . dist/e2b-template-release.json)"'
    )


def test_ready_environments_publish_only_after_the_pypi_upload():
    # An approval abandoned at `pypi` leaves no GitHub release and no pin pull request.
    assert _needs("ready-environments-publish") == {
        "sdk-check",
        "sdk-publish",
        "ready-environments-version",
    }
    assert JOBS["ready-environments-publish"]["if"] == (
        "${{ !cancelled() && github.ref == 'refs/heads/main'"
        " && needs.ready-environments-version.result == 'success'"
        " && (github.event_name == 'workflow_dispatch'"
        " || (needs.sdk-check.outputs.publish == 'true'"
        " && needs.sdk-publish.result == 'success')) }}"
    )
    assert JOBS["ready-environments-version"]["if"] == (
        "github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"
    )
    assert _needs("ready-environments-pin") == {"ready-environments-publish"}
    assert JOBS["ready-environments-pin"]["if"] == (
        "${{ !cancelled() && needs.ready-environments-publish.result == 'success' }}"
    )


def test_ready_environments_runs_of_one_version_never_race():
    version = "needs.ready-environments-version.outputs.version"
    publish = JOBS["ready-environments-publish"]
    assert publish["concurrency"] == {
        "group": "ready-environments-${{ %s }}" % version,
        "cancel-in-progress": False,
    }
    assert publish["env"] == {"VERSION": "${{ %s }}" % version}
    pin = JOBS["ready-environments-pin"]["concurrency"]
    assert pin == {
        "group": "ready-environments-pin-${{ needs.ready-environments-publish.outputs.version }}",
        "cancel-in-progress": False,
    }
    for job in ("ready-environments-publish", "ready-environments-pin"):
        assert "github.sha" not in JOBS[job]["concurrency"]["group"], job


def _publish_script() -> str:
    (step,) = [
        s for s in _steps("ready-environments-publish") if s.get("id") == "publish"
    ]
    return step["run"]


def test_a_published_version_is_compared_by_its_environments_only():
    # The list names the commit too, which a later manual run of the same version does not share.
    script = _publish_script()
    compare = [line.strip() for line in script.splitlines() if "cmp " in line]
    assert compare == [
        'if ! cmp -s <(jq -S .environments "$published") <(jq -S .environments "$list"); then'
    ]
    assert "already published with other archives" in script
    # Once published, the pin carries the published list, not this run's commit.
    assert 'list="$published"' in script
    assert 'echo "manifest=$(jq -c . "$list")"' in script


def test_a_manual_run_creates_the_ready_environments_release_only_after_the_pypi_upload():
    # A release push whose sealing never finished (cancelled, timed out) is finished by a manual
    # run on main, but only for a version already on PyPI; any other manual run fails.
    script = _publish_script()
    branches = script.index(
        'elif [[ "$GITHUB_EVENT_NAME" != push ]] && ! curl -fsS --max-time 30'
    )
    pypi = script.index('"https://pypi.org/pypi/${PYPI_PROJECT}/${VERSION}/json" >/dev/null; then')
    refused = script.index("is not on PyPI", pypi)
    assert branches < pypi < refused < script.index("exit 1", refused)
    assert script.index("exit 1", refused) < script.index("gh release create")
    assert script.count("gh release create") == 1


def test_deployment_pr_targets_main_in_both_regions():
    checkouts = [
        step["with"]
        for step in _steps("deployment-bump")
        if step.get("uses", "").startswith("actions/checkout@")
        and "repository" in step.get("with", {})
    ]
    assert [(c["repository"], c["ref"]) for c in checkouts] == [
        ("future-agi/deployment", "main")
    ]
    script = "\n".join(step.get("run", "") for step in _steps("deployment-bump"))
    assert script.count("--base ") == script.count("--base main") == 2
    assert "deployment/us/gcp/deployment/values.yaml" in script
    assert "deployment/eu/gcp/deployment/values.yaml" in script
    assert (
        "git add us/gcp/deployment/values.yaml eu/gcp/deployment/values.yaml" in script
    )
    assert "--repo future-agi/deployment" in script


def test_deployment_job_never_prints_a_values_file():
    # This repository is public, so anything a job prints is world-readable.
    script = "\n".join(step.get("run", "") for step in _steps("deployment-bump"))
    diffs = [match.strip() for match in re.findall(r"git diff[^\n;&|]*", script)]
    assert diffs == ["git diff --cached --quiet"]
    assert not re.search(r"set\s+[-+]\w*x", script)
    for printer in ("git show", "git log", "git stash", "xtrace"):
        assert printer not in script, printer
    assert not re.search(r"(?<![-\w])(cat|head|tail|less|grep|sed|awk)\b", script)
    patches = [line for line in script.splitlines() if "-X PATCH" in line]
    assert patches and all("--silent" in line for line in patches)


def test_secrets_stay_in_their_job():
    assert WORKFLOW["permissions"] == {"contents": "read"}
    for job in JOBS:
        dumped = _dump(job)
        assert ("RELEASE_BOT_" in dumped) == (
            job in {"deployment-bump", "release-pr", "ready-environments-pin"}
        ), job
        assert ("E2B_API_KEY" in dumped) == (job == "template-publish"), job
        assert ("id-token" in dumped) == (job == "sdk-publish"), job
        assert ("packages" in JOBS[job].get("permissions", {})) == (
            job == "template-publish"
        ), job


def test_each_bot_token_reaches_one_repository():
    for job, repository in (
        ("release-pr", "agent-learning-kit"),
        ("deployment-bump", "deployment"),
        ("ready-environments-pin", "future-agi"),
    ):
        minted = [
            step["with"]
            for step in _steps(job)
            if step.get("uses", "").startswith("actions/create-github-app-token@")
        ]
        assert len(minted) == 1, job
        token = minted[0]
        assert token["owner"] == "future-agi", job
        assert token["repositories"] == repository, job
        permissions = {k: v for k, v in token.items() if k.startswith("permission-")}
        assert permissions == {
            "permission-contents": "write",
            "permission-pull-requests": "write",
        }, job


def test_actions_are_pinned():
    used = [
        step["uses"] for job in JOBS.values() for step in job["steps"] if "uses" in step
    ]
    assert used
    for action in used:
        assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", action), action


def test_no_empty_expression():
    assert not re.search(r"\$\{\{\s*\}\}", TEXT)


def test_bump_job_is_wired():
    job = JOBS["release-pr"]
    token = "${{ steps.app-token.outputs.token }}"
    (checkout,) = [
        s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")
    ]
    (setup_uv,) = [
        s for s in job["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    (bump,) = [
        s for s in job["steps"] if s.get("name") == "Open the version-bump pull request"
    ]
    assert checkout["with"] == {"token": token}
    assert setup_uv["with"]["version"] == "${{ env.UV_VERSION }}"
    assert bump["env"] == {"GH_TOKEN": token}
    assert bump["run"].startswith("set -euo pipefail\n")
    assert job["concurrency"] == {"group": "release-pr", "cancel-in-progress": False}


_NEW_IN_311 = {
    "asyncio": "Barrier Runner TaskGroup Timeout timeout timeout_at",
    "builtins": "BaseExceptionGroup ExceptionGroup",
    "contextlib": "chdir",
    "datetime": "UTC",
    "enum": "EnumCheck EnumType FlagBoundary ReprEnum StrEnum global_enum member nonmember "
            "property show_flag_values verify CONFORM CONTINUOUS EJECT KEEP NAMED_FLAGS STRICT UNIQUE",
    "hashlib": "file_digest",
    "inspect": "getmembers_static",
    "typing": "LiteralString Never NotRequired Required Self TypeVarTuple Unpack assert_never "
              "assert_type clear_overloads dataclass_transform get_overloads reveal_type",
}
_PY311_APIS = {
    f"{module}.{name}" for module, names in _NEW_IN_311.items() for name in names.split()
} | {"tomllib"}


# What a 3.11-only use raises on 3.10, as the exception classes whose handler catches it. Only a
# handler naming that failure counts: a catch-all (Exception, BaseException, a bare except) also
# catches it, but turns the missing API into a quiet failure of the code around it, as a deadline
# gate reverted inside `try: ... except Exception` would.
_CAUGHT_BY = {
    "module": "ModuleNotFoundError ImportError",  # import tomllib
    "import-name": "ImportError",  # from typing import Self
    "attribute": "AttributeError",  # asyncio.timeout
    "name": "NameError",  # ExceptionGroup
}


def _qualified(node, aliases):
    """Every dotted name ``node`` can denote, given the names each local name may be bound to."""
    if isinstance(node, ast.Name):
        return aliases.get(node.id, {f"<{node.id}>"})
    if isinstance(node, ast.Attribute):
        return {f"{base}.{node.attr}" for base in _qualified(node.value, aliases)}
    return {""}


def _branch_guards(test, aliases):
    """APIs available in the true and false suites respectively; '*' skips a non-3.10 suite."""
    if _qualified(test, aliases) == {"typing.TYPE_CHECKING"}:
        return {"*"}, set()
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        yes, no = _branch_guards(test.operand, aliases)
        return no, yes
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return set().union(*(_branch_guards(v, aliases)[0] for v in test.values)), set()
    if (isinstance(test, ast.Compare) and len(test.ops) == 1
            and _qualified(test.left, aliases) == {"sys.version_info"}
            and isinstance(test.comparators[0], ast.Tuple)
            and [getattr(v, "value", None) for v in test.comparators[0].elts] == [3, 11]):
        if isinstance(test.ops[0], ast.GtE):
            return {"*"}, set()
        if isinstance(test.ops[0], ast.Lt):
            return set(), {"*"}
    if (isinstance(test, ast.Call) and _qualified(test.func, aliases) == {"builtins.hasattr"}
            and len(test.args) == 2 and isinstance(test.args[1], ast.Constant)
            and isinstance(test.args[1].value, str)):
        return {f"{base}.{test.args[1].value}" for base in _qualified(test.args[0], aliases)}, set()
    return set(), set()


def _python310_violations(tree):
    violations = []
    builtin_names = (
        "hasattr ExceptionGroup BaseExceptionGroup ImportError ModuleNotFoundError AttributeError NameError"
    )
    builtins = {name: {f"builtins.{name}"} for name in builtin_names.split()}
    functions = []  # Their bodies can use imports later in the enclosing suite.

    def visit(node, aliases, guards, enclosing=None):
        def check(name, operation):
            task_or_exception_method = name.rsplit(".", 1)[-1] in {"uncancel", "cancelling", "add_note"}
            if (name in _PY311_APIS or task_or_exception_method) and not guards.intersection(
                {name, "*", f"except:{operation}"}
            ):
                violations.append((node.lineno, name))

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                if isinstance(node, ast.Import):
                    name = item.name if item.asname else item.name.split(".")[0]
                    bound = item.asname or name
                    operation = "module"
                else:
                    module = "." * node.level + (node.module or "")
                    name = f"{module}.{item.name}"
                    bound = item.asname or item.name
                    operation = "import-name"
                    if module == "tomllib":
                        check(module, "module")
                aliases[bound] = {name}
                check(name, operation)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            # Decorators, bases, annotations and defaults see the current scope. A
            # method's body closes over the enclosing function/module, not its class.
            for field, value in ast.iter_fields(node):
                if field != "body":
                    for child in (value if isinstance(value, list) else [value]):
                        if isinstance(child, ast.AST):
                            visit(child, aliases, guards, enclosing)
            outer = enclosing if enclosing is not None else aliases
            if isinstance(node, ast.ClassDef):
                local = outer.copy()
                for child in node.body:
                    visit(child, local, guards, outer)
            else:
                # A body that runs later is outside any enclosing try.
                functions.append((node, outer, {guard for guard in guards if not guard.startswith("except:")}))
            if not isinstance(node, ast.Lambda):
                aliases.pop(node.name, None)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Only the outer iterable is evaluated in the surrounding scope.
            local = (enclosing if enclosing is not None else aliases).copy()
            for index, generator in enumerate(node.generators):
                visit(generator.iter, local if index else aliases, guards)
                visit(generator.target, local, guards)
                for condition in generator.ifs:
                    visit(condition, local, guards)
            for value in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                visit(value, local, guards)
            return
        if isinstance(node, ast.BoolOp):
            for operand in node.values:
                visit(operand, aliases, guards, enclosing)
                yes, no = _branch_guards(operand, aliases)
                guards = guards | (yes if isinstance(node.op, ast.And) else no)
            return
        if isinstance(node, ast.IfExp):
            visit(node.test, aliases, guards, enclosing)
            yes, no = _branch_guards(node.test, aliases)
            visit(node.body, aliases, guards | yes, enclosing)
            visit(node.orelse, aliases, guards | no, enclosing)
            return
        if isinstance(node, ast.If):
            visit(node.test, aliases, guards, enclosing)
            yes, no = _branch_guards(node.test, aliases)
            reached = []  # The bindings left by each suite that can run on 3.10.
            for statements, available in ((node.body, yes), (node.orelse, no)):
                # Each suite starts from the bindings before the `if`: an import in
                # one suite never ran on the path through the other.
                scope = aliases.copy()
                deferred = len(functions)
                for stmt in statements:
                    visit(stmt, scope, guards | available, enclosing)
                # A function defined in the suite runs later, in the enclosing scope as it is then.
                functions[deferred:] = [
                    (function, aliases if outer is scope else outer, kept)
                    for function, outer, kept in functions[deferred:]
                ]
                # A suite that never runs on 3.10 binds nothing in the runtime scope.
                if "*" not in available:
                    reached.append(scope)
            if reached:
                merged, *others = reached
                if any(scope != merged for scope in others):
                    # After the `if`, a name may hold what either suite left in it.
                    merged = {
                        name: set().union(*(scope.get(name, {f"<{name}>"}) for scope in reached))
                        for name in set().union(*reached)
                    }
                if merged != aliases:
                    aliases.clear()
                    aliases.update(merged)
            return
        if isinstance(node, ast.Try):
            caught = set()
            for handler in node.handlers:
                if handler.type is None:  # A bare except is a catch-all: it protects nothing.
                    continue
                for exc in handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]:
                    names = _qualified(exc, aliases)
                    if len(names) == 1:  # A handler counts only if it certainly names the class.
                        caught |= names
            # The body is protected only from the failures a handler here catches.
            protected = {
                f"except:{operation}"
                for operation, classes in _CAUGHT_BY.items()
                if caught.intersection(f"builtins.{name}" for name in classes.split())
            }
            for stmt in node.body:
                visit(stmt, aliases, guards | protected, enclosing)
            children = [*node.handlers, *node.orelse, *node.finalbody]
        else:
            if isinstance(node, ast.Attribute):
                for name in _qualified(node, aliases):
                    check(name, "attribute")
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Store):
                    aliases.pop(node.id, None)
                else:
                    for name in _qualified(node, aliases) & {"builtins.ExceptionGroup", "builtins.BaseExceptionGroup"}:
                        check(name, "name")
            children = ast.iter_child_nodes(node)
        for child in children:
            visit(child, aliases, guards, enclosing)

    visit(tree, builtins, set())
    while functions:
        function, outer, guards = functions.pop()
        local = outer.copy()
        for arg in ast.iter_child_nodes(function.args):
            if isinstance(arg, ast.arg):
                local.pop(arg.arg, None)
        for child in ([function.body] if isinstance(function, ast.Lambda) else function.body):
            visit(child, local, guards)
    return sorted(violations)


def test_python310_guard_resolves_imports_in_their_own_scope():
    tree = ast.parse('''\
from datetime import UTC, datetime
async def conversation():
    async with api.timeout(1):
        pass

def metadata():
    import datetime as api
    return api.UTC

def unrelated(api):
    return api.timeout()

import asyncio as api
''')
    assert _python310_violations(tree) == [
        (1, "datetime.UTC"), (3, "asyncio.timeout"), (8, "datetime.UTC"),
    ]


def test_python310_guard_checks_only_the_unprotected_suite():
    tree = ast.parse('''\
import inspect as i
import sys as s
import typing as t
from typing import TYPE_CHECKING as checking
if t.TYPE_CHECKING:
    from typing import Self
if checking:
    from typing import Never
if s.version_info >= (3, 11):
    i.getmembers_static(obj)
else:
    i.getmembers_static(obj)
if hasattr(i, "getmembers_static"):
    i.getmembers_static(obj)
try:
    from typing import NotRequired
    i.getmembers_static(obj)
except (ImportError, AttributeError, NameError):
    i.getmembers_static(obj)
else:
    i.getmembers_static(obj)
''')
    assert _python310_violations(tree) == [
        (12, "inspect.getmembers_static"), (19, "inspect.getmembers_static"), (21, "inspect.getmembers_static"),
    ]


def test_python310_guard_reads_each_suite_of_an_if_from_the_bindings_before_it():
    tree = ast.parse('''\
import asyncio as api
import sys
if flag:
    import datetime as api
else:
    api.timeout(1)
api.timeout(2)
if sys.version_info >= (3, 11):
    import asyncio as clock
else:
    import datetime as clock
clock.timeout(3)
if flag:
    def later():
        return task_api.timeout(4)
import asyncio as task_api
''')
    # Line 6 never ran the import on line 4; after the `if`, `api` may be either module. The
    # 3.11-only suite binds nothing on 3.10, and a function defined in a suite sees later imports.
    assert _python310_violations(tree) == [
        (6, "asyncio.timeout"), (7, "asyncio.timeout"), (15, "asyncio.timeout"),
    ]


def test_python310_guard_protects_a_try_body_only_from_what_its_handlers_catch():
    tree = ast.parse('''\
import asyncio
try:
    from typing import Self
except AttributeError:
    pass
try:
    asyncio.timeout(1)
except ImportError:
    pass
try:
    from typing import Never
except ModuleNotFoundError:
    pass
try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None
try:
    from typing import Unpack
    asyncio.timeout(2)
except Exception:
    pass
try:
    asyncio.current_task().uncancel()
except:
    pass
try:
    def later():
        return asyncio.timeout(3)
except AttributeError:
    pass
try:
    from typing import Required
except BaseException:
    pass
try:
    asyncio.timeout(4)
except (Exception, AttributeError):
    pass
''')
    # A missing name raises ImportError, not ModuleNotFoundError; a missing attribute raises
    # AttributeError. Exception, BaseException and a bare except protect nothing: each would turn
    # the missing API into a quiet failure. A handler that also names the failure does protect.
    # A function body runs outside the try.
    assert _python310_violations(tree) == [
        (3, "typing.Self"), (7, "asyncio.timeout"), (11, "typing.Never"), (19, "typing.Unpack"),
        (20, "asyncio.timeout"), (24, ".uncancel"), (29, "asyncio.timeout"), (33, "typing.Required"),
    ]


def _only_the_python311_suites(tree):
    """``tree`` with each ``sys.version_info`` gate replaced by its 3.11+ suite, as the code read before the gate."""

    class Revert(ast.NodeTransformer):
        def visit_If(self, node):
            self.generic_visit(node)
            test = node.test
            if (isinstance(test, ast.Compare) and len(test.ops) == 1
                    and isinstance(test.ops[0], (ast.GtE, ast.Lt))
                    and ast.unparse(test.left) == "sys.version_info"
                    and ast.unparse(test.comparators[0]) == "(3, 11)"):
                return node.body if isinstance(test.ops[0], ast.GtE) else node.orelse
            return node

    return Revert().visit(tree)


def test_python310_guard_finds_a_reverted_deadline_gate():
    """Both modules bound a request inside `try: ... except Exception`. With the version gate reverted, the 3.11-only
    deadline is still reported: on 3.10 the catch-all would turn it into a failed check, not protect it."""
    for module in ("chat_readiness", "tool_routing"):
        path = PROJECT_ROOT / "src" / "fi" / "alk" / "harness" / f"{module}.py"
        source = path.read_bytes()
        tree = ast.parse(source, filename=module, feature_version=(3, 10))
        assert _python310_violations(tree) == [], module
        deadlines = [
            number
            for number, line in enumerate(source.decode("utf-8").splitlines(), start=1)
            if "async with asyncio.timeout(" in line
        ]
        assert deadlines, module
        assert _python310_violations(_only_the_python311_suites(tree)) == [
            (number, "asyncio.timeout") for number in deadlines
        ], module


def test_package_source_supports_python_310():
    paths = sorted((PROJECT_ROOT / "src" / "fi").rglob("*.py"))
    assert paths, "no package source files found"
    errors = []
    for path in paths:
        relative = str(path.relative_to(PROJECT_ROOT))
        try:
            tree = ast.parse(path.read_bytes(), filename=relative, feature_version=(3, 10))
        except SyntaxError as exc:
            errors.append(f"{relative}:{exc.lineno}: {exc.msg}")
            continue
        for line, use in _python310_violations(tree):
            errors.append(f"{relative}:{line}: {use}")
    assert not errors, "Not compatible with Python 3.10:\n" + "\n".join(errors)


def test_release_pyproject_is_read_with_tomli_without_the_stdlib_reader(tmp_path, monkeypatch):
    """Without the standard library's TOML reader, as on Python 3.10, the release checks read
    pyproject.toml with tomli; it reads as empty only when neither reader is installed."""
    import sys
    import types

    from fi.alk import trinity

    try:
        import tomli
    except ModuleNotFoundError:  # Python 3.11+: a stand-in backed by the stdlib reader
        import tomllib

        tomli = types.ModuleType("tomli")
        tomli.loads = tomllib.loads
        tomli.TOMLDecodeError = tomllib.TOMLDecodeError
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", tomli)

    assert trinity._read_full_pyproject(tmp_path) == {
        "project": {"name": "demo", "version": "1.2.3"}
    }
    assert trinity._read_pyproject(tmp_path) == {
        "name": "demo",
        "version": "1.2.3",
        "scripts": {},
    }

    monkeypatch.setitem(sys.modules, "tomli", None)
    assert trinity._read_full_pyproject(tmp_path) == {}


def test_ci_runs_the_release_tests():
    smoke = (WORKFLOWS / "sdk-smoke.yml").read_text(encoding="utf-8")
    for name in (
        "test_bump_deployment_values",
        "test_release_workflow",
        "test_release_pr_step",
    ):
        assert f"tests/{name}.py" in smoke, name
