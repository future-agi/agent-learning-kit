import json
import os
from pathlib import Path

import pytest

from fi.alk.harness.credentials import (
    RequirementKind,
    RequirementStatus,
    discover_credentials,
)
from fi.alk.harness.secrets import (
    CONTROLLER_CONNECTION_NAMES,
    client_name_reserved,
    controller_name_reserved,
    controller_owned_name,
    worker_environment,
)
from fi.simulate.runtime.spec import SecretRef


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _requirements(manifest):
    return {item.environment_name: item for item in manifest.requirements}


def test_generic_discovery_defers_template_only_secrets_but_keeps_strict_reads(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env.example").write_text(
        "OPENAI_API_KEY=\nTAVILY_API_KEY=\n", encoding="utf-8"
    )
    (tmp_path / "agent.py").write_text(
        "import os\nTOKEN = os.environ['REQUIRED_RUNTIME_TOKEN']\n", encoding="utf-8"
    )

    requirements = _requirements(
        discover_credentials(tmp_path, template_secrets_required=False)
    )

    assert requirements["OPENAI_API_KEY"].required is False
    assert requirements["TAVILY_API_KEY"].required is False
    assert requirements["REQUIRED_RUNTIME_TOKEN"].required is True


def test_discovers_python_livekit_agent_without_executing_it(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "agent.py",
        """
import os
from livekit import agents
LIVEKIT_KEY = os.environ["LIVEKIT_API_KEY"]
DEEPGRAM_KEY = os.getenv("DEEPGRAM_API_KEY")
PORT = os.getenv("PORT", "8080")
""",
    )
    _write(
        tmp_path,
        ".env.example",
        "LIVEKIT_API_SECRET=\nDATABASE_URL=postgres://generated\n",
    )

    manifest = discover_credentials(tmp_path)
    requirements = _requirements(manifest)

    assert "livekit" in manifest.detected_connectors
    assert requirements["LIVEKIT_URL"].status is RequirementStatus.MISSING
    assert requirements["LIVEKIT_API_KEY"].status is RequirementStatus.MISSING
    assert requirements["LIVEKIT_API_SECRET"].kind is RequirementKind.SECRET
    assert requirements["DEEPGRAM_API_KEY"].provider == "deepgram"
    assert requirements["DATABASE_URL"].status is RequirementStatus.HARNESS_PROVIDED
    assert "PORT" not in requirements


