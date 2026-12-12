"""Real SDK tool evidence remains local when the app disables SDK tracing."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("disabled", ["global", "run", "enabled"])
def test_sdk_runner_tools_with_disabled_tracing(tmp_path, disabled):
    pytest.importorskip("agents")
    hook = tmp_path / "hook"
    hook.mkdir()
    source = Path(__file__).resolve().parents[2] / "src/fi/alk/harness"
    for name in ("simulation_mark_bootstrap.py", "simulation_worker_events.py"):
        shutil.copy2(source / name, hook / name)
    shutil.copy2(source / "livekit_tool_trace_bootstrap.py", hook / "sitecustomize.py")
    script = tmp_path / "sdk_app.py"
    script.write_text(SCRIPT)
    trace = tmp_path / "tools.jsonl"
    result = subprocess.run(
        [sys.executable, str(script), disabled],
        env={
            **os.environ,
            "PYTHONPATH": str(hook),
            "HARNESS_TOOL_TRACE": str(trace),
            "ALK_TOOL_TRACE_BINDINGS": json.dumps([{
                "name": "read_balance", "module": "sdk_app", "callable": "read_balance"
            }]),
        },
        capture_output=True, text=True, timeout=60, check=False, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    assert len(rows) == 1
    assert rows[0]["name"] == "read_balance"
    assert rows[0]["arguments"] == {"employee": "EMP001"}
    assert json.loads(rows[0]["output"]) == {"days": 11}
    assert rows[0]["is_error"] is False
    assert result.stdout.strip() == "done"


SCRIPT = '''
import asyncio, json, sys
from agents import Agent, Runner, RunConfig, function_tool, set_tracing_disabled, set_trace_processors
from agents.models.interface import Model, ModelResponse
from agents.usage import Usage
from agents.tracing import TracingProcessor
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

mode = sys.argv[1]
class NoExport(TracingProcessor):
    def on_trace_start(self, trace): pass
    def on_trace_end(self, trace): pass
    def on_span_start(self, span):
        assert mode == 'enabled', 'Disabled SDK tracing was re-enabled'
    def on_span_end(self, span): pass
    def shutdown(self): pass
    def force_flush(self): pass
set_trace_processors([NoExport()])
set_tracing_disabled(mode == 'global')

class ScriptedModel(Model):
    async def get_response(self, **kwargs):
        inputs = kwargs['input']
        has_output = any(isinstance(item, dict) and item.get('type') == 'function_call_output' for item in inputs)
        if has_output:
            item = ResponseOutputMessage(id='msg_1', type='message', role='assistant', status='completed',
                content=[ResponseOutputText(type='output_text', text='done', annotations=[])])
        else:
            item = ResponseFunctionToolCall(id='fc_1', type='function_call', call_id='call_1',
                name='read_balance', arguments='{"employee":"EMP001"}')
        return ModelResponse(output=[item], usage=Usage(), response_id='resp_1')
    async def stream_response(self, **kwargs):
        raise NotImplementedError
        yield

def factory():
    @function_tool
    async def read_balance(employee: str) -> str:
        """Read the caller's balance."""
        assert employee == 'EMP001'
        return json.dumps({'days': 11})
    return read_balance
async def main():
    result = await Runner.run(Agent(name='Leave', model=ScriptedModel(), tools=[factory()]),
        'balance', run_config=RunConfig(tracing_disabled=mode == 'run'))
    print(result.final_output)
asyncio.run(main())
'''
