"""Tests for ALK-6 observe candidate generation, filtering, ranking, and V1-V4 transport."""

from __future__ import annotations

import asyncio
import http.server
import json
import threading
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from fi.alk.harness import observe
from fi.alk.harness.chat_transport import create_chat_wrapper
from fi.alk.harness.contract import (
    AgentContract,
    Runtime,
    RuntimeInterface,
    write_contract,
)
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.input_requests import InputPolicy, InputType, question_id
from fi.alk.harness.runtime_repair import apply_runtime_plan_patch
from fi.simulate.agent.wrapper import AgentInput


def _http_contract(
    *,
    command: list[str] | None = None,
    workdir: str = "",
    dockerfile: str = "",
    compose_file: str = "",
    service: str = "",
    content_type: str | None = None,
    request_template: dict[str, str] | None = None,
    headers_template: dict[str, str] | None = None,
) -> AgentContract:
    return AgentContract(
        agent="demo",
        one_liner="demo chat agent",
        modality="chat",
        runtime=Runtime(
            language="python",
            workdir=workdir,
            dockerfile=dockerfile,
            compose_file=compose_file,
            service=service,
            command=command or [],
            interface=RuntimeInterface(
                kind="http",
                protocol="json_template",
                port=8000,
                path="/chat",
                request_template=request_template
                if request_template is not None
                else {"message": "{{new_message_content}}"},
                response_path="reply",
                headers_template=headers_template or {},
                content_type=content_type,  # type: ignore[arg-type]
            ),
        ),
    )


def test_launch_candidates_ranking_order_and_cap(tmp_path: Path) -> None:
    (tmp_path / "Procfile").write_text(
        "web: uvicorn proc_app:app --port 8080\n", encoding="utf-8"
    )
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12\nCMD uvicorn docker_app:app --host 0.0.0.0 --port 9000\n",
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  api:\n    entrypoint: [python, -m, uvicorn]\n    command: [compose_app:app, --port, '7000']\n",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "scripts": {
                    "start": "node start.js --port 3000",
                    "serve": "node serve.js -p 4000",
                },
            }
        ),
        encoding="utf-8",
    )

    cands = observe.launch_candidates(tmp_path, _http_contract())
    assert len(cands) == observe.MAX_CANDIDATES == 4
    assert [c.label for c in cands] == [
        "procfile:web",
        "dockerfile:cmd",
        "compose:api",
        "package_json:start",
    ]
    assert [c.origin for c in cands] == [
        "Procfile",
        "Dockerfile",
        "docker-compose.yml",
        "package.json",
    ]
    # Fifth candidate (package_json:serve) is dropped by MAX_CANDIDATES=4 cap.
    assert cands[0].patch is not None
    assert cands[0].patch._kit_made is True
    assert cands[0].patch._observed is not None
    assert cands[0].patch._observed.fields == frozenset({"command"})
    assert cands[0].patch.runtime.command == [
        "uvicorn",
        "proc_app:app",
        "--port",
        "{{PORT_agent}}",
    ]
    assert cands[1].patch is not None
    assert cands[1].patch.runtime.command == [
        "uvicorn",
        "docker_app:app",
        "--host",
        "0.0.0.0",
        "--port",
        "{{PORT_agent}}",
    ]
    assert cands[2].patch is not None
    assert cands[2].patch.runtime.command == [
        "python",
        "-m",
        "uvicorn",
        "compose_app:app",
        "--port",
        "{{PORT_agent}}",
    ]
    assert cands[3].patch is not None
    assert cands[3].patch.runtime.command == [
        "node",
        "start.js",
        "--port",
        "{{PORT_agent}}",
    ]


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "node a.js && node b.js",
        "uvicorn app:app --port $PORT",
        "uvicorn app:app --port ${PORT}",
        "node `echo app.js`",
        "node app.js; echo pwn",
        "node app.js | tee out.log",
        "node app.js > out.log",
        "node $(echo app.js)",
        "npx serve dist",
        "bunx serve dist",
        "pnpx serve dist",
        "uvx uvicorn app:app",
        "pipx run uvicorn app:app",
        "uv tool run uvicorn app:app",
        "uv --quiet tool run uvicorn app:app",
        "sh -c 'node app.js'",
        "bash start.sh",
        "npm x serve",
        "npm exec -- serve",
        "npm create vite",
        "npm init -y",
        "pnpm dlx serve",
        "pnpm create vite",
        "yarn dlx serve",
        "yarn create vite",
        "bun x serve",
        "bun create vite",
        "corepack dlx serve",
        "corepack pnpm dlx serve",
        "corepack yarn dlx serve",
        "env PORT=8000 uvicorn app:app",
        "env -S 'uvicorn app:app --port 8000'",
        "/usr/bin/env python app.py",
        "timeout 30 uvicorn app:app",
        "nohup uvicorn app:app",
        "nice npx serve",
        "nice uvx cowsay",
        "stdbuf -oL npx serve",
        "xargs npx serve",
        "setsid uvicorn app:app",
        "tini -- npx serve",
        "exec npx serve",
        "time npx serve",
        "uv --color always tool run cowsay",
        "npm --loglevel silent exec cowsay",
        "pnpm --filter app dlx cowsay",
        "corepack pnpm --filter app dlx cowsay",
        "bundle exec npx serve",
        "bundle exec sh -c 'echo hi'",
        "exec uvicorn app:app",
        "npx.cmd serve dist",
        "python -c 'print(1)'",
        "node -e 'console.log(1)'",
    ],
)
def test_launch_candidates_drops_shell_meta_shell_heads_and_registry_execs(
    tmp_path: Path, bad_cmd: str
) -> None:
    (tmp_path / "Procfile").write_text(f"web: {bad_cmd}\n", encoding="utf-8")
    assert observe.launch_candidates(tmp_path, _http_contract()) == []


