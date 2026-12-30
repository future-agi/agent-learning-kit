"""Regression tests for PEP 420 fi/ namespace packaging and OpenTelemetry SpanProcessor lifecycle."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fi.evals.otel import (
    CompositeSpanProcessor,
    CostSpanProcessor,
    FilteringSpanProcessor,
    LLMSpanProcessor,
    TraceConfig,
    setup_tracing,
    shutdown_tracing,
    trace_llm_call,
)
from fi.evals.otel.processors.base import (
    AttributeEnrichmentProcessor,
    BaseSpanProcessor,
    ConditionalProcessor,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def test_agent_learning_kit_ships_pure_pep420_fi_namespace():
    """agent-learning-kit must not ship fi/__init__.py, fi/api, or fi/utils."""
    fi_dir = SRC_DIR / "fi"
    assert fi_dir.is_dir()
    assert not (fi_dir / "__init__.py").exists(), "ALK must be a pure PEP 420 namespace package"
    assert not (fi_dir / "api").exists(), "ALK must keep HTTP helpers private under fi._alk_internal"
    assert not (fi_dir / "utils").exists(), "ALK must keep utility helpers private under fi._alk_internal"
    assert (fi_dir / "_alk_internal" / "api" / "auth.py").is_file()
    assert (fi_dir / "_alk_internal" / "utils" / "routes.py").is_file()


def test_readme_install_lines_name_the_extras_and_the_npm_package():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    shell = "\n".join(re.findall(r"```bash\n(.*?)```", readme, re.DOTALL))
    extras = set(re.findall(r'^pip install "agent-learning-kit\[([\w-]+)\]"$', shell, re.MULTILINE))
    declared = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package = json.loads(
        (REPO_ROOT / "typescript/agent-learning-kit/package.json").read_text(encoding="utf-8")
    )

    assert {"livekit", "nli", "all"} <= extras <= set(declared["project"]["optional-dependencies"])
    assert f"npm install {package['name']}\n" in shell


def test_migration_guide_names_the_keys_that_fi_evals_reads(tmp_path: Path):
    """Each key pair in the guide works in a fresh process with the imports the guide gives for it."""
    guide = (REPO_ROOT / "docs/reference/migration.md").read_text(encoding="utf-8")
    entry = re.search(r"- \*\*Environment variables\*\*:(.*?)\n(?:- |\n)", guide, re.DOTALL)[1]
    pairs = re.findall(r"`(\w+)_API_KEY`", entry)

    def missing_keys(prefix: str, imports: str) -> bool:
        proc = subprocess.run(
            [sys.executable, "-c", f"{imports}from fi.evals import Evaluator\nEvaluator()\n"],
            env={
                "PYTHONPATH": str(SRC_DIR),
                "PATH": "",
                "HOME": str(tmp_path),
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                f"{prefix}_API_KEY": "k",
                f"{prefix}_SECRET_KEY": "s",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0 or "MissingAuthError" in proc.stderr, proc.stderr
        return proc.returncode != 0

    assert pairs and pairs[0] == "FI"
    for prefix in pairs:
        assert f"`{prefix}_SECRET_KEY`" in entry, f"{prefix}_API_KEY needs its secret key"
    assert not missing_keys("FI", "")
    for prefix in pairs[1:]:
        assert not missing_keys(prefix, "import fi.alk\n"), prefix
        if missing_keys(prefix, ""):
            assert "`import fi.alk`" in entry, f"{prefix}_ keys need this import"


def test_coinstall_with_futureagi_namespace_both_path_orders(tmp_path: Path):
    """Co-existing with a futureagi fi/__init__.py + fi/utils works in either sys.path order."""
    fake_futureagi = tmp_path / "futureagi_site"
    (fake_futureagi / "fi" / "utils").mkdir(parents=True)
    (fake_futureagi / "fi" / "__init__.py").write_text(
        "from pkgutil import extend_path\n"
        "__path__ = extend_path(__path__, __name__)\n"
        "__version__ = '0.9.9'\n"
        "class Client:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (fake_futureagi / "fi" / "utils" / "__init__.py").write_text("", encoding="utf-8")
    (fake_futureagi / "fi" / "utils" / "errors.py").write_text(
        "class DatasetError(Exception):\n    pass\n",
        encoding="utf-8",
    )

    script = (
        "import sys\n"
        "from fi import Client, __version__\n"
        "from fi.utils.errors import DatasetError\n"
        "from fi.evals.evaluator import Evaluator\n"
        "from fi.evals.protect import Protect\n"
        "from fi.evals.otel import CompositeSpanProcessor\n"
        "assert Client is not None and __version__ == '0.9.9'\n"
        "assert issubclass(DatasetError, Exception)\n"
        "assert Evaluator is not None and Protect is not None\n"
        "assert CompositeSpanProcessor is not None\n"
    )

    for order in ([str(fake_futureagi), str(SRC_DIR)], [str(SRC_DIR), str(fake_futureagi)]):
        env_path = f"{order[0]}:{order[1]}"
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env={"PYTHONPATH": env_path, "PATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed for order {order}: {proc.stderr}"


def test_base_and_composite_processors_inherit_otel_span_processor():
    """BaseSpanProcessor subclasses must implement the OTel SpanProcessor lifecycle."""
    composite = CompositeSpanProcessor([LLMSpanProcessor(), CostSpanProcessor()])
    assert isinstance(composite, BaseSpanProcessor)
    assert isinstance(composite, SpanProcessor)
    assert callable(getattr(composite, "_on_ending", None))


def test_composite_span_processor_end_and_export_logs_no_otel_errors(caplog):
    """Ending spans with CompositeSpanProcessor logs zero OTel _on_ending errors."""
    events: list[str] = []

    class _TrackingProcessor(BaseSpanProcessor):
        def on_start(self, span, parent_context=None):
            events.append("start")

        def _on_ending(self, span):
            events.append("ending")

        def on_end(self, span):
            events.append("end")

    class _LegacyDuckProcessor:
        """Duck-typed processor with no _on_ending and no .enabled attribute."""

        def on_start(self, span, parent_context=None):
            events.append("legacy_start")

        def on_end(self, span):
            events.append("legacy_end")

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=30000):
            return True

    exporter = InMemorySpanExporter()
    composite = CompositeSpanProcessor(
        [
            LLMSpanProcessor(),
            CostSpanProcessor(),
            AttributeEnrichmentProcessor({"fi.test.attr": "ok"}),
            FilteringSpanProcessor(lambda _s: True, delegate=_TrackingProcessor()),
            ConditionalProcessor([(lambda _s: True, _TrackingProcessor())]),
            _LegacyDuckProcessor(),
        ]
    )

    provider = TracerProvider()
    provider.add_span_processor(composite)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-otel-span-lifecycle")

    with (
        caplog.at_level(logging.WARNING, logger="opentelemetry"),
        tracer.start_as_current_span("chat") as span,
    ):
        span.set_attribute("gen_ai.request.model", "gpt-4o")
        span.set_attribute("gen_ai.system", "openai")
        span.set_attribute("gen_ai.usage.input_tokens", 10)
        span.set_attribute("gen_ai.usage.output_tokens", 5)

    assert provider.force_flush() is True
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["fi.test.attr"] == "ok"
    if hasattr(SpanProcessor, "_on_ending"):
        assert "ending" in events
    else:
        # Older OTel SDKs (<1.40) do not invoke _on_ending; verify direct delegation while enabled.
        composite._on_ending(spans[0])
        assert "ending" in events
    assert "end" in events
    assert "legacy_end" in events

    provider.shutdown()

    otel_errors = [
        rec for rec in caplog.records
        if rec.levelno >= logging.ERROR or "_on_ending" in rec.getMessage()
    ]
    assert otel_errors == [], f"Unexpected OTel errors: {[r.getMessage() for r in otel_errors]}"


def test_setup_tracing_and_trace_llm_call_repro_clean(caplog):
    """setup_tracing + trace_llm_call completes cleanly with zero logged OTel exceptions."""
    with caplog.at_level(logging.WARNING, logger="opentelemetry"):
        provider = setup_tracing(TraceConfig(service_name="x", exporters=[]))
        try:
            assert provider is not None
            with trace_llm_call("chat", model="gpt-4o", system="openai") as span:
                span.set_attribute("a", 1)
            assert provider.force_flush() is True
        finally:
            shutdown_tracing()

    otel_errors = [
        rec for rec in caplog.records
        if rec.levelno >= logging.ERROR or "_on_ending" in rec.getMessage()
    ]
    assert otel_errors == [], f"Unexpected OTel errors: {[r.getMessage() for r in otel_errors]}"


def test_public_eval_errors_reexport_exact_raised_classes(monkeypatch, tmp_path: Path):
    """fi.evals.errors (and fi.evals) export the exact exception classes raised by Evaluator/Protect."""
    import fi.evals as fi_evals
    from fi.evals import errors as public_errors
    from fi.evals.errors import (
        EvaluationBadRequestError,
        EvaluationBatchDenied,
        EvaluationRefused,
        InvalidAuthError,
        InvalidValueType,
        MissingAuthError,
        SDKException,
    )
    from fi.evals.evaluator import Evaluator
    from fi.evals.protect import Protect

    for name in public_errors.__all__:
        assert getattr(fi_evals, name) is getattr(public_errors, name)

    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)

    with pytest.raises(MissingAuthError) as eval_exc:
        Evaluator()
    assert type(eval_exc.value) is MissingAuthError
    assert isinstance(eval_exc.value, SDKException)

    with pytest.raises(InvalidAuthError) as protect_exc:
        Protect()
    assert type(protect_exc.value) is InvalidAuthError
    assert isinstance(protect_exc.value, SDKException)

    assert issubclass(EvaluationBadRequestError, EvaluationRefused)
    assert issubclass(EvaluationBatchDenied, SDKException)
    assert issubclass(InvalidValueType, SDKException)

    # Even with a separate futureagi fi.utils.errors on sys.path (in either order),
    # catching fi.evals.errors.* catches the exact exceptions raised by ALK.
    fake_futureagi = tmp_path / "futureagi_site"
    (fake_futureagi / "fi" / "utils").mkdir(parents=True)
    (fake_futureagi / "fi" / "__init__.py").write_text(
        "from pkgutil import extend_path\n"
        "__path__ = extend_path(__path__, __name__)\n",
        encoding="utf-8",
    )
    (fake_futureagi / "fi" / "utils" / "__init__.py").write_text("", encoding="utf-8")
    (fake_futureagi / "fi" / "utils" / "errors.py").write_text(
        "class MissingAuthError(Exception):\n    pass\n"
        "class InvalidAuthError(Exception):\n    pass\n",
        encoding="utf-8",
    )

    script = (
        "from fi.utils.errors import MissingAuthError as FutureAGIMissingAuthError\n"
        "from fi.evals.errors import InvalidAuthError, MissingAuthError, SDKException\n"
        "from fi.evals.evaluator import Evaluator\n"
        "from fi.evals.protect import Protect\n"
        "assert MissingAuthError is not FutureAGIMissingAuthError\n"
        "try:\n"
        "    Evaluator()\n"
        "except MissingAuthError as exc:\n"
        "    assert type(exc) is MissingAuthError and isinstance(exc, SDKException)\n"
        "else:\n"
        "    raise AssertionError('Evaluator() did not raise MissingAuthError')\n"
        "try:\n"
        "    Protect()\n"
        "except InvalidAuthError as exc:\n"
        "    assert type(exc) is InvalidAuthError and isinstance(exc, SDKException)\n"
        "else:\n"
        "    raise AssertionError('Protect() did not raise InvalidAuthError')\n"
    )

    for order in ([str(fake_futureagi), str(SRC_DIR)], [str(SRC_DIR), str(fake_futureagi)]):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env={"PYTHONPATH": f"{order[0]}:{order[1]}", "PATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed for order {order}: {proc.stderr}"


def test_base_processor_imports_cleanly_without_opentelemetry():
    """Importing fi.evals.otel.processors.base succeeds when opentelemetry is absent."""
    script = (
        "import sys\n"
        "from importlib.abc import MetaPathFinder\n"
        "class _BlockOTel(MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'opentelemetry' or fullname.startswith('opentelemetry.'):\n"
        "            raise ImportError('blocked opentelemetry for test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockOTel())\n"
        "from fi.evals.otel.processors.base import BaseSpanProcessor, OTEL_AVAILABLE, SpanProcessor\n"
        "assert OTEL_AVAILABLE is False\n"
        "assert SpanProcessor is not object\n"
        "class _Concrete(BaseSpanProcessor):\n"
        "    def on_end(self, span):\n"
        "        pass\n"
        "proc = _Concrete()\n"
        "proc.on_start(None)\n"
        "proc._on_ending(None)\n"
        "assert proc.force_flush() is True\n"
        "proc.shutdown()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env={"PYTHONPATH": str(SRC_DIR), "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_conditional_processor_does_not_fall_through_when_matched_delegate_raises():
    """If the matched delegate raises in _on_ending or on_end, later delegates/default must not run."""
    calls: list[str] = []

    class _RaisingProcessor(BaseSpanProcessor):
        def _on_ending(self, span):
            calls.append("A.ending")
            raise RuntimeError("A ending failed")

        def on_end(self, span):
            calls.append("A.end")
            raise RuntimeError("A end failed")

    class _FallbackProcessor(BaseSpanProcessor):
        def _on_ending(self, span):
            calls.append("B.ending")

        def on_end(self, span):
            calls.append("B.end")

    proc_a = _RaisingProcessor()
    proc_b = _FallbackProcessor()
    conditional = ConditionalProcessor(
        conditions=[
            (lambda _s: True, proc_a),
            (lambda _s: True, proc_b),
        ],
        default=proc_b,
    )

    conditional._on_ending(object())
    conditional.on_end(object())

    assert calls == ["A.ending", "A.end"]


def test_filtering_span_processor_force_flush_handles_none_and_errors():
    """FilteringSpanProcessor.force_flush treats None as True and catches delegate errors."""

    class _NoneFlushDelegate(BaseSpanProcessor):
        def on_end(self, span):
            pass

        def force_flush(self, timeout_millis: int = 30000):
            return None

    class _FalseFlushDelegate(BaseSpanProcessor):
        def on_end(self, span):
            pass

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return False

    class _RaisingFlushDelegate(BaseSpanProcessor):
        def on_end(self, span):
            pass

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            raise RuntimeError("flush boom")

    assert FilteringSpanProcessor(lambda _s: True, delegate=None).force_flush() is True
    assert FilteringSpanProcessor(lambda _s: True, delegate=_NoneFlushDelegate()).force_flush() is True
    assert FilteringSpanProcessor(lambda _s: True, delegate=_FalseFlushDelegate()).force_flush() is False
    assert FilteringSpanProcessor(lambda _s: True, delegate=_RaisingFlushDelegate()).force_flush() is False
