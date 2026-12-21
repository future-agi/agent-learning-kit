from __future__ import annotations

import ast
import json
import os
import threading
import time
from pathlib import Path

import pytest

from fi.alk.harness import instrumentation_evidence, python_source, tools, workspace_glob
from fi.alk.harness.contract import Runtime
from fi.alk.harness.instrumentation_evidence import detect_instrumentation
from fi.alk.harness.python_source import LARGEST_PARSED_MODULE
from fi.alk.harness.tools import accept_contract

RECORDED_CONTRACT = (
    Path(__file__).parents[1]
    / "fixtures"
    / "hosted_bundle_v2"
    / "chat_authoring"
    / "contract.json"
)


def _repository(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"agent.py": "from fi_instrumentation import register\n"}, "traceai"),
        (
            {"app/tracing.py": "from traceai_langchain import LangChainInstrumentor\n"},
            "traceai",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.exporter.otlp.proto.http.trace_exporter "
                    "import OTLPSpanExporter\n"
                )
            },
            "opentelemetry",
        ),
        (
            {"agent.py": "from opentelemetry.sdk.trace import TracerProvider\n"},
            "opentelemetry",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk import trace\n"
                    "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter "
                    "import OTLPSpanExporter\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.sdk.trace.export import ConsoleSpanExporter\n"
                    "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter "
                    "import OTLPSpanExporter\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter "
                    "import OTLPSpanExporter\n"
                    "from opentelemetry.exporter.prometheus import PrometheusMetricReader\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter "
                    "import OTLPSpanExporter\n"
                    "from opentelemetry.exporter.zipkin.json import ZipkinExporter\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.exporter.otlp.proto.grpc.trace_exporter "
                    "import OTLPSpanExporter\n"
                ),
                "app/http_tracing.py": (
                    "from opentelemetry.exporter.otlp.proto.http.trace_exporter "
                    "import OTLPSpanExporter\n"
                ),
            },
            "opentelemetry",
        ),
        (
            {
                "agent.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.sdk.trace.export import ConsoleSpanExporter\n"
                )
            },
            "opentelemetry",
        ),
        ({"agent.py": "from opentelemetry import trace\n"}, "none"),
        (
            {
                "requirements.txt": "opentelemetry-sdk==1.27.0\n",
                "agent.py": "import json\n",
            },
            "none",
        ),
        (
            {
                "pyproject.toml": '[project]\ndependencies = ["traceai-livekit"]\n',
                "agent.py": "import os\n",
            },
            "none",
        ),
        (
            {
                "agent.py": "import traceai_livekit\n",
                ".env.example": "FI_API_KEY=\n",
                "tests/test_agent.py": "import os\nos.environ['FI_API_KEY'] = 'x'\n",
            },
            "traceai",
        ),
        (
            {
                "package.json": '{"dependencies": {"@traceai/langchain": "1.0.0"}}\n',
                "index.js": "require('@opentelemetry/sdk-trace-node')\n",
            },
            # A Node agent is read from its package.json, not its code.
            "traceai",
        ),
        ({"agent.py": "print('hello')\n"}, "none"),
        ({".venv/lib/vendored.py": "import fi_instrumentation\n"}, "none"),
        ({"broken.py": "def (:\n", "agent.py": "import traceai_openai\n"}, "traceai"),
    ],
    ids=[
        "fi_instrumentation",
        "traceai_package",
        "otel_sdk_with_http_exporter",
        "otel_sdk_without_exporter",
        "otel_sdk_with_grpc_exporter_only",
        "otel_sdk_with_grpc_exporter_and_console_exporter",
        "otel_sdk_with_grpc_exporter_and_prometheus_exporter",
        "otel_sdk_with_grpc_exporter_and_zipkin_exporter",
        "otel_sdk_with_grpc_and_http_exporters",
        "otel_sdk_with_console_exporter_only",
        "otel_api_only",
        "frozen_requirements_only",
        "declared_dependency_only",
        "env_files_change_nothing",
        "javascript_repository",
        "neither",
        "virtualenv_ignored",
        "unparseable_file_skipped",
    ],
)
def test_detects_traceai_opentelemetry_or_none_from_imports(
    tmp_path: Path, files: dict[str, str], expected: str
) -> None:
    assert detect_instrumentation(_repository(tmp_path, files)) == expected


def test_no_source_root_is_none() -> None:
    assert detect_instrumentation(None) == "none"


def test_the_detectors_word_replaces_the_models(tmp_path: Path) -> None:
    source = _repository(tmp_path / "source", {"agent.py": "import json\n"})
    payload = {
        **json.loads(RECORDED_CONTRACT.read_text(encoding="utf-8")),
        "instrumentation": "traceai",
    }

    result = accept_contract(payload, tmp_path / "out", source_root=source)

    saved = json.loads((tmp_path / "out" / "contract.json").read_text(encoding="utf-8"))
    assert not result.get("is_error"), result
    assert saved["instrumentation"] == "none"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                "traceai_helpers.py": "def ping():\n    return 1\n",
                "agent.py": "import traceai_helpers\n",
            },
            "none",
        ),
        (
            {
                "opentelemetry/__init__.py": "",
                "opentelemetry/sdk/__init__.py": "",
                "opentelemetry/sdk/trace.py": "",
                "agent.py": "from opentelemetry.sdk.trace import TracerProvider\n",
            },
            "none",
        ),
        (
            {
                "app/opentelemetry/__init__.py": "",
                "app/opentelemetry/sdk/__init__.py": "",
                "app/opentelemetry/sdk/trace.py": "",
                "agent.py": "from opentelemetry.sdk.trace import TracerProvider\n",
            },
            "opentelemetry",
        ),
        (
            {
                "opentelemetry.py": "",
                "agent.py": "from opentelemetry.sdk.trace import TracerProvider\n",
            },
            "none",
        ),
        (
            {
                "app/tracing/opentelemetry.py": (
                    "from opentelemetry.sdk.trace import TracerProvider\n"
                    "from opentelemetry.exporter.otlp.proto.http.trace_exporter "
                    "import OTLPSpanExporter\n"
                )
            },
            "opentelemetry",
        ),
        (
            {
                "docs/opentelemetry/README.md": "How we trace.\n",
                "agent.py": "from opentelemetry.sdk.trace import TracerProvider\n",
            },
            "opentelemetry",
        ),
        (
            {
                "agent.py": (
                    "from typing import TYPE_CHECKING\n"
                    "if TYPE_CHECKING:\n"
                    "    from fi_instrumentation import register\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "import typing\n"
                    "if typing.TYPE_CHECKING:\n"
                    "    import traceai_langchain\n"
                    "else:\n"
                    "    import json\n"
                )
            },
            "none",
        ),
        (
            {
                "agent.py": (
                    "from typing import TYPE_CHECKING\n"
                    "if TYPE_CHECKING:\n"
                    "    import json\n"
                    "else:\n"
                    "    import traceai_openai\n"
                )
            },
            "traceai",
        ),
        (
            {
                "vendor/somelib/__init__.py": "import fi_instrumentation\n",
                "vendor/somelib-1.0.dist-info/METADATA": "Name: somelib\n",
                "agent.py": "import somelib\n",
            },
            "none",
        ),
    ],
    ids=[
        "local_module_named_like_traceai",
        "top_level_package_shadowing_opentelemetry",
        "nested_package_named_like_opentelemetry_shadows_nothing",
        "top_level_module_shadowing_opentelemetry",
        "nested_module_named_like_opentelemetry_shadows_nothing",
        "plain_folder_named_like_a_package_is_not_local",
        "type_checking_import",
        "typing_dot_type_checking_import",
        "type_checking_else_branch_counts",
        "vendored_install_folder_pruned",
    ],
)
def test_guards_against_imports_that_configure_nothing(
    tmp_path: Path, files: dict[str, str], expected: str
) -> None:
    assert detect_instrumentation(_repository(tmp_path, files)) == expected


def _generated_sum(terms: int) -> str:
    return "total = " + " + ".join(["value"] * terms) + "\n"


def test_a_deeply_nested_file_is_scanned_without_raising(tmp_path: Path) -> None:
    source = _repository(
        tmp_path,
        {"generated.py": "import traceai_openai\n" + _generated_sum(1200)},
    )

    assert detect_instrumentation(source) == "traceai"