def test_launch_candidates_keeps_bundle_exec_commands(tmp_path: Path) -> None:
    (tmp_path / "Procfile").write_text(
        "web: bundle exec puma -C config/puma.rb -p 3000\n", encoding="utf-8"
    )
    (tmp_path / "Dockerfile").write_text(
        "FROM ruby:3.3\nCMD bundle exec rails server -p 3000\n", encoding="utf-8"
    )
    cands = observe.launch_candidates(tmp_path, _http_contract())
    assert [c.label for c in cands] == ["procfile:web", "dockerfile:cmd"]
    assert cands[0].patch is not None and cands[0].patch.runtime is not None
    assert list(cands[0].patch.runtime.command) == [
        "bundle",
        "exec",
        "puma",
        "-C",
        "config/puma.rb",
        "-p",
        "{{PORT_agent}}",
    ]
    assert cands[1].patch is not None and cands[1].patch.runtime is not None
    assert list(cands[1].patch.runtime.command) == [
        "bundle",
        "exec",
        "rails",
        "server",
        "-p",
        "{{PORT_agent}}",
    ]


def test_launch_candidates_port_substitutions(tmp_path: Path) -> None:
    (tmp_path / "Procfile").write_text(
        "web: gunicorn app:app --bind 0.0.0.0:8000\n", encoding="utf-8"
    )
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12\nCMD gunicorn app:app --bind=127.0.0.1:9000\n",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "start": "node server.js -p 3000",
                    "serve": "node serve.js --port=4000",
                }
            }
        ),
        encoding="utf-8",
    )

    cands = observe.launch_candidates(tmp_path, _http_contract())
    assert len(cands) == 4
    assert cands[0].patch is not None
    assert cands[0].patch.runtime.command == [
        "gunicorn",
        "app:app",
        "--bind",
        "0.0.0.0:{{PORT_agent}}",
    ]
    assert cands[1].patch is not None
    assert cands[1].patch.runtime.command == [
        "gunicorn",
        "app:app",
        "--bind",
        "127.0.0.1:{{PORT_agent}}",
    ]
    assert cands[2].patch is not None
    assert cands[2].patch.runtime.command == [
        "node",
        "server.js",
        "-p",
        "{{PORT_agent}}",
    ]
    assert cands[3].patch is not None
    assert cands[3].patch.runtime.command == [
        "node",
        "serve.js",
        "--port",
        "{{PORT_agent}}",
    ]


def test_launch_candidates_ignores_exec_form_dockerfile_cmd(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        'FROM python:3.12\nCMD ["uvicorn", "app:app", "--port", "8000"]\n',
        encoding="utf-8",
    )
    assert observe.launch_candidates(tmp_path, _http_contract()) == []


def test_entrypoint_candidates_filtering_and_cap(tmp_path: Path) -> None:
    policy = InputPolicy(enabled=True)
    reason = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=(
            "a.py",
            "b.py",
            "c.py",
            "d.py",
            "e.py",
            "a.py",
        ),
    )
    cands = observe.entrypoint_candidates(reason, policy, tmp_path)
    assert len(cands) == observe.MAX_CANDIDATES == 4
    expected_qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
    assert [c.answer for c in cands] == [
        (expected_qid, "a.py"),
        (expected_qid, "b.py"),
        (expected_qid, "c.py"),
        (expected_qid, "d.py"),
    ]

    # Single candidate or non-entrypoint reason yields nothing.
    single = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("only.py",),
    )
    assert observe.entrypoint_candidates(single, policy, tmp_path) == []

    other = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )
    assert observe.entrypoint_candidates(other, policy, tmp_path) == []