def test_livekit_sdk_implicit_credentials_are_discovered_without_getenv_calls(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        "from livekit.agents import AgentServer, cli\ncli.run_app(AgentServer())\n",
    )

    missing_manifest = discover_credentials(tmp_path)
    missing = _requirements(missing_manifest)
    configured = discover_credentials(
        tmp_path,
        provided_environment=["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
    )

    assert set(missing) == {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}
    assert missing["LIVEKIT_URL"].kind is RequirementKind.CONFIGURATION
    assert missing["LIVEKIT_API_KEY"].kind is RequirementKind.SECRET
    assert missing["LIVEKIT_API_SECRET"].kind is RequirementKind.SECRET
    assert configured.ready


def test_livekit_provider_sdk_credentials_are_discovered_from_constructor_use(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        """
from livekit.plugins import deepgram, google
stt = deepgram.STT(model="nova-3")
llm = google.LLM(model="gemini-2.5-flash", vertexai=True,
                 project=os.environ["GOOGLE_CLOUD_PROJECT"])
""",
    )

    missing_manifest = discover_credentials(tmp_path)
    missing = _requirements(missing_manifest)
    configured = discover_credentials(
        tmp_path,
        provided_environment=[
            "LIVEKIT_URL",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "DEEPGRAM_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            "GOOGLE_CLOUD_PROJECT",
        ],
    )

    assert missing["DEEPGRAM_API_KEY"].status is RequirementStatus.MISSING
    assert (
        missing["GOOGLE_APPLICATION_CREDENTIALS_JSON"].status
        is RequirementStatus.MISSING
    )
    assert missing["GOOGLE_CLOUD_PROJECT"].status is RequirementStatus.MISSING
    assert missing_manifest.credential_choices[0].options == [
        ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT"],
        ["GOOGLE_APPLICATION_CREDENTIALS_JSON", "GOOGLE_CLOUD_PROJECT"],
    ]
    assert configured.ready


def test_uploaded_google_json_satisfies_conventional_adc_path(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "agent.py",
        'credentials = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]\n',
    )

    manifest = discover_credentials(
        tmp_path, provided_environment=["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
    )

    assert manifest.ready
    assert (
        _requirements(manifest)["GOOGLE_APPLICATION_CREDENTIALS"].status
        is RequirementStatus.CONFIGURED
    )


def test_discovers_typescript_vapi_agent_and_marks_secret_reference_configured(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "src/index.ts",
        """
import Vapi from '@vapi-ai/server-sdk';
const key = process.env.VAPI_API_KEY;
const assistant = process.env.VAPI_ASSISTANT_ID;
""",
    )
    manifest = discover_credentials(
        tmp_path,
        secret_refs={
            "VAPI_API_KEY": SecretRef(
                manager="futureagi",
                key="customer-vapi-key",
                purpose="hosted voice agent connection",
            )
        },
    )
    requirements = _requirements(manifest)

    assert "vapi" in manifest.detected_connectors
    assert requirements["VAPI_API_KEY"].status is RequirementStatus.CONFIGURED
    assert requirements["VAPI_ASSISTANT_ID"].kind is RequirementKind.CONFIGURATION
    assert requirements["VAPI_ASSISTANT_ID"].status is RequirementStatus.MISSING


def test_discovers_twilio_compose_agent_and_respects_optional_defaults(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "docker-compose.yml",
        """
services:
  agent:
    image: example/twilio-agent
    environment:
      TWILIO_ACCOUNT_SID: ${TWILIO_ACCOUNT_SID:?required}
      TWILIO_AUTH_TOKEN: ${TWILIO_AUTH_TOKEN:?required}
      TWILIO_REGION: ${TWILIO_REGION:-us1}
      REDIS_URL: ${REDIS_URL:-redis://redis:6379}
""",
    )

    requirements = _requirements(discover_credentials(tmp_path))

    assert requirements["TWILIO_ACCOUNT_SID"].status is RequirementStatus.MISSING
    assert requirements["TWILIO_AUTH_TOKEN"].kind is RequirementKind.SECRET
    assert requirements["TWILIO_REGION"].status is RequirementStatus.OPTIONAL
    assert requirements["REDIS_URL"].status is RequirementStatus.HARNESS_PROVIDED


def test_plain_compose_substitution_is_optional_but_error_operator_is_required(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "compose.yml",
        """services:
  agent:
    image: example/agent
    environment:
      OPTIONAL_REGION: ${OPTIONAL_REGION}
      REQUIRED_TOKEN: ${REQUIRED_TOKEN:?supply token}
""",
    )

    requirements = _requirements(discover_credentials(tmp_path))

    assert requirements["OPTIONAL_REGION"].status is RequirementStatus.OPTIONAL
    assert requirements["REQUIRED_TOKEN"].status is RequirementStatus.MISSING


def test_compose_literal_environment_satisfies_runtime_read(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "compose.yml",
        """services:
  agent:
    build: .
    environment:
      CACHE_URL: redis://cache:6379/2
      REQUIRED_TOKEN: ${REQUIRED_TOKEN:?required}
""",
    )
    _write(tmp_path, "agent.py", "import os\nurl = os.environ['CACHE_URL']\n")

    requirements = _requirements(discover_credentials(tmp_path))

    assert requirements["CACHE_URL"].status is RequirementStatus.CONFIGURED
    assert requirements["REQUIRED_TOKEN"].status is RequirementStatus.MISSING


def test_discovery_ignores_dependencies_symlinks_and_large_files(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "node_modules/sdk/index.js", "process.env.STOLEN_TOKEN")
    _write(tmp_path, "large.py", "x" * 1_000_001 + "os.environ['LARGE_SECRET']")
    external = tmp_path / "external.txt"
    external.write_text("import os; os.environ['OUTSIDE_SECRET']", encoding="utf-8")
    (tmp_path / "linked.py").symlink_to(external)
    _write(tmp_path, "app.py", "import os; os.environ['REAL_API_KEY']")

    names = set(_requirements(discover_credentials(tmp_path)))

    assert names == {"REAL_API_KEY"}


def test_manifest_is_deterministic_and_contains_no_values(tmp_path: Path) -> None:
    _write(tmp_path, ".env.example", "OPENAI_API_KEY=\nMODEL_NAME=gpt-test\n")

    first = discover_credentials(tmp_path)
    second = discover_credentials(tmp_path)

    assert first == second
    encoded = first.model_dump_json()
    assert "gpt-test" not in encoded
    assert "OPENAI_API_KEY" in encoded


@pytest.mark.parametrize("filename", ["env.example", "env.sample", "env.template"])
def test_common_non_dot_env_templates_are_discovered(
    tmp_path: Path, filename: str
) -> None:
    _write(tmp_path, filename, "GOOGLE_API_KEY=[project]\nSAFE_MODE=true\n")

    requirements = _requirements(discover_credentials(tmp_path))

    assert requirements["GOOGLE_API_KEY"].status is RequirementStatus.MISSING
    assert requirements["GOOGLE_API_KEY"].kind is RequirementKind.SECRET
    assert requirements["SAFE_MODE"].status is RequirementStatus.OPTIONAL


@pytest.mark.parametrize(
    "placeholder", ["<api-key>", "{TOKEN}", "your-api-key", "replace_me", "CHANGEME"]
)
def test_template_placeholders_are_not_treated_as_working_defaults(
    tmp_path: Path, placeholder: str
) -> None:
    _write(tmp_path, ".env.example", f"OPENAI_API_KEY={placeholder}\n")

    requirement = _requirements(discover_credentials(tmp_path))["OPENAI_API_KEY"]

    assert requirement.required
    assert requirement.status is RequirementStatus.MISSING


def test_compose_interpolation_inside_env_value_is_not_a_compose_requirement(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "env.example",
        "PUBLIC_URL=https://voice.example/${AGENT_NAME}\n",
    )

    requirements = _requirements(discover_credentials(tmp_path))

    assert "AGENT_NAME" not in requirements
    assert requirements["PUBLIC_URL"].status is RequirementStatus.OPTIONAL


def test_source_constants_tests_and_declared_defaults_are_not_credentials(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        'INSTRUCTIONS = "be helpful"\nimport os\nTIMEOUT = os.environ["TIMEOUT"]\n',
    )
    _write(tmp_path, ".env.example", "TIMEOUT=5\n")
    _write(tmp_path, "tests/test_agent.py", "import os\nos.environ['TEST_TOKEN']\n")

    requirements = _requirements(discover_credentials(tmp_path))

    assert set(requirements) == {"TIMEOUT"}
    assert requirements["TIMEOUT"].status is RequirementStatus.OPTIONAL


def test_guarded_indexed_environment_access_is_optional(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "clock.py",
        'today = os.environ["HOTEL_TODAY"] if os.environ.get("HOTEL_TODAY") else date.today()\n',
    )

    requirement = _requirements(discover_credentials(tmp_path))["HOTEL_TODAY"]

    assert not requirement.required
    assert requirement.status is RequirementStatus.OPTIONAL


def test_environment_writes_and_quoted_reads_are_not_requirements(tmp_path: Path) -> None:
    _write(tmp_path, "config.py", '''
import os
os.environ["AUTH_JWT_SECRET"] = generated_secret
os.environ["DEERFLOW_REPLAY_FIXTURE"] = str(fixture)
os.environ["DEER_FLOW_EXTENSIONS_CONFIG_PATH"] = str(config_path)
# os.environ["COMMENT_API_KEY"]
example = 'os.environ["EXAMPLE_API_KEY"]'
token = os.environ["REQUIRED_RUNTIME_TOKEN"]
guarded_in_comment = os.environ["COMMENT_GUARD_TOKEN"]  # os.getenv("COMMENT_GUARD_TOKEN")
optional = os.getenv("OPTIONAL_API_KEY")
''')

    requirements = _requirements(discover_credentials(tmp_path))

    assert set(requirements) == {
        "REQUIRED_RUNTIME_TOKEN", "COMMENT_GUARD_TOKEN", "OPTIONAL_API_KEY"
    }
    assert requirements["REQUIRED_RUNTIME_TOKEN"].required
    assert requirements["COMMENT_GUARD_TOKEN"].required
    assert not requirements["OPTIONAL_API_KEY"].required


def test_environment_assignment_value_still_requires_its_read(tmp_path: Path) -> None:
    _write(tmp_path, "config.py", '''
os.environ["DESTINATION_TOKEN"] = os.environ["SOURCE_TOKEN"]
os.environ["APPENDED_TOKEN"] += "suffix"
''')

    requirements = _requirements(discover_credentials(tmp_path))

    assert set(requirements) == {"SOURCE_TOKEN", "APPENDED_TOKEN"}
    assert all(item.required for item in requirements.values())


def test_unparseable_python_keeps_conservative_indexed_requirements(tmp_path: Path) -> None:
    _write(tmp_path, "agent.py", 'token = os.environ["REQUIRED_TOKEN"]\nif (\n')

    requirement = _requirements(discover_credentials(tmp_path))["REQUIRED_TOKEN"]

    assert requirement.required


def test_blank_template_configuration_is_not_a_runtime_requirement(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        ".env.example",
        "TEMPERATURE=\nPROMPT_LABEL=\nOPENAI_API_KEY=\n",
    )

    requirements = _requirements(discover_credentials(tmp_path))

    assert requirements["TEMPERATURE"].status is RequirementStatus.OPTIONAL
    assert requirements["PROMPT_LABEL"].status is RequirementStatus.OPTIONAL
    assert requirements["OPENAI_API_KEY"].status is RequirementStatus.MISSING


def test_dependency_environment_directories_are_not_scanned(tmp_path: Path) -> None:
    _write(tmp_path, "agent.py", 'TOKEN = "not a credential"\n')
    for directory in ("venv", ".tox", ".nox"):
        _write(
            tmp_path,
            f"{directory}/lib/python/site-packages/vendor.py",
            'import os\nkey = os.environ["VENDOR_INTERNAL_API_KEY"]\n',
        )

    manifest = discover_credentials(tmp_path)

    assert "VENDOR_INTERNAL_API_KEY" not in _requirements(manifest)


def test_alk_runtime_namespace_is_platform_owned(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "provider.py",
        """
import os
context = os.environ["ALK_PROVIDER_CONTEXT"]
events = os.environ["ALK_EVENT_URL"]
tools = os.environ["ALK_TOOL_BASE_URL"]
output = os.environ["ALK_PROVIDER_OUTPUT"]
receipt = os.environ["ALK_PROVIDER_RECEIPT"]
""",
    )

    manifest = discover_credentials(tmp_path)

    assert manifest.ready
    assert not manifest.requirements


def test_explicit_llm_provider_makes_model_credentials_alternatives(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        """
import os
provider = os.getenv("LLM_PROVIDER") or "vertex"
project = os.getenv("GOOGLE_CLOUD_PROJECT")
credentials = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
if provider == "agentcc":
    key = os.environ["AGENTCC_API_KEY"]
""",
    )

    manifest = discover_credentials(
        tmp_path,
        provided_environment=[
            "LLM_PROVIDER",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            "GOOGLE_CLOUD_PROJECT",
        ],
    )

    assert manifest.ready
    assert manifest.credential_choices[0].options == [
        ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT"],
        ["AGENTCC_API_KEY"],
    ]


def test_google_model_auth_is_one_explicit_credential_choice(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "config.py",
        """
import os
api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
credentials = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
project = os.getenv("GOOGLE_CLOUD_PROJECT")
""",
    )

    missing = discover_credentials(tmp_path)
    configured = discover_credentials(tmp_path, provided_environment=["GEMINI_API_KEY"])

    assert not missing.ready
    assert missing.credential_choices[0].options == [
        ["GEMINI_API_KEY"],
        ["GOOGLE_API_KEY"],
        ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT"],
    ]
    assert configured.ready


def test_langchain_vertex_constructor_discovers_adc_consumed_by_sdk(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        """
import os
from langchain_google_genai import ChatGoogleGenerativeAI

provider = os.getenv("LLM_PROVIDER") or "vertex"
project = os.getenv("GOOGLE_CLOUD_PROJECT")
model = ChatGoogleGenerativeAI(
    model=os.getenv("MODEL_NAME") or "gemini-2.5-flash",
    project=project,
    vertexai=True,
)
if provider == "openai_compatible":
    key = os.getenv("AGENTCC_API_KEY") or os.getenv("OPENAI_API_KEY")
""",
    )

    missing = discover_credentials(tmp_path)
    configured = discover_credentials(
        tmp_path,
        provided_environment=[
            "LLM_PROVIDER",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            "GOOGLE_CLOUD_PROJECT",
        ],
    )

    assert not missing.ready
    assert configured.ready
    assert any(
        requirement.environment_name == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        and "sdk:langchain_google_genai.ChatGoogleGenerativeAI.vertex"
        in requirement.detected_from
        for requirement in configured.requirements
    )


def test_non_google_model_alternatives_do_not_form_google_auth_choice(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "agent.py",
        """
import os
provider = os.getenv("LLM_PROVIDER")
openai_key = os.getenv("OPENAI_API_KEY")
agentcc_key = os.getenv("AGENTCC_API_KEY")
""",
    )

    manifest = discover_credentials(tmp_path)

    assert manifest.credential_choices == []


@pytest.mark.parametrize(
    ("filename", "source", "connector", "required_name"),
    [
        (
            "voice.py",
            "import os\nimport pipecat\nkey = os.environ['CARTESIA_API_KEY']\n",
            "pipecat",
            "CARTESIA_API_KEY",
        ),
        (
            "mcp_agent.py",
            "import os\nfrom mcp import ClientSession\ntoken = os.environ['ANTHROPIC_API_KEY']\n",
            "mcp",
            "ANTHROPIC_API_KEY",
        ),
        (
            "retell.ts",
            "import Retell from 'retell-sdk';\nconst key = process.env.RETELL_API_KEY;\n",
            "retell",
            "RETELL_API_KEY",
        ),
        (
            "server.py",
            "import os\nfrom fastapi import FastAPI\nkey = os.environ['OPENAI_API_KEY']\n",
            "http",
            "OPENAI_API_KEY",
        ),
    ],
)
def test_agent_setup_compatibility_matrix(
    tmp_path: Path,
    filename: str,
    source: str,
    connector: str,
    required_name: str,
) -> None:
    _write(tmp_path, filename, source)

    manifest = discover_credentials(tmp_path)

    assert connector in manifest.detected_connectors
    assert _requirements(manifest)[required_name].status is RequirementStatus.MISSING


def test_explicit_scan_paths_exclude_unused_optional_integrations(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "compose.yml",
        "services:\n  api:\n    image: example/api\n"
        "    environment:\n      OPENAI_API_KEY: ${OPENAI_API_KEY:?required}\n",
    )
    _write(
        tmp_path,
        "optional/retell.py",
        "import os\nimport retell\nkey = os.environ['RETELL_API_KEY']\n",
    )

    manifest = discover_credentials(tmp_path, scan_paths=["compose.yml"])

    assert set(_requirements(manifest)) == {"OPENAI_API_KEY"}
    assert "retell" not in manifest.detected_connectors


# TH-9550: which names a job may put in the sandbox controller's environment.


@pytest.mark.parametrize(
    "name",
    [
        # One case per prefix.
        "ALK_SANDBOX_TOKEN",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONHOME",
        "PYTHONWARNINGS",
        "HARNESS_VOICE_RUNNER",
        "HARNESS_PLATFORM_WORKSPACE_ID",
        "FI_DEFAULT_MODEL",
        "AGENTCC_CLAUDE_MODEL_ALIAS",
        "DOCKER_CONFIG",
        "COMPOSE_FILE",
        "BUILDKIT_HOST",
        "BUILDX_CONFIG",
        "NODE_OPTIONS",
        "SIMULATOR_X",
        "ANTHROPIC_VERTEX_BASE_URL",
        "GOOGLE_API_KEY",
        "VERTEXAI_PROJECT",
        "GIT_SSH_COMMAND",
        "CLAUDE_CODE_ANYTHING",
        # One case per exact name.
        "LOCALDOMAIN",
        "RES_OPTIONS",
        "HOSTALIASES",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NO_PROXY",
        "GCONV_PATH",
        "BASH_ENV",
        "ENV",
        "SSLKEYLOGFILE",
        "OPENSSL_CONF",
        # Anything ending _proxy, in any case.
        "HTTPS_PROXY",
        "ALL_PROXY",
        "wss_proxy",
        "No_Proxy",
        "http_proxy",
        # Case and surrounding spaces do not bypass it.
        "pythonpath",
        " PYTHONPATH ",
        "\tld_preload\n",
        # The runner's own names, and a name only the worker allow-list holds.
        "HARNESS_PLATFORM_URL",
        "DOCKER_HOST",
        "TMPDIR",
        "CARTESIA_API_KEY",
    ],
)
def test_controller_name_reserved(name):
    assert controller_name_reserved(name)


@pytest.mark.parametrize(
    "name", ["LK_URL", "MY_SETTING", "OPENAI_API_KEY", "REMOTE_AGENT_ID", "VAPI_API_BASE_URL"]
)
def test_controller_name_not_reserved(name):
    assert not controller_name_reserved(name)


def test_no_controller_connection_name_is_reserved_or_inherited_from_the_host():
    assert len(CONTROLLER_CONNECTION_NAMES) == 17
    assert not [n for n in CONTROLLER_CONNECTION_NAMES if controller_name_reserved(n)]
    child = worker_environment(
        {},
        host_environment={name: "host-value" for name in CONTROLLER_CONNECTION_NAMES},
    )
    assert not set(child) & CONTROLLER_CONNECTION_NAMES


def test_worker_environment_never_lets_a_job_replace_or_add_a_host_name():
    child = worker_environment(
        {
            "PYTHONPATH": "/job",
            "HARNESS_PLATFORM_URL": "https://job.invalid",
            "LD_PRELOAD": "/job.so",
            "http_proxy": "http://job.invalid",
            "NO_PROXY": "job.invalid",
            "HOME": "/job-home",
            "LIVEKIT_URL": "wss://job.invalid",
        },
        host_environment={
            "PATH": "/bin",
            "PYTHONPATH": "/host",
            "HARNESS_PLATFORM_URL": "https://platform.invalid",
            "NO_PROXY": "host.invalid",
            "HOME": "/host-home",
        },
    )

    assert child["PYTHONPATH"] == "/host"
    assert child["HARNESS_PLATFORM_URL"] == "https://platform.invalid"
    assert child["NO_PROXY"] == "host.invalid"
    assert child["HOME"] == "/host-home"
    assert "LD_PRELOAD" not in child
    assert "http_proxy" not in child
    assert child["LIVEKIT_URL"] == "wss://job.invalid"


@pytest.mark.parametrize(
    "name",
    [
        "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "DOCKER_CONFIG", "COMPOSE_FILE",
        "BUILDKIT_HOST", "BUILDX_CONFIG", "GIT_SSH_COMMAND", "CLAUDE_CODE_X",
        "SSH_ASKPASS", "XDG_CONFIG_HOME", " ssh_askpass ", "xdg_config_home",
        "SSH_ASKPASS_REQUIRE", "XDG_DATA_HOME",
        "GODEBUG", "GLIBC_TUNABLES", "LOCPATH", "NLSPATH", "OPENSSL_MODULES", "OPENSSL_ENGINES",
        "BROWSER", "PYTHONWARNINGS", "PYTHONINSPECT", "CLAUDE_CONFIG_DIR",
        "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "DOCKER_HOST", "SSL_CERT_FILE",
        "SSL_CERT_DIR", "NO_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "LOCALDOMAIN", "RES_OPTIONS", "HOSTALIASES", "GCONV_PATH", "BASH_ENV", "ENV",
        "OPENSSL_CONF", "SSLKEYLOGFILE", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
        "PYTHONUSERBASE", "PYTHONBREAKPOINT", "PYTHONPLATLIBDIR", "NODE_OPTIONS",
        "NODE_PATH", "NODE_REPL_EXTERNAL_MODULE", "NODE_EXTRA_CA_CERTS",
        "NODE_TLS_REJECT_UNAUTHORIZED", "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
        "http_proxy", "HTTPS_PROXY", "wss_proxy", "No_Proxy",
        # Case and whitespace variants.
        " ld_preload ", "\tnode_options\n", "pythonpath", " Http_Proxy ", "bash_env",
    ],
)
def test_client_name_reserved(name):
    assert client_name_reserved(name)
    assert controller_name_reserved(name)


@pytest.mark.parametrize(
    "name",
    [
        "HARNESS_VOICE_RUNNER", "ALK_SANDBOX_TOKEN", "AGENTCC_API_KEY", "FI_API_KEY",
        "SIMULATOR_X", "ANTHROPIC_VERTEX_BASE_URL", "GOOGLE_API_KEY", "VERTEXAI_PROJECT",
        "PYTHONUNBUFFERED", "NODE_ENV", "DOCKER_HOST", "HARNESS_PLATFORM_URL",
        "CARTESIA_API_KEY", "GOOGLE_CLOUD_PROJECT", " harness_voice_runner ", "alk_x",
    ],
)
def test_controller_owned_name(name):
    assert controller_owned_name(name)
    assert controller_name_reserved(name)


@pytest.mark.parametrize("name", ["NODE_ENV", "PYTHONUNBUFFERED", " node_env ", "MY_SETTING", "LK_URL"])
def test_client_name_reserved_passes_ordinary_runtime_settings(name):
    assert not client_name_reserved(name)


@pytest.mark.parametrize("name", ["LD_PRELOAD", "http_proxy", "GIT_SSH_COMMAND", "MY_SETTING", "LK_URL", "DEEPGRAM_API_KEY"])
def test_controller_owned_name_leaves_client_and_neutral_names(name):
    assert not controller_owned_name(name)
def _agents_repo(root, files):
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
    return root


def _required(manifest):
    return {item.environment_name: item.required for item in manifest.requirements}


def test_shared_code_the_folder_imports_requires_its_values(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "common/__init__.py": "",
            "common/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "from common import llm\n",
            "agents/b/agent.py": 'import os\nKEY = os.environ["B_ONLY_API_KEY"]\n',
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["SHARED_API_KEY"] is True
    assert required["B_ONLY_API_KEY"] is False


def test_imports_are_followed_past_the_first_file(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "common/first.py": "from . import second\n",
            "common/second.py": 'import os\nKEY = os.environ["DEEP_API_KEY"]\n',
            "agents/a/agent.py": "import common.first\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["DEEP_API_KEY"] is True


def test_a_siblings_connector_requires_nothing(tmp_path):
    root = _agents_repo(
        tmp_path, {"agents/a/agent.py": "x = 1\n", "agents/b/agent.py": "import livekit\n"}
    )
    with_folder = discover_credentials(root, agent_subfolder="agents/a")
    without = discover_credentials(root)

    assert with_folder.detected_connectors == []
    assert without.detected_connectors != []


def test_no_folder_keeps_every_hit_required(tmp_path):
    root = _agents_repo(
        tmp_path, {"agents/b/agent.py": 'import os\nKEY = os.environ["B_ONLY_API_KEY"]\n'}
    )

    assert _required(discover_credentials(root))["B_ONLY_API_KEY"] is True


@pytest.mark.parametrize(
    "line",
    [
        'import { llm } from "../../packages/shared/llm";',
        'const llm = require("../../packages/shared/llm.ts");',
        'const llm = await import("../../packages/shared/llm");',
        'import { llm } from "packages/shared/llm";',
    ],
)
def test_shared_scripts_the_folder_imports_require_their_values(tmp_path, line):
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/llm.ts": "export const key = process.env.SHARED_API_KEY;\n",
            "packages/other/x.ts": "export const key = process.env.OTHER_API_KEY;\n",
            "agents/a/index.ts": f"{line}\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["SHARED_API_KEY"] is True
    assert required["OTHER_API_KEY"] is False


def test_a_script_import_reaches_an_index_and_a_compiled_name(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "lib/index.ts": 'export * from "./real.js";\n',
            "lib/real.ts": "export const key = process.env.REAL_API_KEY;\n",
            "agents/a/index.js": 'import "../../lib";\n',
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["REAL_API_KEY"] is True


@pytest.mark.parametrize(
    "manifest",
    [
        {"main": "lib/llm.js"},
        {"main": "./lib/llm"},
        {"exports": "./lib/llm.js"},
        {"exports": {".": "./lib/llm.js"}},
        # require() of a folder reads main alone: it comes first, though exports is set.
        {"exports": "./lib/other.js", "main": "lib/llm.js"},
        # Without a main or an index that resolves, exports is tried.
        {"exports": "./lib/llm.js", "main": "missing.js"},
        {"exports": "./lib/llm.js", "main": 3},
    ],
)
def test_a_package_folder_is_entered_through_its_package_json(tmp_path, manifest):
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/package.json": json.dumps(manifest),
            "packages/shared/lib/llm.js": "export const key = process.env.SHARED_API_KEY;\n",
            "agents/a/index.js": 'const shared = require("../../packages/shared");\n',
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["SHARED_API_KEY"] is True


@pytest.mark.parametrize("sub", [None, "agents/a"], ids=["whole-repo", "folder"])
def test_a_package_main_is_required_though_exports_is_set(tmp_path, sub):
    # Node's require() of a folder by path reads only "main"; "exports" is for a name found in
    # node_modules. The whole-repo build and the folder build agree.
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/package.json": json.dumps({"exports": "./lib/esm.mjs", "main": "lib/cjs.js"}),
            "packages/shared/lib/esm.mjs": "export const k = process.env.ESM_API_KEY;\n",
            "packages/shared/lib/cjs.js": "module.exports = process.env.CJS_API_KEY;\n",
            "agents/a/index.js": "const shared = require('../../packages/shared');\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder=sub))

    assert required["CJS_API_KEY"] is True
    if sub:
        assert required["ESM_API_KEY"] is False


@pytest.mark.parametrize(
    "manifest", [{"main": 3}, {"main": ["lib/llm.js"]}, {"exports": {"import": "./lib/llm.js"}}, [1], "x"]
)
def test_a_package_entry_that_is_not_a_string_falls_back_to_the_index(tmp_path, manifest):
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/package.json": json.dumps(manifest),
            "packages/shared/index.js": "export const key = process.env.INDEX_API_KEY;\n",
            "packages/shared/lib/llm.js": "export const key = process.env.SHARED_API_KEY;\n",
            "agents/a/index.js": 'const shared = require("../../packages/shared");\n',
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["INDEX_API_KEY"] is True
    assert required["SHARED_API_KEY"] is False


def test_a_package_entry_that_does_not_resolve_falls_back_to_the_index(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/package.json": '{"main": "lib/missing.js"}',
            "packages/shared/index.js": "export const key = process.env.INDEX_API_KEY;\n",
            "agents/a/index.js": 'const shared = require("../../packages/shared");\n',
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["INDEX_API_KEY"] is True


@pytest.mark.parametrize("sub", [None, "agents/a"], ids=["whole-repo", "folder"])
def test_a_package_main_that_does_not_resolve_falls_back_to_the_index_before_exports(tmp_path, sub):
    # Node's require() of a folder by path loads its index when main is missing, and never reads
    # exports: the whole-repo build and the folder build agree.
    root = _agents_repo(
        tmp_path,
        {
            "packages/shared/package.json": json.dumps({"main": "missing.js", "exports": "./lib/llm.js"}),
            "packages/shared/index.js": "export const key = process.env.INDEX_API_KEY;\n",
            "packages/shared/lib/llm.js": "export const key = process.env.SHARED_API_KEY;\n",
            "agents/a/index.js": 'const shared = require("../../packages/shared");\n',
        },
    )

    required = _required(discover_credentials(root, agent_subfolder=sub))

    assert required["INDEX_API_KEY"] is True
    if sub:
        assert required["SHARED_API_KEY"] is False


def _ts_monorepo(tmp_path, main):
    return _agents_repo(
        tmp_path,
        {
            "package.json": json.dumps({"workspaces": ["agents/*", "packages/*"]}),
            "agents/a/package.json": json.dumps({"name": "a"}),
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps(
                {"name": "shared", "main": main, "dependencies": {"puppeteer": "^23.0.0"}}
            ),
            "packages/shared/src/index.ts": (
                "import puppeteer from 'puppeteer';\n"
                "export const k = process.env.SHARED_API_KEY;\n"
            ),
        },
    )


@pytest.mark.parametrize(
    "main",
    [
        "dist/index.js",
        "./build/index.js",
        "out/index.js",
        # Dileep, #225 (4598392979): the dual build, `tsc --outDir dist/cjs` from src/index.ts.
        "dist/cjs/index.js",
        "dist/esm/index.js",
        # Check of 35d83711 (L1, L2): every flavour folder, tshy's `commonjs` included.
        *(
            f"dist/{folder}/index.js"
            for folder in (
                "mjs", "es", "umd", "browser", "node",
                "commonjs", "module", "esnext", "es6", "es2015", "esm5",
            )
        ),
        # Rollup's flavoured name for the same src/index.ts.
        "dist/index.esm.js",
        # Check of e94c4640 (L1, L2): other bundlers' flavours, and flavours stacked.
        "dist/index.es.js",
        "dist/index.modern.js",
        "dist/index.bundle.js",
        "dist/index.esm.min.js",
        "dist/index.umd.min.js",
    ],
)
def test_a_package_main_in_an_uncommitted_build_folder_is_found_in_src(tmp_path, main):
    # Dileep, #225 (4596906756): the usual TypeScript monorepo shape. `main` points at build
    # output that isn't committed; the code is in src/. The whole-repo build and the folder
    # build agree, and the browser check sees what the package imports.
    from fi.alk.harness.agent_type_check import browser_tools_in_agent

    root = _ts_monorepo(tmp_path, main)

    assert _required(discover_credentials(root))["SHARED_API_KEY"] is True
    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["SHARED_API_KEY"] is True
    assert "puppeteer" in browser_tools_in_agent(root, "agents/a")


@pytest.mark.parametrize(
    "main, source",
    [
        ("dist/worker.js", "src/worker.ts"),
        ("dist/worker.mjs", "src/worker.ts"),
        ("dist/worker.cjs", "src/worker.ts"),
        ("dist/src/worker.js", "src/worker.ts"),
        ("dist/cjs/worker.js", "src/worker.ts"),
        ("dist/esm/worker.mjs", "src/worker.ts"),
        # Dileep, #225 (4598392989): one suffix is dropped, not two.
        ("dist/app.module.js", "src/app.module.ts"),
        # Dileep, #225 (4599009866): tsc with rootDir `.` writes server/index.ts to
        # dist/server/index.js; src/index.ts is another module.
        ("dist/server/index.js", "server/index.ts"),
        ("dist/lib/worker.js", "lib/worker.ts"),
        # Check of 35d83711 (L2): the package's own path after a flavour folder is dropped.
        ("dist/cjs/server/index.js", "server/index.ts"),
    ],
)
def test_a_build_entry_that_is_not_the_index_finds_its_own_source(tmp_path, main, source):
    # Change review of 646c8c96 (M1): the entry's own source, never an unrelated src/index.
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": main}),
            f"packages/shared/{source}": "export const k = process.env.WORKER_API_KEY;\n",
            "packages/shared/src/index.ts": "export const i = process.env.INDEX_API_KEY;\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["WORKER_API_KEY"] is True
    assert required["INDEX_API_KEY"] is False


@pytest.mark.parametrize("main", ["dist/server/index.js", "dist/utils/worker.js"])
def test_a_nested_build_entry_takes_no_source_from_another_folder(tmp_path, main):
    # Dileep, #225 (4599009866): only a build flavour's folder (dist/cjs, dist/esm, ...) is
    # dropped; dist/server/index.js never stands for src/index.ts.
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": main}),
            "packages/shared/src/index.ts": "export const i = process.env.INDEX_API_KEY;\n",
            "packages/shared/src/worker.ts": "export const w = process.env.WORKER_API_KEY;\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["INDEX_API_KEY"] is False
    assert required["WORKER_API_KEY"] is False


def test_a_build_entry_with_no_source_of_its_own_takes_no_other_file(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": "dist/cjs/worker.js"}),
            "packages/shared/src/index.ts": "export const i = process.env.INDEX_API_KEY;\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["INDEX_API_KEY"] is False


@pytest.mark.parametrize("main", ["dist/app.module.js", "dist/esm/app.module.js"])
def test_a_dotted_build_entry_takes_its_own_source_not_a_shorter_name(tmp_path, main):
    # Dileep, #225 (4598392989): dist/app.module.js was looked up as src/app.ts.
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": main}),
            "packages/shared/src/app.module.ts": "export const k = process.env.MODULE_API_KEY;\n",
            "packages/shared/src/app.ts": "export const a = process.env.APP_API_KEY;\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["MODULE_API_KEY"] is True
    assert required["APP_API_KEY"] is False


def test_a_dotted_build_entry_with_no_source_of_its_own_takes_no_shorter_name(tmp_path):
    # Only a build flavour (`.esm`, `.cjs`, `.umd`, `.min`) is dropped to find the source:
    # dist/app.module.js never stands for src/app.ts.
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": "dist/app.module.js"}),
            "packages/shared/src/app.ts": "export const a = process.env.APP_API_KEY;\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["APP_API_KEY"] is False


@pytest.mark.parametrize(
    "main, own, other",
    [
        # Check of e94c4640 (L3): the exact path comes before the dual build's folder dropped...
        ("dist/cjs/worker.js", "src/cjs/worker.ts", "src/worker.ts"),
        # ...and the exact name before a flavour dropped.
        ("dist/index.esm.js", "src/index.esm.ts", "src/index.ts"),
        # Check of 35d83711 (L2): src/ before the package's own path.
        ("dist/server/index.js", "src/server/index.ts", "server/index.ts"),
    ],
)
def test_a_build_entry_takes_its_exact_source_before_a_fallback(tmp_path, main, own, other):
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": main}),
            f"packages/shared/{own}": "export const k = process.env.OWN_API_KEY;\n",
            f"packages/shared/{other}": "export const o = process.env.OTHER_API_KEY;\n",
        },
    )

    required = _required(discover_credentials(root, agent_subfolder="agents/a"))

    assert required["OWN_API_KEY"] is True
    assert required["OTHER_API_KEY"] is False


def test_a_build_folder_main_is_entered_through_src_index(tmp_path):
    # Change review of 646c8c96 (L1): "main": "dist", a folder.
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/src/index.ts": "import { k } from '../../../packages/shared';\n",
            "packages/shared/package.json": json.dumps({"name": "shared", "main": "dist"}),
            "packages/shared/src/index.ts": "export const k = process.env.SHARED_API_KEY;\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["SHARED_API_KEY"] is True


@pytest.mark.parametrize("make", ["link", "fifo"])
def test_the_import_walk_does_not_read_a_link_or_a_pipe(tmp_path, make):
    from fi.alk.harness.credentials import imported_by_agent

    root = _agents_repo(tmp_path, {"agents/a/agent.py": "x = 1\n"})
    target = root / "agents" / "a" / "x.py"
    if make == "link":
        target.symlink_to("/dev/zero")
    else:
        os.mkfifo(target)

    assert imported_by_agent(root, "agents/a") == frozenset()


def test_the_import_walk_does_not_follow_a_link_out_or_read_an_oversized_file(tmp_path):
    from fi.alk.harness import credentials

    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n")
    root = _agents_repo(
        tmp_path / "repo",
        {
            "common/big.py": "#" * (credentials._MAX_FILE_BYTES + 1),
            "agents/a/agent.py": "import common.big\nimport linked\n",
        },
    )
    (root / "linked.py").symlink_to(outside)

    assert credentials.imported_by_agent(root, "agents/a") == frozenset()


@pytest.mark.parametrize(
    "budget, stopped",
    [
        ({}, False),
        ({"_MAX_WALK_IMPORTS": 1}, True),
        # The folder's own two files, then nothing left for common/llm.py.
        ({"_MAX_FILES": 2}, True),
        ({"_MAX_WALK_BYTES": 1}, True),
    ],
    ids=["none", "names", "files", "bytes"],
)
def test_the_import_walk_says_when_a_limit_stopped_it(tmp_path, monkeypatch, caplog, budget, stopped):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "common/__init__.py": "",
            "common/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "import nowhere\nimport common.llm\n",
            # Read first, so a limit on names leaves no file waiting: only the cut says so.
            "agents/a/aaa.py": "x = 1\n",
        },
    )
    for name, value in budget.items():
        monkeypatch.setattr(credentials, name, value)
    said: list[bool] = []

    credentials.imported_by_agent(root, "agents/a", stopped=said)
    with caplog.at_level("WARNING", logger="fi.alk.harness.credentials"):
        manifest = credentials.discover_credentials(root, agent_subfolder="agents/a")

    assert said == [stopped]
    # The key in the file it didn't reach is optional, and the manifest says the scan was cut.
    assert manifest.truncated is stopped
    assert ("stopped at its limits" in caplog.text) is stopped


def test_the_import_walk_stops_at_the_file_limit(tmp_path, monkeypatch):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "common/one.py": "import common.two\n",
            "common/two.py": "x = 1\n",
            "agents/a/agent.py": "import common.one\n",
        },
    )
    monkeypatch.setattr(credentials, "_MAX_FILES", 1)

    assert credentials.imported_by_agent(root, "agents/a") == frozenset({(root / "common/one.py").resolve()})


_STRICT_COMPOSE = "services:\n  billing:\n    environment:\n      STRIPE_SECRET_KEY: ${STRIPE_SECRET_KEY:?}\n"


def test_a_root_compose_file_requires_nothing_unless_it_is_named(tmp_path):
    root = _agents_repo(
        tmp_path, {"docker-compose.yml": _STRICT_COMPOSE, "agents/a/agent.py": "x = 1\n"}
    )

    unnamed = discover_credentials(root, agent_subfolder="agents/a")
    named = discover_credentials(
        root, agent_subfolder="agents/a", agent_compose_file="docker-compose.yml"
    )

    assert _required(unnamed)["STRIPE_SECRET_KEY"] is False
    assert _required(named)["STRIPE_SECRET_KEY"] is True


def test_a_compose_file_in_the_folder_is_the_agents(tmp_path):
    root = _agents_repo(tmp_path, {"agents/a/docker-compose.yml": _STRICT_COMPOSE})

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["STRIPE_SECRET_KEY"] is True


@pytest.mark.parametrize(
    "line",
    [
        "import" + " " * 400_000 + "y",
        "import(" + " " * 400_000 + "y",
        "require(" + " " * 400_000 + "y",
        "from" + " " * 400_000 + "y",
        "import type" + " " * 400_000 + "y",
        "import " * 100_000,
        "import type a " * 40_000,
    ],
    ids=["import", "import-call", "require", "from", "type", "repeated", "repeated-type"],
)
def test_an_odd_script_keeps_the_import_walk_quick(tmp_path, line):
    import time

    from fi.alk.harness.credentials import imported_by_agent

    root = _agents_repo(tmp_path, {"agents/a/x.js": line})
    started = time.monotonic()

    imported_by_agent(root, "agents/a")

    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("routes.js", 'const note = from "/";\n'),
        ("routes.ts", 'const url = from "";\nconst other = require("\\0");\n'),
        ("deep.py", "from " + "." * 40 + " import x\n"),
        ("deep2.py", "from " + "." * 40 + "pkg import x\n"),
    ],
)
def test_one_odd_import_does_not_stop_the_walk(tmp_path, name, body):
    from fi.alk.harness.credentials import imported_by_agent

    root = _agents_repo(
        tmp_path,
        {
            "common/llm.py": "x = 1\n",
            f"agents/a/{name}": body,
            "agents/a/agent.py": "import common.llm\n",
        },
    )

    assert (root / "common/llm.py").resolve() in imported_by_agent(root, "agents/a")