def test_a_deeply_nested_file_does_not_stop_the_contract_being_written(
    tmp_path: Path,
) -> None:
    source = _repository(
        tmp_path / "source",
        {"agent.py": "import traceai_openai\n", "generated.py": _generated_sum(1200)},
    )
    payload = {
        **json.loads(RECORDED_CONTRACT.read_text(encoding="utf-8")),
        "instrumentation": "none",
    }

    result = accept_contract(payload, tmp_path / "out", source_root=source)

    saved = json.loads((tmp_path / "out" / "contract.json").read_text(encoding="utf-8"))
    assert not result.get("is_error"), result
    assert saved["instrumentation"] == "traceai"


def test_a_file_the_parser_cannot_nest_through_counts_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _repository(
        tmp_path, {"agent.py": "import traceai_openai\n", "deep.py": "x = 1\n"}
    )
    real_parse = ast.parse

    def parse(text: str, *args: object, **kwargs: object) -> ast.AST:
        if text == "x = 1\n":
            raise RecursionError
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", parse)

    assert detect_instrumentation(source) == "traceai"


def test_a_link_to_a_file_without_end_is_read_only_to_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os

    source = _repository(
        tmp_path, {"agent.py": "x = 1\n", "zero.py": "", "big.py": ""}
    )
    os.mkfifo(source / "pipe.py")

    class Endless(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            assert size >= 0, "read to the end"
            return b"#" * size

    opened = Path.open

    def open_(path: Path, *args: object, **kwargs: object):
        # Like a link to /dev/zero; and a pipe must never be opened, as that waits for a writer.
        assert path.name != "pipe.py", "opened a pipe"
        return Endless() if path.name == "zero.py" else opened(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_)
    # Past the limit a file is skipped, as one that doesn't parse is.
    (source / "big.py").write_text(_padded("import traceai_openai\n", LARGEST_PARSED_MODULE + 1))

    assert detect_instrumentation(source) == "unknown"


def _padded(line: str, size: int) -> str:
    return line + "#" * (size - len(line.encode()))


@pytest.mark.parametrize(
    "size, found", [(LARGEST_PARSED_MODULE, "traceai"), (LARGEST_PARSED_MODULE + 1, "unknown")]
)
def test_a_file_is_parsed_up_to_the_limit_and_skipped_past_it(
    tmp_path: Path, size: int, found: str
) -> None:
    source = _repository(tmp_path, {"agent.py": _padded("import traceai_openai\n", size)})

    assert detect_instrumentation(source) == found


def test_only_files_naming_what_the_scan_looks_for_are_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _repository(
        tmp_path,
        {
            "a.py": "import os\n",
            "b.py": "import traceai_openai\n",
            "c.py": "from fi_instrumentation import register\n",
            "d.py": "from opentelemetry.sdk.trace import TracerProvider\n",
        },
    )
    seen: list[str] = []
    real = instrumentation_evidence.parsed_or_syntax_error
    monkeypatch.setattr(
        instrumentation_evidence,
        "parsed_or_syntax_error",
        lambda text: seen.append(text) or real(text),
    )

    assert detect_instrumentation(source) == "traceai"
    assert sorted(seen) == [
        "from fi_instrumentation import register\n",
        "from opentelemetry.sdk.trace import TracerProvider\n",
        "import traceai_openai\n",
    ]


@pytest.mark.parametrize("total, found", [(22, "traceai"), (21, "unknown")])
def test_the_scan_parses_only_up_to_its_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: int, found: str
) -> None:
    source = _repository(tmp_path, {"agent.py": "import traceai_openai\n"})
    monkeypatch.setattr(python_source, "LARGEST_PARSED_TOTAL", total)

    assert detect_instrumentation(source) == found


def test_a_file_that_runs_the_parser_out_of_memory_counts_for_nothing(tmp_path: Path) -> None:
    # The parser's own stack overflows on this, as MemoryError, on 3.11 and 3.12.
    source = _repository(
        tmp_path,
        {"agent.py": "import traceai_openai\nx = " + "-" * 7000 + "1\n", "b.py": "import os\n"},
    )
    with pytest.raises(MemoryError):
        ast.parse((source / "agent.py").read_text())

    assert detect_instrumentation(source) == "unknown"


@pytest.mark.parametrize("listed", [list, lambda names: list(reversed(names))])
def test_past_the_total_the_answer_does_not_depend_on_how_the_disk_lists_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed
) -> None:
    import os

    source = _repository(
        tmp_path,
        {
            "a/agent.py": "import traceai_openai\n",
            "a/b.py": "# opentelemetry, someday\n",
            "z/agent.py": "# opentelemetry, someday\n",
        },
    )
    walk = os.walk

    def listed_walk(root):
        for directory, subdirectories, files in walk(root):
            subdirectories[:] = listed(sorted(subdirectories))
            yield directory, subdirectories, listed(sorted(files))

    monkeypatch.setattr(instrumentation_evidence.os, "walk", listed_walk)
    monkeypatch.setattr(python_source, "LARGEST_PARSED_TOTAL", 30)

    assert detect_instrumentation(source) == "traceai"


def test_a_file_with_a_byte_order_mark_is_read_as_python_reads_it(tmp_path: Path) -> None:
    source = tmp_path
    (source / "agent.py").write_bytes(b"\xef\xbb\xbfimport traceai_openai\n")

    assert detect_instrumentation(source) == "traceai"


def test_a_file_with_a_byte_order_mark_and_a_coding_line_is_read(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_bytes(b"\xef\xbb\xbf# coding: utf-8\nimport traceai_openai\n")

    assert detect_instrumentation(tmp_path) == "traceai"


@pytest.mark.parametrize("coding", ["rot13", "nosuch"])
def test_a_coding_line_python_cant_read_leaves_the_file_unread(tmp_path: Path, coding) -> None:
    (tmp_path / "agent.py").write_bytes(f"# coding: {coding}\nimport traceai_openai\n".encode())

    assert detect_instrumentation(tmp_path) != "traceai"


def test_a_fullwidth_name_is_a_known_limit(tmp_path: Path) -> None:
    # Python folds `ｔraceai_openai` to traceai_openai; the scan matches names as written.
    source = _repository(tmp_path, {"agent.py": "import ｔraceai_openai\n"})

    assert detect_instrumentation(source) != "traceai"


def test_an_import_spelled_in_escapes_is_found_under_unicode_escape(tmp_path: Path) -> None:
    # Python decodes the file before it reads it, so this runs `import traceai_openai`.
    (tmp_path / "agent.py").write_bytes(b"# coding: unicode_escape\nimport \\x74raceai_openai\n")
    assert detect_instrumentation(tmp_path) == "traceai"


def _package(dependencies: dict[str, str], field: str = "dependencies") -> str:
    return json.dumps({"name": "agent", field: dependencies})


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"package.json": _package({"@traceai/fi-core": "^1.4.1"})}, "traceai"),
        ({"package.json": _package({"@traceai/openai": "1.0.0"}, "devDependencies")}, "traceai"),
        (
            {
                "package.json": _package(
                    {"@future-agi/omega-runtime": "file:./vendor/omega-runtime-0.0.2.tgz"}
                )
            },
            "traceai",
        ),
        ({"package.json": _package({"@future-agi/other": "1.0.0"})}, "none"),
        (
            {
                "package.json": _package(
                    {
                        "@opentelemetry/sdk-trace-node": "^2.0.0",
                        "@opentelemetry/exporter-trace-otlp-http": "^0.200.0",
                    }
                )
            },
            "opentelemetry",
        ),
        (
            {
                "package.json": _package(
                    {
                        "@opentelemetry/sdk-node": "^0.200.0",
                        "@opentelemetry/exporter-trace-otlp-http": "^0.200.0",
                    }
                )
            },
            "opentelemetry",
        ),
        # Spans the hook cannot stamp with a call: protobuf, gRPC, or the SDK's default exporter.
        (
            {
                "package.json": _package(
                    {
                        "@opentelemetry/sdk-trace-node": "^2.0.0",
                        "@opentelemetry/exporter-trace-otlp-proto": "^0.200.0",
                        "@opentelemetry/exporter-trace-otlp-grpc": "^0.200.0",
                    }
                )
            },
            "none",
        ),
        ({"package.json": _package({"@opentelemetry/sdk-node": "^0.200.0"})}, "none"),
        # The browser SDK traces a page, not the agent.
        (
            {
                "package.json": _package(
                    {
                        "@opentelemetry/sdk-trace-web": "^2.0.0",
                        "@opentelemetry/exporter-trace-otlp-http": "^0.200.0",
                    }
                )
            },
            "none",
        ),
        ({"package.json": _package({"openai": "^4.0.0"})}, "none"),
        ({"package.json": "{not json"}, "unknown"),
        ({"package.json": "[]"}, "unknown"),
        ({"package.json": json.dumps({"dependencies": ["@traceai/fi-core"]})}, "none"),
        # Only the folder's own manifest counts, never an installed package's.
        (
            {"node_modules/x/package.json": _package({"@traceai/fi-core": "1.0.0"})},
            "none",
        ),
    ],
    ids=[
        "traceai",
        "traceai_dev_dependency",
        "omega_runtime_tarball",
        "other_future_agi_package",
        "opentelemetry_json",
        "opentelemetry_sdk_node_json",
        "protobuf_and_grpc_only",
        "sdk_node_default_exporter",
        "web_sdk",
        "untraced",
        "unparseable",
        "not_an_object",
        "dependencies_not_a_map",
        "installed_package",
    ],
)
def test_a_folder_without_python_is_read_from_its_package_json(
    tmp_path: Path, files: dict[str, str], expected: str
) -> None:
    assert detect_instrumentation(_repository(tmp_path, files)) == expected