def test_request_shape_candidates_closed_v1_to_v4_and_validate_through_repair(
    tmp_path: Path,
) -> None:
    contract = _http_contract()
    assert observe.request_shape_candidates(contract, 200) == []
    assert observe.request_shape_candidates(contract, 404) == []
    assert observe.request_shape_candidates(contract, 500) == []

    cands = observe.request_shape_candidates(contract, 403)
    assert [c.label for c in cands] == [
        "v1_origin_referer",
        "v2_form_encoded",
        "v3_django_csrf",
        "v4_xsrf_token",
    ]
    assert all(c.origin == "harness" for c in cands)
    assert all(c.patch is not None and c.patch._kit_made for c in cands)

    # Every V1-V4 candidate passes apply_runtime_plan_patch end-to-end.
    for cand in cands:
        authoring = tmp_path / cand.label
        authoring.mkdir()
        contract_path = authoring / "contract.json"
        write_contract(contract, authoring)
        assert cand.patch is not None
        repaired = apply_runtime_plan_patch(
            tmp_path,
            contract_path,
            cand.patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
        )
        assert repaired.runtime is not None and repaired.runtime.interface is not None

    # V3 includes csrfmiddlewaretoken form field when V2 is active.
    form_contract = _http_contract(content_type="application/x-www-form-urlencoded")
    form_cands = observe.request_shape_candidates(form_contract, 403)
    v3 = next(c for c in form_cands if c.label == "v3_django_csrf")
    assert v3.patch is not None
    assert v3.patch.runtime.interface is not None
    assert v3.patch.runtime.interface.request_template["csrfmiddlewaretoken"] == (
        "{{csrftoken}}"
    )
    authoring_v3 = tmp_path / "v3_with_form"
    authoring_v3.mkdir()
    write_contract(form_contract, authoring_v3)
    repaired_v3 = apply_runtime_plan_patch(
        tmp_path,
        authoring_v3 / "contract.json",
        v3.patch,
        allowed_diagnostic_codes={"chat_ingress_failed"},
    )
    assert repaired_v3.runtime is not None and repaired_v3.runtime.interface is not None
    assert (
        repaired_v3.runtime.interface.request_template["csrfmiddlewaretoken"]
        == "{{csrftoken}}"
    )


def test_request_shape_v1_v2_v3_v4_work_against_live_local_http_server() -> None:
    """Prove V1 (Origin/Referer), V2 (form), V3 (Django CSRF cookie), and V4 (XSRF) work live."""
    seen: list[dict[str, object]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Set-Cookie", "csrftoken=django_csrf_123; Path=/")
            self.send_header("Set-Cookie", "XSRF-TOKEN=xsrf_tok_456; Path=/")
            self.end_headers()
            self.wfile.write(b"<html><body>ok</body></html>")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            ct = self.headers.get("Content-Type", "")
            seen.append(
                {
                    "path": self.path,
                    "origin": self.headers.get("Origin"),
                    "referer": self.headers.get("Referer"),
                    "content_type": ct,
                    "x_csrf": self.headers.get("X-CSRFToken"),
                    "x_xsrf": self.headers.get("X-XSRF-TOKEN"),
                    "cookie": self.headers.get("Cookie"),
                    "body": raw,
                }
            )
            if self.path == "/v1":
                if not (
                    self.headers.get("Origin", "").startswith("http://127.0.0.1:")
                    and self.headers.get("Referer", "").endswith("/")
                ):
                    self.send_response(403)
                    self.end_headers()
                    return
            elif self.path == "/v2":
                if "application/x-www-form-urlencoded" not in ct:
                    self.send_response(415)
                    self.end_headers()
                    return
                parsed = parse_qs(raw)
                if parsed.get("message") != ["hello"]:
                    self.send_response(422)
                    self.end_headers()
                    return
            elif self.path == "/v3":
                if self.headers.get("X-CSRFToken") != "django_csrf_123":
                    self.send_response(403)
                    self.end_headers()
                    return
            elif self.path == "/v4":
                if self.headers.get("X-XSRF-TOKEN") != "xsrf_tok_456":
                    self.send_response(403)
                    self.end_headers()
                    return

            payload = json.dumps({"reply": f"ok:{self.path}"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        agent_input = AgentInput(
            thread_id="t1",
            execution_id="e1",
            modality="text",
            scenario_name="s1",
            turn_index=0,
            messages=[{"role": "user", "content": "hello"}],
            new_message={"role": "user", "content": "hello"},
        )
        for path, label in (
            ("/v1", "v1_origin_referer"),
            ("/v2", "v2_form_encoded"),
            ("/v3", "v3_django_csrf"),
            ("/v4", "v4_xsrf_token"),
        ):
            base = _http_contract()
            assert base.runtime is not None and base.runtime.interface is not None
            base = base.model_copy(
                update={
                    "runtime": base.runtime.model_copy(
                        update={
                            "interface": base.runtime.interface.model_copy(
                                update={"path": path, "port": port}
                            )
                        }
                    )
                }
            )
            cand = next(
                c
                for c in observe.request_shape_candidates(base, 403)
                if c.label == label
            )
            assert cand.patch is not None
            wrapper = create_chat_wrapper(cand.patch.runtime.interface, base_url)
            resp = asyncio.run(wrapper.call(agent_input))
            assert resp.content == f"ok:{path}"
    finally:
        server.shutdown()
        server.server_close()