def test_an_import_runs_the_packages_above_it(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "pkg/__init__.py": "from . import config\n",
            "pkg/config.py": 'import os\nKEY = os.environ["PACKAGE_API_KEY"]\n',
            "pkg/mod.py": "x = 1\n",
            "agents/a/agent.py": "from pkg.mod import x\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["PACKAGE_API_KEY"] is True


def test_a_siblings_default_does_not_clear_the_agents_requirement(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/agent.py": 'import os\nNAME = os.environ["MODEL_NAME"]\n',
            "agents/b/.env.example": "MODEL_NAME=gpt-4o\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["MODEL_NAME"] is True


@pytest.mark.parametrize(
    "line",
    [
        '// import { key } from "../b/llm";',
        '/* const key = require("../b/llm"); */',
        'import type { Key } from "../b/llm";',
    ],
)
def test_a_comment_or_a_type_import_is_not_followed(tmp_path, line):
    root = _agents_repo(
        tmp_path,
        {
            "agents/a/ui.ts": f"{line}\n",
            "agents/b/llm.ts": "export const key = process.env.BILLING_API_KEY;\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["BILLING_API_KEY"] is False


def test_a_byte_order_mark_does_not_hide_a_files_imports(tmp_path):
    root = _agents_repo(
        tmp_path,
        {
            "common/llm.py": 'import os\nKEY = os.environ["SHARED_API_KEY"]\n',
            "agents/a/agent.py": "\ufeffimport common.llm\n",
        },
    )

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["SHARED_API_KEY"] is True


def test_the_file_limit_reads_the_agents_files_first(tmp_path, monkeypatch):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "aaa/one.py": "x = 1\n",
            "aaa/two.py": "x = 1\n",
            "agents/a/agent.py": 'import os\nKEY = os.environ["A_ONLY_API_KEY"]\n',
        },
    )
    monkeypatch.setattr(credentials, "_MAX_FILES", 1)

    assert _required(discover_credentials(root, agent_subfolder="agents/a"))["A_ONLY_API_KEY"] is True


def test_the_same_import_many_times_counts_once_against_the_budget(tmp_path):
    from fi.alk.harness.credentials import _MAX_WALK_IMPORTS, imported_by_agent

    body = 'import"./gone";' * (_MAX_WALK_IMPORTS + 1) + 'import"../../common/real";'
    root = _agents_repo(
        tmp_path,
        {
            "common/real.js": 'import "./deep";\n',
            "common/deep.js": "export const x = 1;\n",
            "agents/a/x.js": body,
        },
    )

    assert (root / "common/deep.js").resolve() in imported_by_agent(root, "agents/a")


def test_the_import_walk_stops_at_its_byte_budget(tmp_path, monkeypatch):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "common/one.py": "import common.two\n",
            "common/two.py": "x = 1\n",
            "agents/a/agent.py": "import common.one\n",
        },
    )
    monkeypatch.setattr(credentials, "_MAX_WALK_BYTES", 1)

    assert credentials.imported_by_agent(root, "agents/a") == frozenset(
        {(root / "common/one.py").resolve()}
    )