def test_a_python_agent_beside_a_traced_frontend_keeps_its_answer(tmp_path: Path) -> None:
    traced_frontend = _package({"@traceai/fi-core": "^1.4.1"})
    untraced = _repository(
        tmp_path / "untraced", {"agent.py": "import openai\n", "package.json": traced_frontend}
    )
    assert detect_instrumentation(untraced) == "none"
    otel = _repository(
        tmp_path / "otel",
        {
            "agent.py": "from opentelemetry.sdk.trace import TracerProvider\n",
            "package.json": traced_frontend,
        },
    )
    assert detect_instrumentation(otel) == "opentelemetry"


def test_a_package_json_that_is_a_link_or_too_large_is_not_read(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(_package({"@traceai/fi-core": "1.0.0"}), encoding="utf-8")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "package.json").symlink_to(elsewhere)
    assert detect_instrumentation(linked) == "unknown"

    large = tmp_path / "large"
    large.mkdir()
    padding = " " * (instrumentation_evidence._LARGEST_PACKAGE_JSON)
    (large / "package.json").write_text(
        _package({"@traceai/fi-core": "1.0.0"}) + padding, encoding="utf-8"
    )
    assert detect_instrumentation(large) == "unknown"


def _saved_instrumentation(
    tmp_path: Path, files: dict[str, str], runtime: dict, subfolder: str | None = None
) -> str:
    source = _repository(tmp_path / "source", files)
    recorded = json.loads(RECORDED_CONTRACT.read_text(encoding="utf-8"))
    payload = {
        **recorded,
        "runtime": {**recorded["runtime"], **runtime},
        "instrumentation": "none",
    }
    result = accept_contract(payload, tmp_path / "out", source_root=source, subfolder=subfolder)
    assert not result.get("is_error"), result
    saved = json.loads((tmp_path / "out" / "contract.json").read_text(encoding="utf-8"))
    return saved["instrumentation"]


_NODE_RUNTIME = {"language": "node", "command": ["node", "index.js"]}
_WORKSPACE_ROOT = json.dumps({"name": "repo", "private": True, "workspaces": ["agent"]})


def test_a_node_agent_with_a_python_helper_is_read_from_its_package_json(tmp_path: Path) -> None:
    """The selected runtime decides the reader: a build script in Python does not make it a Python agent."""
    files = {
        "package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "index.js": "require('http');\n",
        "scripts/build.py": "import json\n",
    }

    assert _saved_instrumentation(tmp_path, files, _NODE_RUNTIME) == "traceai"


@pytest.mark.parametrize(
    "layout",
    ["member_declares", "hoisted_to_the_workspace_root"],
)
def test_a_node_agent_is_read_from_its_workdir_and_its_package_root(tmp_path: Path, layout: str) -> None:
    """runtime.workdir's package.json, and the workspace root above it, where a tracing package may be hoisted."""
    traced = {"@traceai/fi-core": "^1.4.1"}
    member, root = (traced, {}) if layout == "member_declares" else ({}, traced)
    files = {
        "package.json": json.dumps({**json.loads(_WORKSPACE_ROOT), "dependencies": root}),
        "agent/package.json": _package(member),
        "agent/index.js": "require('http');\n",
    }

    assert _saved_instrumentation(tmp_path, files, {**_NODE_RUNTIME, "workdir": "agent"}) == "traceai"


def test_a_node_agent_in_a_subfolder_counts_the_workspace_roots_packages(tmp_path: Path) -> None:
    files = {
        "package.json": json.dumps(
            {**json.loads(_WORKSPACE_ROOT), "dependencies": {"@traceai/fi-core": "^1.4.1"}}
        ),
        "agent/package.json": _package({}),
        "agent/index.js": "require('http');\n",
    }

    assert _saved_instrumentation(tmp_path, files, _NODE_RUNTIME, subfolder="agent") == "traceai"


def test_a_python_runtime_keeps_the_answer_its_imports_give(tmp_path: Path) -> None:
    files = {"agent.py": "import openai\n", "package.json": _package({"@traceai/fi-core": "^1.4.1"})}

    assert _saved_instrumentation(tmp_path, files, {"language": "python"}) == "none"


def test_a_node_agent_is_not_read_past_its_package_root(tmp_path: Path) -> None:
    """A folder above the workspace root is another project: its packages are not the agent's."""
    files = {
        "package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "app/package.json": _WORKSPACE_ROOT,
        "app/agent/package.json": _package({}),
    }

    assert instrumentation_evidence.detect_node_instrumentation(
        _repository(tmp_path, files), "app/agent"
    ) == "none"


def test_a_manifest_with_both_sdks_is_traceai(tmp_path: Path) -> None:
    both = {
        "@traceai/fi-core": "^1.4.1",
        "@opentelemetry/sdk-trace-node": "^1.0.0",
        "@opentelemetry/exporter-trace-otlp-http": "^0.50.0",
    }

    assert detect_instrumentation(_repository(tmp_path, {"package.json": _package(both)})) == "traceai"


_INFERRED = {"language": "", "command": [], "workdir": "agent"}


def test_a_node_agent_known_only_from_its_dockerfile_is_read_from_its_package_json(
    tmp_path: Path,
) -> None:
    """No language and no command: the workdir Dockerfile's CMD is what makes it Node, as the planner reads it."""
    files = {
        "helper.py": "import json\n",
        "agent/package.json": _package({"@future-agi/omega-runtime": "^0.4.0"}),
        "agent/server.js": "require('http');\n",
        "agent/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
    }

    assert _saved_instrumentation(tmp_path, files, _INFERRED) == "traceai"


def test_a_root_dockerfile_cmd_decides_before_the_workdirs(tmp_path: Path) -> None:
    """The planner reads the root Dockerfile first; a Python CMD there keeps the Python reading."""
    files = {
        "helper.py": "import json\n",
        "Dockerfile": 'FROM python:3.12\nCMD ["python", "helper.py"]\n',
        "agent/package.json": _package({"@future-agi/omega-runtime": "^0.4.0"}),
        "agent/Dockerfile": 'FROM node:22\nCMD ["node", "server.js"]\n',
    }

    assert _saved_instrumentation(tmp_path, files, _INFERRED) == "none"


_PYTHON_DOCKERFILE = 'FROM python:3.12\nCMD ["python", "helper.py"]\n'
_NODE_DOCKERFILE = 'FROM node:22\nCMD ["node", "server.js"]\n'


@pytest.mark.parametrize(
    "target",
    ["docker/python.Dockerfile", "../elsewhere.Dockerfile"],
    ids=["in_the_tree", "out_of_the_tree"],
)
def test_a_root_dockerfile_that_is_a_link_is_not_read(
    tmp_path: Path, target: str
) -> None:
    """A link to a file is not read wherever it points. Bundling may start its CMD, so no command
    is known, and the workdir's CMD does not decide."""
    (tmp_path / "elsewhere.Dockerfile").write_text(_PYTHON_DOCKERFILE, encoding="utf-8")
    source = _repository(
        tmp_path / "source",
        {
            "docker/python.Dockerfile": _PYTHON_DOCKERFILE,
            "agent/Dockerfile": _NODE_DOCKERFILE,
        },
    )
    (source / "Dockerfile").symlink_to(target)

    command = tools._launch_command(source, Runtime(**_INFERRED), None)
    assert command == []


@pytest.mark.parametrize("layout", ["dangling", "to_a_folder", "loop", "a_folder"])
def test_a_root_dockerfile_that_is_no_regular_file_passes_to_the_workdir(
    tmp_path: Path, layout: str
) -> None:
    """A folder, or a link that leads to no regular file, is no Dockerfile bundling reads. The
    walk passes on to the workdir's CMD, as bundling does."""
    source = _repository(
        tmp_path / "source",
        {
            "docker/python.Dockerfile": _PYTHON_DOCKERFILE,
            "agent/Dockerfile": _NODE_DOCKERFILE,
        },
    )
    dockerfile = source / "Dockerfile"
    if layout == "dangling":
        dockerfile.symlink_to("missing.Dockerfile")
    elif layout == "to_a_folder":
        dockerfile.symlink_to("docker")
    elif layout == "loop":
        dockerfile.symlink_to("Dockerfile")
    else:
        dockerfile.mkdir()

    command = tools._launch_command(source, Runtime(**_INFERRED), None)
    assert command == ["node", "server.js"]


def test_a_root_dockerfile_past_the_save_budget_is_not_read(tmp_path: Path) -> None:
    """Read whole or not at all: the last CMD decides, and a cut could miss it. One not read
    leaves no command known, and the workdir's CMD does not decide."""
    budget = tools._SAVE_DOCKERFILE_BYTES
    at_the_budget = _PYTHON_DOCKERFILE + "\n" * (budget - len(_PYTHON_DOCKERFILE))
    runtime = Runtime(**_INFERRED)

    at = _repository(
        tmp_path / "at",
        {"Dockerfile": at_the_budget, "agent/Dockerfile": _NODE_DOCKERFILE},
    )
    assert tools._launch_command(at, runtime, None)[-2:] == ["python", "helper.py"]

    past = _repository(
        tmp_path / "past",
        {"Dockerfile": at_the_budget + "\n", "agent/Dockerfile": _NODE_DOCKERFILE},
    )
    assert tools._launch_command(past, runtime, None) == []