def test_the_import_walk_stops_at_its_import_budget(tmp_path, monkeypatch):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "common/one.py": "import common.two\n",
            "common/two.py": "x = 1\n",
            "agents/a/agent.py": "import common.one\n",
        },
    )
    monkeypatch.setattr(credentials, "_MAX_WALK_IMPORTS", 1)

    assert credentials.imported_by_agent(root, "agents/a") == frozenset(
        {(root / "common/one.py").resolve()}
    )


def test_the_walk_reads_the_folders_own_files_before_a_chain(tmp_path, monkeypatch):
    from fi.alk.harness import credentials

    root = _agents_repo(
        tmp_path,
        {
            "agents/a/agent.py": "import common.web\n",
            "agents/a/zz.py": "import chain.one\n",
            "chain/one.py": "import chain.two\n",
            "chain/two.py": "import chain.three\n",
            "chain/three.py": "x = 1\n",
            "common/web.py": "import common.deep\n",
            "common/deep.py": "x = 1\n",
        },
    )
    monkeypatch.setattr(credentials, "_MAX_WALK_IMPORTS", 3)

    assert (root / "common/deep.py").resolve() in credentials.imported_by_agent(root, "agents/a")


def test_the_walk_prefers_the_folders_copy_of_a_module(tmp_path):
    from fi.alk.harness.credentials import imported_by_agent

    root = _agents_repo(
        tmp_path,
        {
            "agents/a/agent.py": "import shared\n",
            "agents/a/shared.py": "x = 1\n",
            "shared.py": "x = 1\n",
        },
    )

    found = imported_by_agent(root, "agents/a")

    assert (root / "agents/a/shared.py").resolve() in found
    assert (root / "shared.py").resolve() not in found


def test_an_odd_script_import_does_not_stop_the_files_other_imports(tmp_path):
    from fi.alk.harness.credentials import imported_by_agent

    root = _agents_repo(
        tmp_path,
        {
            "common/util.js": "export const x = 1;\n",
            # "/" can't name a module, and makes the path code raise.
            "agents/a/routes.js": 'import a from "/";\nimport b from "../../common/util.js";\n',
        },
    )

    assert (root / "common/util.js").resolve() in imported_by_agent(root, "agents/a")


def test_a_walk_that_cant_parse_a_file_marks_the_manifest_truncated(tmp_path):
    root = tmp_path.resolve()
    (root / "agents" / "a").mkdir(parents=True)
    (root / "agents" / "a" / "main.py").write_text("import common.helpers\n")
    (root / "common").mkdir()
    (root / "common" / "__init__.py").write_text("")
    (root / "common" / "helpers.py").write_text("from common import web\nNAME = 'a" + "\u0301" * 40 + "'\n")
    (root / "common" / "web.py").write_text("import os\nKEY = os.environ['WEB_API_KEY']\n")

    manifest = discover_credentials(root, agent_subfolder="agents/a")
    assert manifest.truncated


# --- LiveKit plugin api_key= handling (TH-9519) ---------------------------------------

_LK_ENV = ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]