def test_a_link_put_at_the_dockerfile_after_its_checks_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks see a regular file, and a link to a file takes its place before the open. The
    open does not follow it: the Dockerfile is unread, as a link there before the checks is, and
    the file it points to is not read."""
    from fi.alk.harness.bundle_author_v2 import DockerfileUnread, _dockerfile_run

    source = _repository(
        tmp_path / "source",
        {"Dockerfile": _NODE_DOCKERFILE, "docker/python.Dockerfile": _PYTHON_DOCKERFILE},
    )
    dockerfile = source / "Dockerfile"
    target = source / "docker" / "python.Dockerfile"
    swapped: list[bool] = []
    is_symlink = Path.is_symlink

    # The last check before the open: it answers for the regular file, then the link goes in.
    def checked_then_swapped(path: Path) -> bool:
        answer = is_symlink(path)
        if path == dockerfile and not swapped:
            swapped.append(True)
            dockerfile.unlink()
            dockerfile.symlink_to("docker/python.Dockerfile")
        return answer

    read: list[tuple[int, int]] = []
    os_read = os.read

    def recorded_read(descriptor: int, size: int) -> bytes:
        opened = os.fstat(descriptor)
        read.append((opened.st_dev, opened.st_ino))
        return os_read(descriptor, size)

    monkeypatch.setattr(Path, "is_symlink", checked_then_swapped)
    monkeypatch.setattr(os, "read", recorded_read)

    with pytest.raises(DockerfileUnread):
        _dockerfile_run(source, largest=tools._SAVE_DOCKERFILE_BYTES)

    assert swapped == [True]
    pointed_to = target.stat()
    assert (pointed_to.st_dev, pointed_to.st_ino) not in read


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this system")
def test_a_pipe_at_the_dockerfile_that_passes_its_check_is_not_waited_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipe put at the path after the checks; here the check is made to pass it. It is opened
    without waiting on a writer, and unread as no regular file."""
    from fi.alk.harness.bundle_author_v2 import DockerfileUnread, _dockerfile_run

    source = tmp_path / "source"
    source.mkdir()
    dockerfile = source / "Dockerfile"
    os.mkfifo(dockerfile)
    is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path, *args, **kwargs: path == dockerfile or is_file(path, *args, **kwargs),
    )

    answers: list[object] = []

    def read() -> None:
        try:
            answers.append(_dockerfile_run(source, largest=tools._SAVE_DOCKERFILE_BYTES))
        except DockerfileUnread:
            answers.append(DockerfileUnread)

    reading = threading.Thread(target=read, daemon=True)
    reading.start()
    reading.join(10)
    if reading.is_alive():
        # Still waiting on a writer: one opens and closes, so the read ends past the test.
        try:
            os.close(os.open(dockerfile, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
    assert answers == [DockerfileUnread]


def test_a_python_callback_beside_a_node_dockerfile_keeps_its_python_reading(tmp_path: Path) -> None:
    """The root Dockerfile is a frontend's: the planner builds the Python agent and never runs that CMD."""
    files = {
        "agent.py": "from fi_instrumentation import register\n\n\ndef agent_callback(message):\n    return message\n",
        "requirements.txt": "fi-instrumentation-otel\n",
        "Dockerfile": 'FROM node:22\nCMD ["node", "web/server.js"]\n',
        "web/package.json": _package({}),
        "web/server.js": "require('http');\n",
    }

    assert _saved_instrumentation(tmp_path, files, {**_INFERRED, "workdir": ""}) == "traceai"


@pytest.mark.parametrize(
    "command",
    [["npm", "start"], ["npm", "run", "start"], ["pnpm", "start"], ["yarn", "start"]],
    ids=["npm_start", "npm_run_start", "pnpm", "yarn"],
)
def test_an_npm_start_command_with_no_language_is_read_from_its_package_json(
    tmp_path: Path, command: list[str]
) -> None:
    """A package manager starts the package the planner builds, so the planner names the language."""
    files = {"package.json": _package({"@traceai/fi-core": "^1.4.1"}), "index.js": "require('http');\n"}

    runtime = {"language": "", "command": command, "workdir": ""}
    assert _saved_instrumentation(tmp_path, files, runtime) == "traceai"


def test_an_independent_package_under_a_traced_parent_is_read_alone(tmp_path: Path) -> None:
    """A parent manifest that does not declare the agent's package in its workspaces is another project's."""
    files = {
        "package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "agent/package.json": _package({}),
        "agent/index.js": "require('http');\n",
    }

    assert _saved_instrumentation(tmp_path, files, {**_NODE_RUNTIME, "workdir": "agent"}) == "none"


@pytest.mark.parametrize(
    ("workspaces", "expected"),
    [
        (["packages/*"], "traceai"),
        ({"packages": ["packages/**"]}, "traceai"),
        (["./packages/agent/"], "traceai"),
        (["apps/*"], "none"),
    ],
    ids=["glob", "yarn_object", "spelled_path", "other_members"],
)
def test_a_workspace_root_counts_only_for_a_member_it_declares(
    tmp_path: Path, workspaces: object, expected: str
) -> None:
    files = {
        "package.json": json.dumps(
            {"name": "repo", "workspaces": workspaces, "dependencies": {"@traceai/fi-core": "^1.4.1"}}
        ),
        "packages/agent/package.json": _package({}),
    }

    assert (
        instrumentation_evidence.detect_node_instrumentation(
            _repository(tmp_path, files), "packages/agent"
        )
        == expected
    )


@pytest.mark.parametrize(
    "workspaces",
    [["packages/*", "!packages/agent"], {"packages": ["packages/**", "!./packages/agent/"]}],
    ids=["list", "yarn_object"],
)
def test_a_member_the_workspace_excludes_is_read_alone(tmp_path: Path, workspaces: object) -> None:
    """A `!` pattern takes the folder out of the workspace, so the root's packages are not its own."""
    files = {
        "package.json": json.dumps(
            {"name": "repo", "workspaces": workspaces, "dependencies": {"@traceai/fi-core": "^1.4.1"}}
        ),
        "packages/agent/package.json": _package({}),
    }

    assert (
        instrumentation_evidence.detect_node_instrumentation(
            _repository(tmp_path, files), "packages/agent"
        )
        == "none"
    )


@pytest.mark.parametrize(
    ("workspaces", "member"),
    [
        (["packages/{api,worker}"], "packages/api"),
        (["packages/**", "!packages/b/**", "packages/b/a"], "packages/b/a"),
    ],
    ids=["brace", "later_positive_re_includes"],
)
def test_a_member_npm_maps_reads_the_root_s_packages(
    tmp_path: Path, workspaces: list[str], member: str
) -> None:
    """Two workspaces npm maps that a segment-by-segment glob misses: a brace, and a negation that a
    later positive takes back."""
    files = {
        "package.json": json.dumps(
            {"name": "repo", "workspaces": workspaces, "dependencies": {"@traceai/fi-core": "^1.4.1"}}
        ),
        f"{member}/package.json": _package({}),
    }

    assert (
        instrumentation_evidence.detect_node_instrumentation(_repository(tmp_path, files), member)
        == "traceai"
    )


@pytest.mark.parametrize(
    ("workspaces", "member", "expected"),
    [
        (["packages/{api,worker}"], "packages/api", True),
        (["packages/**", "!packages/b/**", "packages/b/a"], "packages/b/a", True),
        (["packages/{api,worker}"], "packages/worker", True),
        (["packages/{api,worker}"], "packages/web", False),
        (["packages/{api,{web,cli}}"], "packages/cli", True),
        (["packages/agent-{1..3}"], "packages/agent-2", True),
        (["packages/agent-{1..3}"], "packages/agent-4", False),
        (["packages/@(api|worker)"], "packages/worker", True),
        (["packages/@(api|worker)"], "packages/apiworker", False),
        (["packages/+(a|b)"], "packages/abba", True),
        (["packages/api?(-v2)"], "packages/api-v2", True),
        (["packages/api?(-v2)"], "packages/api", True),
        (["packages/*(x)y"], "packages/y", True),
        (["packages/!(legacy)"], "packages/api", True),
        (["packages/!(legacy)"], "packages/legacy", False),
        (["packages/[ab]pi"], "packages/api", True),
        (["packages/[!ab]pi"], "packages/api", False),
        (["apps/**/service"], "apps/a/b/service", True),
        (["apps/**/service"], "apps/service", True),
        (["apps/**"], "apps/a/b", True),
        (["packages/*"], "packages/a/b", False),
        (["packages/*"], "packages/.agent", False),
        (["**"], "node_modules/agent", False),
        (["packages/*", "!packages/agent", "packages/agent"], "packages/agent", True),
        (["packages/*", "!packages/agent", "packages/agent", "!packages/agent"], "packages/agent", False),
        (["packages/*", "!packages/agent", "packages/*"], "packages/agent", False),
        (["packages/**", "!packages/b/**", "packages/b/a"], "packages/b/c", True),
        (["packages/*", "!packages/b/**"], "packages/b", False),
        (["apps/**", "!apps/*"], "apps/a/service", False),
        (["packages/*", "!packages/b/**", "packages/b"], "packages/b", False),
        (["packages/*", "!packages/api", "!packages/a*", "packages/api"], "packages/api", False),
        (["packages/*", "!!packages/agent"], "packages/agent", True),
        ({"packages": ["packages/{api,worker}", "!packages/worker"]}, "packages/api", True),
        ({"packages": ["packages/{api,worker}", "!packages/worker"]}, "packages/worker", False),
        ({"packages": ["packages/*", "!packages/agent", "packages/agent"]}, "packages/agent", True),
    ],
    ids=[
        "reviewer_brace",
        "reviewer_later_positive_re_includes",
        "brace_second",
        "brace_other",
        "brace_nested",
        "brace_range",
        "brace_range_outside",
        "extglob_one_of",
        "extglob_one_of_not_both",
        "extglob_one_or_more",
        "extglob_optional_present",
        "extglob_optional_absent",
        "extglob_any_number",
        "extglob_not",
        "extglob_not_the_excluded",
        "class",
        "class_negated",
        "globstar_deep",
        "globstar_zero",
        "globstar_trailing",
        "star_is_one_segment",
        "star_skips_dot_folders",
        "node_modules_never",
        "later_positive_re_includes",
        "later_negative_removes_again",
        "broader_positive_keeps_the_negation",
        "taken_back_negation_is_dropped_whole",
        "negation_ending_in_globstar_covers_the_folder",
        "negation_drops_a_positive_its_text_matches",
        "trailing_globstar_needs_a_name_below_in_text",
        "take_back_skips_the_next_negation_as_npm_does",
        "double_bang_is_positive",
        "yarn_object_brace",
        "yarn_object_negation",
        "yarn_object_re_include",
    ],
)
def test_workspace_membership_follows_npm_s_mapper(
    workspaces: object, member: str, expected: bool
) -> None:
    """npm's @npmcli/map-workspaces: minimatch globs, and a positive pattern that a preceding
    negation matches takes that negation back."""
    assert instrumentation_evidence.names_workspace_member({"workspaces": workspaces}, member) is expected


_ADVERSARIAL_WORKSPACES = {
    # Each hangs a backtracking regular expression for minutes.
    "many_stars": (["p/" + "*a" * 20 + "b"], "p/" + "a" * 60, False),
    "nested_repeats": (["p/*(*(a))b"], "p/" + "a" * 40, False),
    "overlapping_alternatives": (["p/+(a|aa)b"], "p/" + "a" * 60, False),
    "deep_extglob_nesting": (["p/" + "@(" * 40 + "a" + ")" * 40 + "b"], "p/" + "a" * 200, False),
    "globstar_chain_over_a_long_path": (["**/" * 60 + "x"], "/".join(["a"] * 120) + "/y", False),
    "negated_extglob_over_a_long_path": (["**/!(x)/**"], "/".join(["seg"] * 120), True),
    "brace_explosion": (["p/" + "{a,b}" * 8 + "c"], "p/" + "ab" * 4 + "d", False),
    # 128 positives each tested against 128 negations of 256 expansions: past the budget, so the
    # field names no member.
    "quadratic_take_back": (
        [f"!p/{'{a,b}' * 8}x{i}" for i in range(128)]
        + [f"p/{'{a,b}' * 8}y{i}" for i in range(128)],
        "p/aaaaaaaay0",
        False,
    ),
}


@pytest.mark.parametrize(
    ("workspaces", "member", "expected"),
    list(_ADVERSARIAL_WORKSPACES.values()),
    ids=list(_ADVERSARIAL_WORKSPACES),
)
def test_an_adversarial_workspace_field_is_answered_within_its_budget(
    workspaces: list[str], member: str, expected: bool
) -> None:
    """A manifest's patterns cannot stall a save: one question takes at most the budget's steps."""
    started = time.monotonic()
    answer = instrumentation_evidence.names_workspace_member({"workspaces": workspaces}, member)
    assert time.monotonic() - started < 0.5
    assert answer is expected


def test_a_workspace_question_stops_at_its_step_budget() -> None:
    """A real field takes a few hundred steps; the budget stops a match at its limit."""
    budget = workspace_glob.Budget()
    assert workspace_glob.matches("packages/@(api|worker)", "packages/worker", budget, folder=True)
    assert workspace_glob.Budget().left - budget.left < 200
    with pytest.raises(workspace_glob.TooCostly):
        workspace_glob.matches("packages/*", "packages/worker", workspace_glob.Budget(5))


@pytest.mark.parametrize(
    "workspaces",
    [["other/*"] * 256 + ["packages/*"], ["packages/" + "*" * 300]],
    ids=["past_the_pattern_count", "past_the_pattern_length"],
)
def test_a_pattern_past_the_bounds_is_not_read(workspaces: list[str]) -> None:
    assert instrumentation_evidence.names_workspace_member({"workspaces": workspaces}, "packages/agent") is False


def test_an_unread_manifest_ends_the_walk(tmp_path: Path) -> None:
    """A package.json past the size limit is still the agent's package: the walk stops there."""
    padding = " " * instrumentation_evidence._LARGEST_PACKAGE_JSON
    files = {
        "package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "agent/package.json": _package({}) + padding,
    }

    assert (
        instrumentation_evidence.detect_node_instrumentation(_repository(tmp_path, files), "agent/src")
        == "unknown"
    )


@pytest.mark.parametrize("language", ["typescript", "javascript", "js", "ts", "nodejs"])
def test_a_language_the_planner_reads_as_node_is_read_from_its_package_json(
    tmp_path: Path, language: str
) -> None:
    files = {"package.json": _package({}), "agent/package.json": _package({"@traceai/fi-core": "^1.4.1"})}

    runtime = {"language": language, "command": ["node", "index.js"], "workdir": "agent"}
    assert _saved_instrumentation(tmp_path, files, runtime) == "traceai"


def test_the_root_workdir_sentinel_reads_the_root_manifest(tmp_path: Path) -> None:
    """The planner reads workdir "/" as the repository root."""
    files = {"package.json": _package({"@traceai/fi-core": "^1.4.1"}), "index.js": "require('http');\n"}

    assert _saved_instrumentation(tmp_path, files, {**_NODE_RUNTIME, "workdir": "/"}) == "traceai"


def test_a_single_nested_node_component_the_planner_infers_is_read_from_its_package_json(
    tmp_path: Path,
) -> None:
    """No language, no command, no Dockerfile: the planner picks the one component in the repository."""
    files = {
        "agent/package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "agent/index.js": "require('http');\n",
    }

    runtime = {"language": "", "command": [], "workdir": "", "dockerfile": "", "compose_file": ""}
    assert _saved_instrumentation(tmp_path, files, runtime) == "traceai"


_PYTHON_WITHOUT_READABLE_SOURCE = {
    "package.json": _package({"@traceai/fi-core": "^1.4.1"}),
    "pyproject.toml": "[project]\nname = 'agent'\n",
    "build/agent.py": "import json\n",
}


def test_an_explicit_python_runtime_never_reads_package_json(tmp_path: Path) -> None:
    runtime = {"language": "python", "command": ["python", "-m", "agent"]}

    assert _saved_instrumentation(tmp_path, _PYTHON_WITHOUT_READABLE_SOURCE, runtime) == "none"


_COMPOSE_SERVICE = "services:\n  agent:\n    build: .\n"
_TRACED_AGENT = "from fi_instrumentation import register\n"
_HOSTED_COMPOSE_PROFILE = "fi.alk.harness.hosted_compose_bootstrap._PROFILE_PATH"


@pytest.mark.parametrize(
    ("files", "runtime"),
    [
        (
            {"compose.yml": _COMPOSE_SERVICE},
            {"execution": "compose", "service": "agent"},
        ),
        ({"compose.yaml": _COMPOSE_SERVICE}, {"compose_file": ""}),
    ],
    ids=["selected", "found_at_the_root"],
)
def test_an_agent_run_as_a_managed_compose_service_is_saved_untraced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    runtime: dict,
) -> None:
    """No mark hook reaches a service of managed Compose, so its spans never carry the run's
    mark. Without managed Compose the process lane runs the service, with the hook. On a
    hosted machine with the Compose profile a save is untraced without the socket too: the
    conversation's harness saves where only the build process was given it."""
    files = {**files, "agent.py": _TRACED_AGENT}
    monkeypatch.delenv("ALK_COMPOSE_BROKER_SOCKET", raising=False)
    monkeypatch.delenv("ALK_TRUSTED_COMPOSE_SOCKET", raising=False)
    monkeypatch.setattr(_HOSTED_COMPOSE_PROFILE, tmp_path / "absent.json")

    assert _saved_instrumentation(tmp_path / "process", files, runtime) == "traceai"

    profile = tmp_path / "hosted-compose.json"
    profile.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(_HOSTED_COMPOSE_PROFILE, profile)

    assert _saved_instrumentation(tmp_path / "hosted", files, runtime) == "none"

    monkeypatch.setattr(_HOSTED_COMPOSE_PROFILE, tmp_path / "absent.json")
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", "/private/alk/broker.sock")

    assert _saved_instrumentation(tmp_path / "compose", files, runtime) == "none"


@pytest.mark.parametrize(
    ("files", "runtime", "subfolder"),
    [
        (
            {"compose.yaml": _COMPOSE_SERVICE, "agent.py": _TRACED_AGENT},
            {
                "execution": "native",
                "compose_file": "",
                "dockerfile": "",
                "command": ["python", "agent.py"],
            },
            None,
        ),
        (
            {"compose.yaml": _COMPOSE_SERVICE, "agents/a/agent.py": _TRACED_AGENT},
            {"compose_file": ""},
            "agents/a",
        ),
    ],
    ids=["native", "folder_without_its_own_compose_file"],
)
def test_an_agent_managed_compose_does_not_select_keeps_its_traced_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    runtime: dict,
    subfolder: str | None,
) -> None:
    """Managed Compose runs only the agent it selects: never one saved as native, and for an
    agent folder only through a Compose file in that folder, not one at the repository root.
    The same files saved at the root, where the Compose file is found, are untraced."""
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", "/private/alk/broker.sock")
    at_the_root = {"compose_file": ""}

    assert _saved_instrumentation(tmp_path / "root", files, at_the_root) == "none"

    kept = _saved_instrumentation(
        tmp_path / "kept", files, runtime, subfolder=subfolder
    )

    assert kept == "traceai"


_TRACED = {"@traceai/fi-core": "^1.4.1"}
_PACKAGES_ROOT = json.dumps({"name": "repo", "workspaces": ["packages/*"]})


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                "package.json": _PACKAGES_ROOT,
                "packages/agent/package.json": _package(_TRACED),
            },
            "traceai",
        ),
        (
            {
                "package.json": _package(_TRACED),
                "packages/agent/package.json": _package({}),
            },
            "none",
        ),
    ],
    ids=["member_declares", "root_is_another_project"],
)
@pytest.mark.parametrize(
    "command",
    [
        ["bun", "--cwd", "packages/agent", "run", "start"],
        ["bun", "run", "--cwd=packages/agent", "start"],
    ],
    ids=["cwd", "cwd_joined"],
)
def test_a_bun_member_picked_with_cwd_is_read_from_its_own_package_json(
    tmp_path: Path, files: dict[str, str], expected: str, command: list[str]
) -> None:
    """The workdir is the repository root, and Bun starts in the folder --cwd names: that
    member's package.json is the agent's, not the root's."""
    runtime = {"language": "bun", "command": command, "workdir": ""}

    assert _saved_instrumentation(tmp_path, files, runtime) == expected


def _session_saved(tmp_path: Path, files: dict[str, str], runtime: dict, cached: str) -> str:
    """The save as the save child runs it: with the session's early answer, read before the runtime was known."""
    source = _repository(tmp_path / "source", files)
    recorded = json.loads(RECORDED_CONTRACT.read_text(encoding="utf-8"))
    payload = {**recorded, "runtime": {**recorded["runtime"], **runtime}}
    checked = tools._checked_contract(
        payload,
        source_root=source,
        require_setup_contract=False,
        subfolder=None,
        instrumentation=cached,
    )
    assert not isinstance(checked, dict), checked
    return checked.instrumentation


def test_the_sessions_early_answer_is_replaced_for_a_node_runtime(tmp_path: Path) -> None:
    files = {"package.json": _package({"@traceai/fi-core": "^1.4.1"}), "scripts/build.py": "import json\n"}

    assert _session_saved(tmp_path, files, _NODE_RUNTIME, cached="none") == "traceai"


def test_the_sessions_manifest_answer_is_dropped_for_a_python_runtime(tmp_path: Path) -> None:
    """The session read package.json because it found no Python file; a Python runtime never counts it."""
    runtime = {"language": "python", "command": ["python", "-m", "agent"]}

    assert _session_saved(tmp_path, _PYTHON_WITHOUT_READABLE_SOURCE, runtime, cached="traceai") == "none"


def test_the_sessions_python_answer_is_kept_for_a_python_runtime(tmp_path: Path) -> None:
    files = {"agent.py": "from fi_instrumentation import register\n"}
    runtime = {"language": "python", "command": ["python", "agent.py"]}

    assert _session_saved(tmp_path, files, runtime, cached="traceai") == "traceai"