def _plugin_agent(tmp_path: Path, plugin: str, call: str, *, pre: str = "") -> None:
    _write(
        tmp_path,
        "agent.py",
        f"import os\nfrom livekit.plugins import {plugin}\n{pre}\nx = {plugin}.{call}\n",
    )


def _lk(tmp_path: Path, *supplied: str):
    manifest = discover_credentials(
        tmp_path, provided_environment=[*_LK_ENV, *supplied]
    )
    return manifest, _requirements(manifest)


def _missing(tmp_path: Path, *supplied: str) -> set[str]:
    manifest, found = _lk(tmp_path, *supplied)
    assert manifest.ready is bool(
        not any(r.status is RequirementStatus.MISSING for r in found.values())
    )
    return {
        name for name, r in found.items() if r.status is RequirementStatus.MISSING
    }


@pytest.mark.parametrize("call", ["TTS()", "STT()"])
def test_elevenlabs_plugin_asks_for_the_name_the_plugin_reads(tmp_path, call):
    _plugin_agent(tmp_path, "elevenlabs", call)
    _, found = _lk(tmp_path)
    assert "ELEVENLABS_API_KEY" not in found
    assert found["ELEVEN_API_KEY"].provider == "elevenlabs"
    assert found["ELEVEN_API_KEY"].status is RequirementStatus.MISSING
    manifest, _ = _lk(tmp_path, "ELEVEN_API_KEY")
    assert manifest.ready


def test_elevenlabs_environment_index_is_read_as_that_name_only(tmp_path):
    _plugin_agent(
        tmp_path, "elevenlabs", 'TTS(api_key=os.environ["ELEVENLABS_API_KEY"])'
    )
    assert _missing(tmp_path) == {"ELEVENLABS_API_KEY"}
    _, found = _lk(tmp_path)
    assert "ELEVEN_API_KEY" not in found
    assert _lk(tmp_path, "ELEVENLABS_API_KEY")[0].ready