def test_langgraph_checkpoint_schemas_detects_safe_search_path_literals(tmp_path: Path) -> None:
    from fi.alk.harness.instrumentation_evidence import langgraph_checkpoint_schemas

    repo = _repository(
        tmp_path / "repo",
        {
            "app/main.py": (
                '"""SET search_path TO docschema"""\n'
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                '    _TC = "SET search_path TO tc_only"\n'
                "async def init(conn, env):\n"
                '    await conn.execute("SET search_path TO planner_internal")\n'
                '    await conn.execute("SET SESSION search_path = custom_ckpt, public")\n'
                '    await conn.execute("SET LOCAL search_path TO local_ckpt")\n'
                '    await conn.execute("SET SEARCH_PATH TO upper_ckpt")\n'
                '    opts = "-c search_path=opt_ckpt"\n'
                '    opts2 = "-c statement_timeout=5000 -c search_path=opt_multi,public"\n'
                '    bad_opts = "-c search_path=app%s"\n'
                '    bad_opts_default = "-c search_path=default"\n'
                '    bad_opts_public = "-c search_path=public,ignored_second"\n'
                '    await conn.execute("SET search_path TO DEFAULT")\n'
                '    await conn.execute("SET search_path = user")\n'
                '    await conn.execute("SET search_path TO select")\n'
                '    await conn.execute("SET search_path TO current_user")\n'
                '    await conn.execute("SET search_path TO %s")\n'
                '    await conn.execute(f"SET search_path TO app{env}")\n'
                '    await conn.execute("SET search_path TO public")\n'
                '    await conn.execute(\'SET search_path TO "$user", public\')\n'
                '    await conn.execute("SET search_path TO pg_catalog")\n'
                '    await conn.execute("SET search_path TO alk_w0")\n'
                '    await conn.execute("SET search_path TO k\\u212aelvin")\n'
            )
        },
    )
    assert langgraph_checkpoint_schemas(repo) == (
        "custom_ckpt",
        "local_ckpt",
        "opt_ckpt",
        "opt_multi",
        "planner_internal",
        "upper_ckpt",
    )


@pytest.mark.parametrize(
    ("files", "subfolder", "expected"),
    [
        (
            {
                "package.json": _package({"@traceai/langchain": "^1.0.0"}),
                "src/main.ts": "export const ok = true;\n",
            },
            None,
            "traceai",
        ),
        (
            {
                "package.json": json.dumps(
                    {
                        "workspaces": ["apps/*"],
                        "dependencies": {"@traceai/fi-core": "^1.0.0"},
                    }
                ),
                "apps/screener/package.json": _package({"@langchain/langgraph": "^1.0.0"}),
                "apps/screener/src/main.ts": "export const ok = true;\n",
            },
            "apps/screener",
            "traceai",
        ),
        (
            {
                "src/tracing.ts": (
                    "export async function setup() {\n"
                    "  const { register } = await import('@traceai/fi-core');\n"
                    "  const { LangChainInstrumentation } = await import('@traceai/langchain');\n"
                    "  return [register, LangChainInstrumentation];\n"
                    "}\n"
                ),
            },
            None,
            "traceai",
        ),
        (
            {
                "scripts/helper.py": "import json\n",
                "src/tracing.ts": "const mod = await import('@traceai/langchain');\n",
            },
            None,
            "traceai",
        ),
        (
            {
                "src/tracing.ts": (
                    "import { NodeSDK } from '@opentelemetry/sdk-node';\n"
                    "import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-http';\n"
                ),
            },
            None,
            "opentelemetry",
        ),
        (
            {
                "src/tracing.ts": (
                    "import { NodeSDK } from '@opentelemetry/sdk-node';\n"
                    "import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-grpc';\n"
                ),
            },
            None,
            "none",
        ),
        (
            {
                "src/main.ts": "// await import('@traceai/langchain');\nexport const ok = 1;\n",
                "src/main.test.ts": "import '@traceai/langchain';\n",
                "tests/trace.ts": "import '@traceai/fi-core';\n",
            },
            None,
            "none",
        ),
        (
            {"package.json": _package({"@langchain/langgraph": "^1.0.0"}), "src/main.ts": "export {};\n"},
            None,
            "none",
        ),
    ],
    ids=[
        "package_json_traceai",
        "workspace_hoisted_traceai",
        "dynamic_import_without_package_json",
        "dynamic_import_with_stray_python_helper",
        "otel_sdk_with_http_exporter_in_ts",
        "otel_sdk_with_grpc_exporter_only_in_ts",
        "commented_and_test_imports_ignored",
        "uninstrumented_ts_agent",
    ],
)
def test_detect_script_instrumentation(
    tmp_path: Path, files: dict[str, str], subfolder: str | None, expected: str
) -> None:
    repo = _repository(tmp_path / "repo", files)
    assert (
        instrumentation_evidence.detect_script_instrumentation(repo, subfolder=subfolder)
        == expected
    )


def test_detect_script_instrumentation_keeps_otel_found_before_file_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instrumentation_evidence, "_SCRIPT_INST_MAX_FILES", 2)
    repo = _repository(
        tmp_path / "repo",
        {
            "a_sdk.ts": "import { NodeSDK } from '@opentelemetry/sdk-node';\n",
            "b_exp.ts": "import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-http';\n",
            "c_extra.ts": "export const x = 1;\n",
        },
    )
    assert (
        instrumentation_evidence.detect_script_instrumentation(repo) == "opentelemetry"
    )


def test_detect_script_instrumentation_enforces_work_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(
        tmp_path / "repo",
        {
            "a_heavy.ts": "// @traceai/\n" + "/[" * 2_000 + "\n",
            "b_trace.ts": "import '@traceai/langchain';\n",
        },
    )
    assert instrumentation_evidence.detect_script_instrumentation(repo) == "traceai"

    monkeypatch.setattr(instrumentation_evidence, "_SCRIPT_INST_MAX_WORK", 2_000)
    assert instrumentation_evidence.detect_script_instrumentation(repo) == "unknown"


def test_contract_saves_unknown_instrumentation_when_python_scan_leaves_code_unread(
    tmp_path: Path,
) -> None:
    """When a Python file exceeds the parse size cap and no tracing is found in readable files,
    the saved contract records instrumentation as ``unknown`` rather than a definite ``none``."""
    files = {
        "agent.py": _padded("import traceai_openai\n", LARGEST_PARSED_MODULE + 1),
        "helper.py": "import os\n",
    }
    runtime = {"language": "python", "command": ["python", "agent.py"]}

    assert _saved_instrumentation(tmp_path, files, runtime) == "unknown"


def test_contract_saves_unknown_instrumentation_when_node_manifest_is_unread(
    tmp_path: Path,
) -> None:
    """When a Node agent's package.json exceeds the manifest cap, the saved contract records
    instrumentation as ``unknown`` rather than a definite ``none``."""
    padding = " " * instrumentation_evidence._LARGEST_PACKAGE_JSON
    files = {"package.json": _package({"@traceai/fi-core": "^1.4.1"}) + padding}

    assert _saved_instrumentation(tmp_path, files, _NODE_RUNTIME) == "unknown"


def test_contract_saves_none_when_all_python_code_is_read_and_untraced(
    tmp_path: Path,
) -> None:
    """Positive control: when every file is read and no tracing is imported, instrumentation
    is still saved as a definite ``none``."""
    files = {"agent.py": "import json\n"}
    runtime = {"language": "python", "command": ["python", "agent.py"]}

    assert _saved_instrumentation(tmp_path, files, runtime) == "none"