@pytest.mark.parametrize(
    "plugin,call,read_name,own_name",
    [
        ("elevenlabs", 'TTS(api_key=os.getenv("ELEVENLABS_API_KEY"))', "ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
        ("elevenlabs", 'TTS(api_key=os.environ.get("ELEVENLABS_API_KEY", ""))', "ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
        ("deepgram", 'STT(api_key=os.getenv("MY_DEEPGRAM"))', "MY_DEEPGRAM", "DEEPGRAM_API_KEY"),
        ("deepgram", 'STT(api_key=os.environ.get("DG_KEY", ""))', "DG_KEY", "DEEPGRAM_API_KEY"),
        ("deepgram", 'STT(api_key=os.getenv("DG_KEY", None))', "DG_KEY", "DEEPGRAM_API_KEY"),
        ("deepgram", 'STT(api_key=os.getenv("DG_KEY", default=""))', "DG_KEY", "DEEPGRAM_API_KEY"),
        ("elevenlabs", 'TTS(api_key=os.getenv("ELEVENLABS_API_KEY", "your-api-key"))', "ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
    ],
)
def test_a_nullable_read_passed_as_api_key_is_required_by_its_own_name(
    tmp_path, plugin, call, read_name, own_name
):
    _plugin_agent(tmp_path, plugin, call)
    assert _missing(tmp_path) == {read_name}
    _, found = _lk(tmp_path)
    assert own_name not in found
    assert found[read_name].required is True
    assert _lk(tmp_path, read_name)[0].ready


@pytest.mark.parametrize(
    "plugin,call",
    [
        ("deepgram", 'STT(api_key=os.getenv("X_KEY", "fallback-value"))'),
        ("deepgram", 'STT(api_key=os.getenv("DG_KEY", default="fallback-value"))'),
        ("deepgram", 'STT(api_key="literal")'),
        ("elevenlabs", 'TTS(api_key="literal")'),
    ],
)
def test_a_literal_or_defaulted_api_key_adds_no_requirement(tmp_path, plugin, call):
    _plugin_agent(tmp_path, plugin, call)
    manifest, found = _lk(tmp_path)
    assert manifest.ready
    assert not any(
        n in found for n in ("DEEPGRAM_API_KEY", "ELEVEN_API_KEY", "ELEVENLABS_API_KEY")
    )
    assert not any(
        o.startswith("sdk:") for r in found.values() for o in r.detected_from
    )


@pytest.mark.parametrize(
    "call,pre",
    [
        ("STT(api_key=KEY)", 'KEY = os.getenv("DEEPGRAM_API_KEY")'),
        ("STT(api_key=settings.deepgram_api_key)", ""),
        ("STT(api_key=os.getenv('DEEPGRAM_API_KEY') or '')", ""),
        ("STT(**opts)", ""),
        ("STT(api_key='')", ""),
        ('STT(api_key=os.environ["dg_key"])', ""),
        ('STT(api_key=os.getenv("dg_key"))', ""),
        ('STT(api_key="  ")', ""),
    ],
)
def test_an_unreadable_api_key_keeps_the_plugins_own_requirement(tmp_path, call, pre):
    _plugin_agent(tmp_path, "deepgram", call, pre=pre)
    assert "DEEPGRAM_API_KEY" in _missing(tmp_path)
    assert _lk(tmp_path, "DEEPGRAM_API_KEY")[0].ready


@pytest.mark.parametrize(
    "plugin, call, own_name",
    [
        ("openai", 'LLM(api_key=os.getenv("ALK_CLAUDE_GATEWAY_API_KEY"))', "OPENAI_API_KEY"),
        ("deepgram", 'STT(api_key=os.getenv("HOST"))', "DEEPGRAM_API_KEY"),
        ("cartesia", 'TTS(api_key=os.getenv("ALK_X"))', "CARTESIA_API_KEY"),
        ("openai", 'realtime.RealtimeModel(api_key=os.getenv("ALK_X"))', "OPENAI_API_KEY"),
    ],
)
def test_a_reserved_name_passed_as_the_key_asks_for_the_plugins_own_name(
    tmp_path, plugin, call, own_name
):
    _plugin_agent(tmp_path, plugin, call)
    _, found = _lk(tmp_path)
    assert "ALK_CLAUDE_GATEWAY_API_KEY" not in found and "HOST" not in found
    assert "ALK_X" not in found
    # The customer can never supply the reserved name, and several plugins then read their own
    # variable, so the check asks for that rather than calling the agent ready.
    assert own_name in _missing(tmp_path)


def test_a_bare_getenv_imported_from_os_keeps_the_plugins_own_requirement(tmp_path):
    _write(
        tmp_path,
        "agent.py",
        "from os import getenv\nfrom livekit.plugins import deepgram\n"
        'x = deepgram.STT(api_key=getenv("DEEPGRAM_API_KEY"))\n',
    )
    assert "DEEPGRAM_API_KEY" in _missing(tmp_path)


def test_elevenlabs_options_dict_is_not_ready_without_the_plugins_name(tmp_path):
    _plugin_agent(tmp_path, "elevenlabs", "TTS(**opts)")
    assert {"ELEVEN_API_KEY", "ELEVENLABS_API_KEY"} <= _missing(tmp_path)
    # No api_key= is passed, so the plugin reads only its own name: the other doesn't stand in.
    assert "ELEVEN_API_KEY" in _missing(tmp_path, "ELEVENLABS_API_KEY")
    assert _lk(tmp_path, "ELEVENLABS_API_KEY")[0].credential_choices == []


@pytest.mark.parametrize(
    "call,pre",
    [
        ("TTS(api_key=KEY)", 'KEY = os.getenv("ELEVENLABS_API_KEY")'),
        ("TTS(api_key=settings.elevenlabs_api_key)", ""),
    ],
)
def test_an_unreadable_elevenlabs_api_key_takes_either_name(tmp_path, call, pre):
    # The code behind an unreadable api_key= may read either name: one is enough.
    _plugin_agent(tmp_path, "elevenlabs", call, pre=pre)
    assert _missing(tmp_path, "ELEVEN_API_KEY") == set()
    assert _missing(tmp_path, "ELEVENLABS_API_KEY") == set()
    assert _lk(tmp_path, "ELEVEN_API_KEY")[0].ready
    assert _lk(tmp_path, "ELEVENLABS_API_KEY")[0].ready
    manifest, _ = _lk(tmp_path)
    assert not manifest.ready
    assert {"ELEVEN_API_KEY", "ELEVENLABS_API_KEY"} <= _missing(tmp_path)
    assert [choice.options for choice in manifest.credential_choices] == [
        [["ELEVEN_API_KEY"], ["ELEVENLABS_API_KEY"]]
    ]


def test_an_unreadable_elevenlabs_api_key_beside_a_strict_read_keeps_that_name(tmp_path):
    # The code itself needs ELEVENLABS_API_KEY, so it is required whatever the plugin takes.
    _plugin_agent(
        tmp_path,
        "elevenlabs",
        "TTS(api_key=settings.elevenlabs_api_key)",
        pre='strict = os.environ["ELEVENLABS_API_KEY"]',
    )
    assert _lk(tmp_path, "ELEVENLABS_API_KEY")[0].ready
    assert "ELEVENLABS_API_KEY" in _missing(tmp_path, "ELEVEN_API_KEY")
    assert _lk(tmp_path)[0].credential_choices == []


def test_code_reading_the_eleven_names_is_labelled_elevenlabs(tmp_path):
    _write(
        tmp_path,
        "agent.py",
        'import os\na = os.environ["ELEVEN_API_KEY"]\nb = os.environ["ELEVENLABS_API_KEY"]\n',
    )
    _, found = _lk(tmp_path)
    for name in ("ELEVEN_API_KEY", "ELEVENLABS_API_KEY"):
        assert found[name].provider == "elevenlabs"
        assert found[name].required is True


@pytest.mark.parametrize("sub", [None, "agents/a"], ids=["whole-repo", "folder"])
def test_a_workspace_member_the_agent_depends_on_is_followed_through_its_src(tmp_path, sub):
    root = _agents_repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers = ["agents/a", "packages/shared"]\n',
            "agents/a/pyproject.toml": (
                '[project]\nname = "agent-a"\nversion = "0"\ndependencies = ["shared"]\n'
                '[tool.uv.sources]\nshared = { workspace = true }\n'
            ),
            "agents/a/agent.py": "from shared.store import db\n",
            "packages/shared/pyproject.toml": '[project]\nname = "shared"\nversion = "0"\n',
            "packages/shared/src/shared/__init__.py": "",
            "packages/shared/src/shared/store.py": (
                'import os\ndb = os.environ["SHARED_DB_PASSWORD"]\n'
            ),
        },
    )

    assert _required(discover_credentials(root, agent_subfolder=sub))["SHARED_DB_PASSWORD"] is True


def test_a_sibling_agents_unreadable_elevenlabs_key_leaves_this_agent_alone(tmp_path):
    # Agent b's constructor isn't agent a's code: it makes no choice a has to meet.
    root = _agents_repo(
        tmp_path,
        {
            "a/agent.py": "print('a')\n",
            "b/agent.py": (
                "from livekit.plugins import elevenlabs\n"
                "x = elevenlabs.TTS(api_key=settings.eleven_key)\n"
            ),
        },
    )
    manifest = discover_credentials(root, agent_subfolder="a")
    assert manifest.ready
    assert manifest.credential_choices == []
    rows = {
        item.environment_name: item.status
        for item in manifest.requirements
        if item.environment_name in {"ELEVEN_API_KEY", "ELEVENLABS_API_KEY"}
    }
    assert rows == {
        "ELEVEN_API_KEY": RequirementStatus.OPTIONAL,
        "ELEVENLABS_API_KEY": RequirementStatus.OPTIONAL,
    }


def test_imported_code_behind_the_agent_makes_the_either_name_choice(tmp_path):
    # The agent's folder imports the code that builds the plugin: that code is the agent's own.
    root = _agents_repo(
        tmp_path,
        {
            "lib/__init__.py": "",
            "lib/voice.py": (
                "from livekit.plugins import elevenlabs\n"
                "x = elevenlabs.TTS(api_key=settings.eleven_key)\n"
            ),
            "agents/a/agent.py": "from lib import voice\n",
        },
    )
    manifest = discover_credentials(
        root,
        agent_subfolder="agents/a",
        provided_environment=["ELEVEN_API_KEY", "LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
    )
    assert manifest.ready
    assert [choice.options for choice in manifest.credential_choices] == [
        [["ELEVEN_API_KEY"], ["ELEVENLABS_API_KEY"]]
    ]


def test_operating_system_variables_are_never_requirements(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "policy.py",
        """
import os
operator = os.environ.get("USER") or "operator"
home = os.environ["HOME"]
shell = os.getenv("SHELL", "/bin/sh")
venv = os.environ["VIRTUAL_ENV"]
token = os.environ["POLICY_API_TOKEN"]
""",
    )
    _write(
        tmp_path,
        "web/index.js",
        "const path = process.env.PATH;\nconst url = process.env.APP_URL;\n",
    )
    _write(
        tmp_path,
        "docker-compose.yml",
        "services:\n  app:\n    environment:\n      - HOME=${HOME:?}\n",
    )

    requirements = _requirements(discover_credentials(tmp_path))

    assert set(requirements) == {"POLICY_API_TOKEN", "APP_URL"}


def test_the_operating_system_names_are_one_list_shared_with_the_agent_scan() -> None:
    from fi.alk.harness import credentials, scan_walk

    assert scan_walk._OS_ENVIRONMENT is credentials._OS_ENVIRONMENT
    assert {
        "USER",
        "HOME",
        "PATH",
        "SHELL",
        "PYTHONPATH",
    } <= credentials._OS_ENVIRONMENT
    assert credentials._OS_ENVIRONMENT <= credentials._NON_USER_CONFIGURATION


def test_assess_configuration_releases_default_provider_key_when_model_setting_switches_provider(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.credentials import assess_configuration
    from fi.alk.harness.runtime_selection import NativeSelection

    selected = NativeSelection(workdir=tmp_path, command=("python", "agent.py"))
    runtime = Runtime(
        execution="native",
        command=["python", "agent.py"],
        required_environment={"agent": ["OPENAI_API_KEY"]},
    )

    with caplog.at_level(logging.INFO, logger="fi.alk.harness.credentials"):
        admission = assess_configuration(
            runtime=runtime,
            selected=selected,
            supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
            model_setting="COPILOTKIT_AGENT_MODEL",
            model_provider="openai",
        )

    assert admission.missing == []
    assert (
        "plan: OPENAI_API_KEY not required: COPILOTKIT_AGENT_MODEL selects the model and ANTHROPIC_API_KEY is supplied"
        in caplog.text
    )

    # Case-insensitive and alias-aware provider matching (e.g. OpenAI, google <-> GEMINI_API_KEY).
    admission_upper = assess_configuration(
        runtime=runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="OpenAI",
    )
    assert admission_upper.missing == []

    gemini_runtime = Runtime(
        execution="native",
        command=["python", "agent.py"],
        required_environment={"agent": ["GEMINI_API_KEY"]},
    )
    admission_google = assess_configuration(
        runtime=gemini_runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "AGENT_MODEL"}},
        model_setting="AGENT_MODEL",
        model_provider="google",
    )
    assert admission_google.missing == []


def test_assess_configuration_keeps_provider_key_when_release_conditions_fail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from fi.alk.harness.contract import Runtime
    from fi.alk.harness.credentials import assess_configuration
    from fi.alk.harness.runtime_selection import ComposeSelection, NativeSelection

    selected = NativeSelection(workdir=tmp_path, command=("python", "agent.py"))
    openai_runtime = Runtime(
        execution="native",
        command=["python", "agent.py"],
        required_environment={"agent": ["OPENAI_API_KEY"]},
    )

    # 1. No model_setting in contract -> still missing.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
        model_setting="",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]

    # 2. model_setting declared but not supplied by customer -> still missing.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY"}},
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]

    # 3. model_setting supplied but no alternative model provider key -> still missing.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"COPILOTKIT_AGENT_MODEL"}},
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]

    # 4. Non-model keys (OPENAI_BASE_URL, TAVILY_API_KEY) remain required.
    mixed_runtime = Runtime(
        execution="native",
        command=["python", "agent.py"],
        required_environment={
            "agent": ["OPENAI_API_KEY", "OPENAI_BASE_URL", "TAVILY_API_KEY"]
        },
    )
    admission = assess_configuration(
        runtime=mixed_runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == [
        "OPENAI_BASE_URL",
        "TAVILY_API_KEY",
    ]

    # 5. Provider mismatch (contract provider does not match the missing key) -> still missing.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"GEMINI_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="anthropic",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]

    # 6. Process scoping: setting + key on a different process do not release worker's obligation.
    multi_runtime = Runtime(
        execution="native",
        command=["python", "agent.py"],
        required_environment={"worker": ["OPENAI_API_KEY"]},
    )
    admission = assess_configuration(
        runtime=multi_runtime,
        selected=selected,
        supplied_by_process={
            "agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"},
            "worker": set(),
        },
        model_setting="COPILOTKIT_AGENT_MODEL",
        model_provider="openai",
    )
    assert [(item.process, item.environment_name) for item in admission.missing] == [
        ("worker", "OPENAI_API_KEY")
    ]

    # 7. Compose ${OPENAI_API_KEY:?} stays strict, even when also listed in required_environment.
    compose_file = tmp_path / "docker-compose.yml"
    compose_selection = ComposeSelection(
        compose_file=compose_file,
        control_service="agent",
        services={
            "agent": {
                "environment": {"OPENAI_API_KEY": "${OPENAI_API_KEY:?required}"}
            }
        },
        document={},
        source_files=(compose_file,),
    )
    compose_runtime = Runtime(
        execution="compose",
        compose_file="docker-compose.yml",
        service="agent",
        required_environment={"agent": ["OPENAI_API_KEY"]},
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="fi.alk.harness.credentials"):
        admission = assess_configuration(
            runtime=compose_runtime,
            selected=compose_selection,
            supplied_by_process={"agent": {"ANTHROPIC_API_KEY", "COPILOTKIT_AGENT_MODEL"}},
            model_setting="COPILOTKIT_AGENT_MODEL",
            model_provider="openai",
        )
    assert any(
        item.environment_name == "OPENAI_API_KEY" and item.origin == "compose_required"
        for item in admission.missing
    )
    assert "plan: OPENAI_API_KEY not required" not in caplog.text

    # 8. model_setting that is itself a model provider key cannot release another provider key.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"ANTHROPIC_API_KEY"}},
        model_setting="ANTHROPIC_API_KEY",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]

    # 9. Repo-declared model setting (not supplied by the customer) cannot trigger release.
    admission = assess_configuration(
        runtime=openai_runtime,
        selected=selected,
        supplied_by_process={"agent": {"DEFAULT_MODEL", "ANTHROPIC_API_KEY"}},
        customer_supplied_by_process={"agent": {"ANTHROPIC_API_KEY"}},
        model_setting="DEFAULT_MODEL",
        model_provider="openai",
    )
    assert [item.environment_name for item in admission.missing] == ["OPENAI_API_KEY"]


@pytest.mark.parametrize(
    ("extra_files", "differs_without_filter"),
    [
        pytest.param({}, False, id="plain"),
        pytest.param({"env.example": "OPENAI_API_KEY=\n"}, False, id="env-example-no-dot"),
        pytest.param({".env.example": "OPENAI_API_KEY=\n"}, True, id="dot-env-example"),
        pytest.param({".env.sample": "OPENAI_API_KEY=\n"}, True, id="dot-env-sample"),
        pytest.param({".env.template": "OPENAI_API_KEY=\n"}, True, id="dot-env-template"),
        pytest.param({"svc-key.json": '{"type": "service_account"}\n'}, True, id="svc-key-json"),
        pytest.param(
            {
                ".env": "AGENT_CERT_FILE=agent-cert.json\n",
                "agent-cert.json": '{"client": "demo"}\n',
            },
            True,
            id="credential-file-named-in-env",
        ),
        pytest.param({"runs/out.json": '{"ok": true}\n'}, True, id="runs-json"),
        pytest.param(
            {"generic-harness/x.json": '{"ok": true}\n'}, True, id="generic-harness-json"
        ),
        pytest.param(
            {"runtime-validation.json": '{"ok": true}\n'}, True, id="runtime-validation-json"
        ),
        pytest.param({".mypy_cache/x.json": '{"ok": true}\n'}, True, id="mypy-cache-json"),
    ],
)
def test_credential_digest_is_the_same_after_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_files: dict[str, str],
    differs_without_filter: bool,
) -> None:
    from fi.alk.harness.source_files import source_files

    monkeypatch.delenv("AGENT_CERT_FILE", raising=False)
    source = tmp_path / "source"
    uploaded = tmp_path / "uploaded"
    _write(source, "agent.py", "import os\nKEY = os.environ['APP_API_KEY']\n")
    _write(source, "sub/helper.py", "VALUE = 1\n")
    _write(source, "z_last.py", "DONE = True\n")
    for relative, content in extra_files.items():
        _write(source, relative, content)

    for path, relative in source_files(source, set()):
        destination = uploaded / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(path.read_bytes())

    local_shipped = discover_credentials(source, shipped_only=True)
    uploaded_shipped = discover_credentials(uploaded, shipped_only=True)
    uploaded_default = discover_credentials(uploaded)

    assert local_shipped.source_digest == uploaded_shipped.source_digest
    assert local_shipped.source_digest == uploaded_default.source_digest
    assert local_shipped.scanned_files == uploaded_shipped.scanned_files

    local_default = discover_credentials(source)
    if differs_without_filter:
        assert local_default.source_digest != uploaded_shipped.source_digest
    else:
        assert local_default.source_digest == uploaded_shipped.source_digest


def test_shipped_only_excludes_output_folder_inside_source(tmp_path: Path) -> None:
    from fi.alk.harness.credentials import _candidate_files
    from fi.alk.harness.source_files import source_files

    source = tmp_path / "source"
    uploaded = tmp_path / "uploaded"
    output_folder = source / "custom-out"
    _write(source, "agent.py", "import os\nKEY = os.environ['APP_API_KEY']\n")
    _write(source, ".env.example", "OPENAI_API_KEY=\n")
    _write(source, "environment-bundle/manifest.json", '{"version": 2}\n')
    _write(source, "custom-out/contract.json", '{"modality": "chat"}\n')
    _write(source, "custom-out/nested/state.json", '{"ready": true}\n')

    for path, relative in source_files(source, {output_folder.resolve()}):
        destination = uploaded / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(path.read_bytes())

    local_with_exclude = discover_credentials(
        source, shipped_only=True, exclude=output_folder
    )
    local_without_exclude = discover_credentials(source, shipped_only=True)
    uploaded_manifest = discover_credentials(uploaded, shipped_only=True)

    assert local_with_exclude.source_digest == uploaded_manifest.source_digest
    assert local_without_exclude.source_digest != uploaded_manifest.source_digest
    assert _candidate_files(
        source, shipped_only=True, exclude=output_folder
    ) == [source.resolve() / "agent.py"]
    assert _candidate_files(source, shipped_only=True, exclude=source) == [
        source.resolve() / "agent.py",
        source.resolve() / "custom-out" / "contract.json",
        source.resolve() / "custom-out" / "nested" / "state.json",
    ]
    assert _candidate_files(
        source, shipped_only=True, exclude=tmp_path / "elsewhere"
    ) == [
        source.resolve() / "agent.py",
        source.resolve() / "custom-out" / "contract.json",
        source.resolve() / "custom-out" / "nested" / "state.json",
    ]


def test_preflight_still_reads_env_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.sandbox_server import LocalSandbox, SandboxPreflightRequest

    source = tmp_path / "sources" / "agent"
    _write(source, "agent.py", "def run(text):\n    return text\n")
    _write(source, ".env.example", "OPENAI_API_KEY=\n")

    default_requirements = _requirements(discover_credentials(source))
    assert default_requirements["OPENAI_API_KEY"].status is RequirementStatus.MISSING
    assert default_requirements["OPENAI_API_KEY"].required is True

    shipped_requirements = _requirements(
        discover_credentials(source, shipped_only=True)
    )
    assert "OPENAI_API_KEY" not in shipped_requirements

    monkeypatch.setenv("ALK_SANDBOX_SOURCE_ROOTS", str(tmp_path / "sources"))
    response = LocalSandbox(tmp_path / "state").preflight(
        SandboxPreflightRequest(source_path=str(source))
    )
    preflight_requirements = _requirements(response.credentials)
    assert preflight_requirements["OPENAI_API_KEY"].status is RequirementStatus.MISSING
    assert preflight_requirements["OPENAI_API_KEY"].required is True


def test_bundle_author_v2_seals_same_credential_digest_after_upload(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.source_files import source_files

    def write_authoring(target: Path) -> None:
        scenario = target / "scenarios" / "one"
        (scenario / "checks").mkdir(parents=True)
        (target / "contract.json").write_text(
            json.dumps({"modality": "voice"}), encoding="utf-8"
        )
        (scenario / "scenario.json").write_text(
            json.dumps({"name": "one", "instruction": "Test one", "sub_goals": ["works"]}),
            encoding="utf-8",
        )
        (scenario / "setup.py").write_text(
            "def setup(world):\n    return None\n", encoding="utf-8"
        )
        (scenario / "ready.py").write_text(
            "def ready(world):\n    return None\n", encoding="utf-8"
        )
        (scenario / "checks" / "works.py").write_text(
            "def check(world, calls):\n    return None\n", encoding="utf-8"
        )

    job = HarnessJob.model_validate(
        {
            "job_id": "job-digest",
            "run_id": "run-digest",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"name": "demo-agent"},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )

    source = tmp_path / "local" / "agent"
    _write(source, "agent.py", "import os\nKEY = os.environ['APP_API_KEY']\n")
    _write(source, ".env.example", "OPENAI_API_KEY=\n")

    external_authoring = tmp_path / "external-authoring"
    write_authoring(external_authoring)
    uploaded = tmp_path / "uploaded" / "agent"
    for path, relative in source_files(source, set()):
        destination = uploaded / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(path.read_bytes())

    local_bundle_dir = tmp_path / "local-bundle"
    sandbox_bundle_dir = tmp_path / "sandbox-bundle"
    local_manifest = author_bundle_v2(
        source=source, job=job, authoring=external_authoring, output=local_bundle_dir
    )
    sandbox_manifest = author_bundle_v2(
        source=uploaded, job=job, authoring=external_authoring, output=sandbox_bundle_dir
    )
    local_credentials = json.loads((local_bundle_dir / "credentials.json").read_text())
    sandbox_credentials = json.loads((sandbox_bundle_dir / "credentials.json").read_text())

    assert local_credentials == sandbox_credentials
    assert local_manifest.digest == sandbox_manifest.digest

    _write(source, "svc-key.json", '{"type": "service_account"}\n')
    _write(source, "runs/out.json", '{"ok": true}\n')
    _write(source, "generic-harness/x.json", '{"ok": true}\n')
    _write(source, "runtime-validation.json", '{"ok": true}\n')
    _write(source, ".mypy_cache/x.json", '{"ok": true}\n')
    nested_authoring = source / "custom-out"
    write_authoring(nested_authoring)
    nested_bundle_dir = tmp_path / "nested-bundle"
    author_bundle_v2(
        source=source, job=job, authoring=nested_authoring, output=nested_bundle_dir
    )
    nested_credentials = json.loads((nested_bundle_dir / "credentials.json").read_text())

    assert nested_credentials == sandbox_credentials