def test_detect_script_instrumentation_returns_unknown_when_file_cap_leaves_code_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the JS/TS file cap stops the scan before all files are read and no tracing was
    found, detect_script_instrumentation reports ``unknown`` rather than ``none``."""
    monkeypatch.setattr(instrumentation_evidence, "_SCRIPT_INST_MAX_FILES", 1)
    repo = _repository(
        tmp_path / "repo",
        {
            "a_plain.ts": "export const x = 1;\n",
            "b_trace.ts": "import '@traceai/langchain';\n",
        },
    )
    assert instrumentation_evidence.detect_script_instrumentation(repo) == "unknown"


def _sample_authored_contract(
    subfolder: str,
    instrumentation: str = "none",
    *,
    compose_file: str | None = None,
) -> str:
    runtime: dict[str, object] = {"source_subfolder": subfolder}
    if compose_file is not None:
        runtime["compose_file"] = compose_file
        runtime["compose_service"] = "agent"
    return json.dumps(
        {
            "agent": "demo-agent",
            "modality": "chat",
            "purpose": "Answer questions.",
            "instrumentation": instrumentation,
            "runtime": runtime,
            "tools": [],
        }
    )


def test_authored_agent_document_rederives_subfolder_instrumentation_from_none(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.scenario_source import authored_agent_document

    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "__init__.py").write_text("", encoding="utf-8")
    (shared / "telemetry.py").write_text("import traceai_openai\n", encoding="utf-8")

    agent_dir = tmp_path / "agents" / "a"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("import shared.telemetry\n", encoding="utf-8")

    doc = authored_agent_document(
        _sample_authored_contract("agents/a", instrumentation="none"),
        subfolder="agents/a",
        framework=None,
        source=tmp_path,
    )
    assert doc["agent"]["instrumentation"] == "traceai"
    assert "instrumentation_walk_cut" not in (
        doc["agent"]["extension"].get("source") or {}
    )


def test_authored_agent_document_marks_instrumentation_walk_cut_when_wider_walk_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.alk.harness.agent_type_check as atc
    from fi.alk.harness.scenario_source import authored_agent_document

    agent_dir = tmp_path / "agents" / "a"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(
        atc, "code_the_agent_reaches_wide", lambda _root, _sub: ([], True)
    )

    doc = authored_agent_document(
        _sample_authored_contract("agents/a", instrumentation="none"),
        subfolder="agents/a",
        framework=None,
        source=tmp_path,
    )
    assert doc["agent"]["instrumentation"] == "none"
    assert doc["agent"]["extension"]["source"]["instrumentation_walk_cut"] is True


def test_authored_agent_document_skips_walk_cut_note_for_compose_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.alk.harness.agent_type_check as atc
    from fi.alk.harness.scenario_source import authored_agent_document

    agent_dir = tmp_path / "agents" / "a"
    agent_dir.mkdir(parents=True)
    (agent_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  agent:\n    build: .\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        atc, "code_the_agent_reaches_wide", lambda _root, _sub: ([], True)
    )

    doc = authored_agent_document(
        _sample_authored_contract(
            "agents/a", instrumentation="none", compose_file="docker-compose.yml"
        ),
        subfolder="agents/a",
        framework=None,
        source=tmp_path,
    )
    assert doc["agent"]["instrumentation"] == "none"
    assert "instrumentation_walk_cut" not in (
        doc["agent"]["extension"].get("source") or {}
    )


def test_node_instrumentation_counts_workspace_root_only_when_in_build_context(
    tmp_path: Path,
) -> None:
    files = {
        "package.json": json.dumps(
            {
                "name": "repo",
                "private": True,
                "workspaces": ["packages/*"],
                "dependencies": {"@traceai/fi-core": "^1.4.1"},
            }
        ),
        "packages/agent/package.json": _package({}),
        "packages/agent/index.js": "require('http');\n",
    }
    repo = _repository(tmp_path, files)

    # Native / full-repository build context includes workspace root -> hoisted package counts.
    assert (
        instrumentation_evidence.detect_node_instrumentation(
            repo, "packages/agent", build_context="."
        )
        == "traceai"
    )
    assert (
        instrumentation_evidence.detect_script_instrumentation(
            repo, "packages/agent", build_context=repo
        )
        == "traceai"
    )

    # Component-scoped generated build context excludes workspace root -> hoisted package does not count.
    assert (
        instrumentation_evidence.detect_node_instrumentation(
            repo, "packages/agent", build_context="packages/agent"
        )
        == "none"
    )
    assert (
        instrumentation_evidence.detect_script_instrumentation(
            repo, "packages/agent", build_context="packages/agent"
        )
        == "none"
    )

    # Outside build_context (including ancestors that contain repo and symlinks escaping repo)
    # skips workspace-root hoisting rather than hoisting from repo root.
    escape_link = repo / "escape_ctx"
    escape_link.symlink_to(repo.parent)
    for outside_ctx in ("..", repo.parent, "../outside", "escape_ctx"):
        assert (
            instrumentation_evidence.detect_node_instrumentation(
                repo, "packages/agent", build_context=outside_ctx
            )
            == "none"
        )
        assert (
            instrumentation_evidence.detect_script_instrumentation(
                repo, "packages/agent", build_context=outside_ctx
            )
            == "none"
        )


def test_outside_build_context_still_reads_packages_own_manifest(
    tmp_path: Path,
) -> None:
    files = {
        "package.json": json.dumps(
            {
                "name": "repo",
                "private": True,
                "workspaces": ["packages/*"],
            }
        ),
        "packages/agent/package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "packages/agent/index.js": "require('http');\n",
    }
    repo = _repository(tmp_path / "repo", files)
    generated_ctx = tmp_path / "generated-runtime-ctx"
    generated_ctx.mkdir()

    for outside_ctx in (generated_ctx, "..", repo.parent):
        assert (
            instrumentation_evidence.detect_node_instrumentation(
                repo, "packages/agent", build_context=outside_ctx
            )
            == "traceai"
        )
        assert (
            instrumentation_evidence.detect_script_instrumentation(
                repo, "packages/agent", build_context=outside_ctx
            )
            == "traceai"
        )


def test_saved_instrumentation_and_scan_folders_scope_workspace_hoisting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.scan_folders import _answer

    files = {
        "package.json": json.dumps(
            {
                "name": "repo",
                "private": True,
                "workspaces": ["packages/*"],
                "dependencies": {"@traceai/fi-core": "^1.4.1"},
            }
        ),
        "packages/agent/package.json": _package({}),
        "packages/agent/index.js": "require('http');\n",
    }
    native_runtime = {
        **_NODE_RUNTIME,
        "execution": "native",
        "dockerfile": "",
        "compose_file": "",
        "workdir": "packages/agent",
    }
    auto_runtime = {
        **_NODE_RUNTIME,
        "execution": "auto",
        "dockerfile": "",
        "compose_file": "",
        "workdir": "packages/agent",
    }

    profile = tmp_path / "hosted-compose.json"
    profile.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(_HOSTED_COMPOSE_PROFILE, profile)

    # Lane 1: simulation bundle/process lane (execution="auto", empty required_environment)
    # installs from the workspace root -> hoisted workspace-root dep counts.
    auto_empty_env_cfg = {
        **auto_runtime,
        "service": "",
        "required_environment": {},
    }
    saved_auto_empty = _saved_instrumentation(
        tmp_path / "auto_empty_env", files, auto_empty_env_cfg
    )
    assert saved_auto_empty == "traceai"

    # Lane 2: execution="auto" with required_environment declared builds identically ->
    # saved_instrumentation does not flip based on how required_environment is written.
    auto_with_env_cfg = {
        **auto_runtime,
        "service": "",
        "required_environment": {"agent": ["OPENAI_API_KEY"]},
    }
    saved_auto_with_env = _saved_instrumentation(
        tmp_path / "auto_with_env", files, auto_with_env_cfg
    )
    assert saved_auto_with_env == saved_auto_empty == "traceai"

    # Lane 3: native execution runs against the full repository even when managed Compose is active.
    assert _saved_instrumentation(tmp_path / "native", files, native_runtime) == "traceai"

    # Lane 4: explicit runtime.dockerfile builds with build_context=source_root -> hoisted dep counts.
    explicit_df_files = {
        **files,
        "packages/agent/Dockerfile": "FROM node:20-alpine\nCMD [\"node\", \"index.js\"]\n",
    }
    explicit_df_runtime = {
        **auto_empty_env_cfg,
        "dockerfile": "packages/agent/Dockerfile",
    }
    assert _saved_instrumentation(tmp_path / "explicit_df", explicit_df_files, explicit_df_runtime) == "traceai"

    # Lane 5: root Dockerfile builds with build_context=source_root -> hoisted dep counts.
    root_df_files = {
        **files,
        "Dockerfile": "FROM node:20-alpine\nCMD [\"node\", \"packages/agent/index.js\"]\n",
    }
    assert _saved_instrumentation(tmp_path / "root_df", root_df_files, auto_empty_env_cfg) == "traceai"

    # Subfolder scan agrees with saved_instrumentation on the same workspace files.
    repo = _repository(tmp_path / "scan", files)
    scan_result = _answer(repo, "packages/agent")
    assert scan_result.get("node_instrumentation", "none") == saved_auto_empty == "traceai"

    # Explicit component-scoped build_context still excludes hoisted root deps while
    # recognizing the package's own manifest.
    assert (
        instrumentation_evidence.detect_node_instrumentation(
            repo, "packages/agent", build_context="packages/agent"
        )
        == "none"
    )
    assert (
        instrumentation_evidence.detect_script_instrumentation(
            repo, "packages/agent", build_context="packages/agent"
        )
        == "none"
    )
    own_files = {
        "package.json": json.dumps({"name": "repo", "private": True, "workspaces": ["packages/*"]}),
        "packages/agent/package.json": _package({"@traceai/fi-core": "^1.4.1"}),
        "packages/agent/index.js": "require('http');\n",
    }
    own_repo = _repository(tmp_path / "component_own", own_files)
    assert (
        instrumentation_evidence.detect_node_instrumentation(
            own_repo, "packages/agent", build_context="packages/agent"
        )
        == "traceai"
    )
