from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import shlex
import threading
import time
import warnings
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

from .scan_walk import _OverBudget, classify_python_env_ast

try:
    import yaml
except ImportError:
    yaml = None

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

try:
    from dotenv import dotenv_values
except ImportError:
    dotenv_values = None

try:
    from dockerfile_parse import DockerfileParser
except ImportError:
    DockerfileParser = None

try:
    import tree_sitter
    import tree_sitter_javascript
    import tree_sitter_typescript
except ImportError:
    tree_sitter = None
    tree_sitter_javascript = None
    tree_sitter_typescript = None


MAX_ENV_NAMES = 200
MAX_SCAN_FILES = 600
SCAN_BUDGET_SECONDS = 2.0
MAX_FILE_BYTES = 1_048_576

HOSTED_RUNTIME_CATALOG: dict[str, Any] = {
    "python_versions": ("3.11", "3.12", "3.13"),
    "node_versions": ("20", "22"),
    "supported_services": frozenset({"postgres", "postgresql", "redis", "rabbitmq"}),
    "unsupported_services": frozenset(
        {
            "mongo",
            "mongodb",
            "neo4j",
            "elasticsearch",
            "opensearch",
            "qdrant",
            "milvus",
            "weaviate",
            "kafka",
            "redpanda",
            "clickhouse",
            "ollama",
            "vllm",
            "chroma",
            "chromadb",
            "mysql",
            "mariadb",
            "cassandra",
            "dynamodb",
            "minio",
        }
    ),
    "gpu_packages": frozenset(
        {
            "vllm",
            "bitsandbytes",
            "flash-attn",
            "flash_attn",
            "tensorrt",
            "triton",
            "xformers",
            "auto-gptq",
            "autoawq",
            "cupy",
            "deepspeed",
        }
    ),
}

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        ".env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        "out",
        "target",
        "vendor",
        "third_party",
        "site-packages",
        "coverage",
        ".idea",
        ".vscode",
        ".github",
        ".gitlab",
        ".circleci",
        "htmlcov",
        "eggs",
        ".eggs",
        ".parcel-cache",
        ".vercel",
        ".mastra",
        ".astro",
    }
)

TEST_DOC_DIRS = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "docs",
        "doc",
        "documentation",
        "fixtures",
        "fixture",
        "__fixtures__",
        "__mocks__",
        "mocks",
        "mock",
        "benchmarks",
        "benchmark",
        "migrations",
        "e2e",
        "cypress",
        "playwright",
        "storybook",
        ".storybook",
    }
)

NON_PRIMARY_INFRA_DIRS = frozenset(
    {
        "scripts",
        "script",
        "deploy",
        "deployment",
        "infra",
        "infrastructure",
        "terraform",
        "k8s",
        "helm",
        "static",
        "public",
        "eval",
        "evals",
        "evaluation",
        "reference",
        "dev_ui",
        "webui",
        "cloud",
        "parked",
        "bench",
        "docker",
        "templates",
        "template",
        "probes",
    }
)

OPTIONAL_ADAPTER_DIRS = frozenset(
    {
        "providers",
        "llm_providers",
        "adapters",
        "integrations",
        "sandboxes",
        "sandbox",
        "plugins",
        "connectors",
        "extensions",
        "interpreters",
        "backends",
        "templates",
        "template",
    }
)

EXAMPLE_DIRS = frozenset(
    {
        "example",
        "examples",
        "sample",
        "samples",
        "demo",
        "demos",
        "tutorial",
        "tutorials",
        "notebooks",
        "cookbook",
        "cookbooks",
    }
)

SAFE_ENV_TEMPLATE_NAMES = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
        ".env.defaults",
        ".env.default",
        "env.example",
        "env.sample",
        "env.template",
        "env.dist",
        "example.env",
        "sample.env",
        "template.env",
        ".env.example.local",
        ".env.local.example",
    }
)

COMPOSE_FILENAMES = frozenset(
    {
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)

ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,80}$")

ENV_NOISE_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "USERNAME",
        "LOGNAME",
        "UID",
        "GID",
        "PWD",
        "OLDPWD",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "CI",
        "CONTINUOUS_INTEGRATION",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONHASHSEED",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "NODE_ENV",
        "TZ",
        "LANG",
        "LC_CTYPE",
        "LC_ALL",
        "LC_MESSAGES",
        "HOSTNAME",
        "GITHUB_ACTIONS",
        "GITHUB_WORKSPACE",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_RUN_ID",
        "GITHUB_EVENT_NAME",
        "GITHUB_REPOSITORY",
        "GITHUB_OUTPUT",
        "GITHUB_ENV",
        "GITHUB_STEP_SUMMARY",
        "GITHUB_PATH",
        "VERCEL",
        "VERCEL_ENV",
        "VERCEL_URL",
        "VERCEL_REGION",
        "NEXT_RUNTIME",
        "NEXT_PHASE",
        "TURBOPACK",
        "SHLVL",
        "COLORTERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "DISPLAY",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "OS",
        "COMPUTERNAME",
        "HOMEPATH",
        "HOMEDRIVE",
        "USERPROFILE",
        "HARNESS_WEBHOOK_URL",
        "PYTEST_CURRENT_TEST",
        "TESTING",
        "TEST",
        "VITEST",
        "JEST_WORKER_ID",
        "AWS_EXECUTION_ENV",
        "LAMBDA_TASK_ROOT",
        "DYNO",
        "FLY_APP_NAME",
        "FLY_REGION",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_OPTIONS",
        "NODE_EXTRA_CA_CERTS",
        "TRUE",
        "FALSE",
        "NONE",
        "NULL",
        "GET",
        "POST",
        "PUT",
        "DELETE",
        "PATCH",
        "HEAD",
        "OPTIONS",
        "UTF_8",
        "ASCII",
        "CF_PAGES_BRANCH",
        "WORKERS_CI_BRANCH",
    }
)

ENV_NOISE_PREFIXES = (
    "ALK_",
    "NPM_CONFIG_",
    "UV_",
    "PIP_",
    "POETRY_",
    "DOCKER_",
    "COMPOSE_",
    "BUILDKIT_",
    "KUBERNETES_",
    "RAILWAY_",
    "RENDER_",
    "GITHUB_ACTION",
    "RUNNER_",
    "ACTIONS_",
    "VSCODE_",
    "TERM_",
    "XPC_",
    "LC_",
)

PLATFORM_DEFAULT_OPTIONAL_VARS = frozenset(
    {
        "PORT",
        "HOST",
        "BIND_HOST",
        "SERVER_HOST",
        "SERVER_PORT",
        "APP_HOST",
        "APP_PORT",
        "API_HOST",
        "API_PORT",
        "BACKEND_HOST",
        "BACKEND_PORT",
        "FRONTEND_URL",
        "BACKEND_URL",
        "DEBUG",
        "LOG_LEVEL",
        "LOGGING_LEVEL",
        "ENVIRONMENT",
        "ENV",
        "APP_ENV",
        "STAGE",
        "WORKERS",
        "TIMEOUT",
        "MAX_TOKENS",
        "TEMPERATURE",
        "TOP_P",
        "VERBOSE",
        "RELOAD",
        "CORS_ORIGINS",
        "ALLOWED_ORIGINS",
        "BASE_URL",
        "API_BASE_URL",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "ANTHROPIC_BASE_URL",
        "LLM_BASE_URL",
        "OLLAMA_BASE_URL",
        "OLLAMA_HOST",
        "OLLAMA_MODEL",
        "OLLAMA_CONTEXT_LENGTH",
        "MODEL",
        "MODEL_NAME",
        "OPENAI_MODEL",
        "OPENAI_MODEL_NAME",
        "ANTHROPIC_MODEL",
        "GEMINI_MODEL",
        "LLM_MODEL",
        "DEFAULT_MODEL",
        "EMBEDDING_MODEL",
        "LLM_PROVIDER",
        "MODEL_PROVIDER",
        "AGENT_NAME",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_CLOUD_LOCATION",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "TOKENIZERS_PARALLELISM",
        "CHROMA_TELEMETRY",
        "ANONYMIZED_TELEMETRY",
        "DO_NOT_TRACK",
        "POSTHOG_DISABLED",
    }
)

COMPOSE_INFRA_DEFAULT_VARS = frozenset(
    {
        "POSTGRES_PASSWORD",
        "POSTGRES_USER",
        "POSTGRES_DB",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "REDIS_PASSWORD",
        "REDIS_HOST",
        "REDIS_PORT",
        "VALKEY_PASSWORD",
        "MINIO_ROOT_PASSWORD",
        "MINIO_ROOT_USER",
        "ES_PASSWORD",
        "ELASTIC_PASSWORD",
        "MYSQL_ROOT_PASSWORD",
        "MYSQL_PASSWORD",
        "MYSQL_USER",
        "MYSQL_DATABASE",
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MILVUS_HOST",
        "MILVUS_PORT",
        "QDRANT_HOST",
        "QDRANT_PORT",
        "NEO4J_AUTH",
        "CHROMA_HOST",
        "CHROMA_PORT",
        "MONGO_INITDB_ROOT_USERNAME",
        "MONGO_INITDB_ROOT_PASSWORD",
        "DATABASE_HOST",
        "DATABASE_PORT",
        "RABBITMQ_DEFAULT_PASS",
        "RABBITMQ_DEFAULT_USER",
    }
)

OBSERVABILITY_OPTIONAL_VARS = frozenset(
    {
        "LANGCHAIN_API_KEY",
        "LANGSMITH_API_KEY",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGSMITH_PROJECT",
        "LANGCHAIN_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_ENDPOINT",
        "LANGCHAIN_CALLBACKS_BACKGROUND",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_ADMIN_PASSWORD",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_SERVICE_NAME",
        "OTEL_SDK_DISABLED",
        "CREWAI_DISABLE_TELEMETRY",
        "CREWAI_TELEMETRY_OPT_OUT",
        "LOGFIRE_TOKEN",
        "AGENTOPS_API_KEY",
        "HELICONE_API_KEY",
        "BRAINTRUST_API_KEY",
        "BRAINTRUST_APP_URL",
        "PHOENIX_API_KEY",
        "PHOENIX_COLLECTOR_ENDPOINT",
        "ARIZE_API_KEY",
        "ARIZE_PHOENIX_ENDPOINT",
        "WEAVE_API_KEY",
        "WANDB_API_KEY",
        "SENTRY_DSN",
        "DATADOG_API_KEY",
        "DD_API_KEY",
        "NEW_RELIC_LICENSE_KEY",
        "HF_TOKEN",
        "HUGGINGFACE_HUB_TOKEN",
        "HUGGINGFACEHUB_API_TOKEN",
        "OPIK_API_KEY",
        "OPIK_WORKSPACE",
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
    }
)

OBSERVABILITY_PREFIXES = (
    "SENTRY_",
    "LANGSMITH_",
    "LANGCHAIN_TRACING",
    "LANGFUSE_",
    "OTEL_",
    "BRAINTRUST_",
    "PHOENIX_",
    "ARIZE_",
    "LOGFIRE_",
    "OPIK_",
    "POSTHOG_",
)

LLM_PROVIDER_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "GOOGLE_GEMINI_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "COHERE_API_KEY",
        "OPENROUTER_API_KEY",
        "TOGETHER_API_KEY",
        "FIREWORKS_API_KEY",
        "PERPLEXITY_API_KEY",
        "DEEPSEEK_API_KEY",
        "XAI_API_KEY",
        "CEREBRAS_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "NVIDIA_API_KEY",
        "KIMI_API_KEY",
        "MOONSHOT_API_KEY",
        "DASHSCOPE_API_KEY",
        "ZHIPUAI_API_KEY",
        "ZHIPU_API_KEY",
        "AI_GATEWAY_API_KEY",
        "LLM_API_KEY",
        "API_KEY",
        "BEDROCK_API_KEY",
        "VERTEX_API_KEY",
        "SAMBANOVA_API_KEY",
        "NEBIUS_API_KEY",
        "NOVITA_API_KEY",
        "REPLICATE_API_TOKEN",
        "VENICE_API_KEY",
        "LITELLM_KEY",
        "LITELLM_MASTER_KEY",
        "ALIYUN_API_KEY",
        "VOLCENGINE_API_KEY",
        "ARK_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
)

CORE_LLM_PROVIDER_KEYS = LLM_PROVIDER_KEYS - frozenset({"PERPLEXITY_API_KEY"})

VOICE_PROVIDER_KEYS = frozenset(
    {
        "DEEPGRAM_API_KEY",
        "CARTESIA_API_KEY",
        "ELEVENLABS_API_KEY",
        "ELEVEN_API_KEY",
        "ELEVEN_LABS_API_KEY",
        "ASSEMBLYAI_API_KEY",
        "RIME_API_KEY",
        "SARVAM_API_KEY",
        "PLAYHT_API_KEY",
        "LMNT_API_KEY",
        "SPEECHMATICS_API_KEY",
        "GLADIA_API_KEY",
        "FISH_API_KEY",
        "SONIOX_API_KEY",
    }
)

TELEPHONY_PROVIDER_KEYS = frozenset(
    {
        "TWILIO_AUTH_TOKEN",
        "TWILIO_ACCOUNT_SID",
        "TELNYX_API_KEY",
        "PLIVO_AUTH_TOKEN",
        "SIGNALWIRE_TOKEN",
        "VONAGE_API_KEY",
    }
)

SECRET_LIKE_RE = re.compile(
    r"(?:^|_)(?:API_?KEY|API_?SECRET|API_?TOKEN|SECRET_?KEY|ACCESS_?KEY|PRIVATE_?KEY|AUTH_?TOKEN|BOT_?TOKEN|"
    r"ACCESS_?TOKEN|TOKEN|WEBHOOK_?SECRET|PASSWORD|PASSWD|CREDENTIALS?|CONNECTION_?STRING|"
    r"DATABASE_?URL|POSTGRES_?URL|MONGODB_?URI|MONGO_?URI|NEO4J_?URI|SUPABASE_?URL|"
    r"SUPABASE_?ANON_?KEY|SUPABASE_?SERVICE_?ROLE_?KEY|LIVEKIT_?URL|ACCOUNT_?SID|"
    r"AUTH_?SECRET|JWT_?SECRET|SIGNING_?KEY|CLIENT_?SECRET|ENDPOINT|DSN|"
    r"DEPLOYMENT_?NAME|ENCRYPTION_?KEY|SECRET|APP_?PASSWORD|EMAIL_?ADDRESS|"
    r"POOL_?ID|CLIENT_?ID|CHANNEL_?ID|BOARD_?ID|LIST_?ID|PROJECT_?ID|AGENT_?ID|ENVIRONMENT_?ID)(?:_|$)"
)

PLACEHOLDER_RE = re.compile(
    r"^(?:"
    r"\[[^\]]*\]|<[^>]*>|\{[^}]*\}|"
    r"(?:your|replace|insert|change|enter|put|add|set|my|paste)[-_ ]?(?:me|this|key|token|secret|api|value|.*)|"
    r"sk-(?:proj-|ant-|or-)?[\.x\*a-zA-Z0-9_-]*|"
    r"pk-[\.x\*a-zA-Z0-9_-]{0,24}|"
    r"gsk_[\.x\*a-zA-Z0-9_-]{0,24}|"
    r"example|placeholder|todo|fixme|changeme|dummy|test[-_]?key|fake[-_]?key|xxx+|"
    r"api[-_]?key|secret[-_]?key|token[-_]?here|none|null"
    r")$",
    re.IGNORECASE,
)

PLACEHOLDER_SUBSTR_RE = re.compile(
    r"(?:your[-_]|<your|replace[-_]?me|placeholder|example\.com|xxx+|\.\.\.|_here$|-here$)",
    re.IGNORECASE,
)

OPTIONAL_COMMENT_RE = re.compile(
    r"\b(?:optional|if\s+using|only\s+(?:needed|required)\s+if|not\s+required|"
    r"leave\s+(?:blank|empty|unset)|tracing|observability|telemetry|monitoring|langsmith|langfuse|"
    r"debug|override|fallback|alternative)\b",
    re.IGNORECASE,
)

CHOICE_COMMENT_RE = re.compile(
    r"\b(?:choose\s+one|at\s+least\s+one|either|one\s+of|or\s+set|provider\s+keys?|llm\s+providers?)\b",
    re.IGNORECASE,
)

REQUIRE_ENV_HELPER_RE = re.compile(
    r"^(?:require|must|assert|need|get_required|load_required|read_required)[_-]?env(?:[_-]?(?:var|key|str|val|value))?$",
    re.IGNORECASE,
)

PROVIDER_BRANCH_RE = re.compile(
    r"\b(?:provider|backend|engine|vendor|model_type|llm_type|llm_provider|model_provider|api_provider|stt|tts|telephony|sandbox|transport)\b",
    re.IGNORECASE,
)

COMPOSE_VAR_RE = re.compile(
    r"\$\{([A-Z][A-Z0-9_]{1,80})(?:(:?[-?+])([^}\n]{0,200}))?\}"
)
YAML_INTERP_RE = re.compile(
    r"(?:\$\{(?:(?:oc\.env|env):)?([A-Z][A-Z0-9_]{1,80})(?:(?:(:?[-?+])|,)([^}\n]{0,200}))?\}|os\.environ/([A-Z][A-Z0-9_]{1,80}))"
)
README_FENCE_RE = re.compile(
    r"```(?:bash|sh|shell|zsh|env|dotenv|console|text|)?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
README_ENV_LINE_RE = re.compile(
    r"^\s*(?:export\s+|set\s+)?([A-Z][A-Z0-9_]{2,64})\s*=\s*(.*)$"
)

BASE_URL_PROVIDER_MAP: tuple[tuple[str, str | None], ...] = (
    ("localhost", None),
    ("127.0.0.1", None),
    ("0.0.0.0", None),
    ("host.docker.internal", None),
    ("ollama", None),
    (":11434", None),
    (":1234", None),
    ("openrouter.ai", "OPENROUTER_API_KEY"),
    ("api.groq.com", "GROQ_API_KEY"),
    ("api.deepseek.com", "DEEPSEEK_API_KEY"),
    ("api.together.xyz", "TOGETHER_API_KEY"),
    ("api.fireworks.ai", "FIREWORKS_API_KEY"),
    ("api.perplexity.ai", "PERPLEXITY_API_KEY"),
    ("api.mistral.ai", "MISTRAL_API_KEY"),
    ("api.x.ai", "XAI_API_KEY"),
    ("api.cerebras.ai", "CEREBRAS_API_KEY"),
    ("generativelanguage.googleapis.com", "GOOGLE_API_KEY"),
    ("dashscope", "DASHSCOPE_API_KEY"),
    ("api.moonshot.cn", "MOONSHOT_API_KEY"),
    ("integrate.api.nvidia.com", "NVIDIA_API_KEY"),
)

REQUIRED_CALL_ARG_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "auth_token",
        "bot_token",
        "access_token",
        "secret",
        "api_secret",
        "client_secret",
        "password",
        "azure_endpoint",
        "account_sid",
        "signing_secret",
        "webhook_secret",
        "openai_api_key",
        "anthropic_api_key",
        "google_api_key",
        "groq_api_key",
        "tavily_api_key",
    }
)
TS_REQUIRED_PROP_NAMES = frozenset(
    {
        "apikey",
        "api_key",
        "token",
        "authtoken",
        "auth_token",
        "bottoken",
        "bot_token",
        "accesstoken",
        "access_token",
        "secret",
        "apisecret",
        "api_secret",
        "clientsecret",
        "client_secret",
        "password",
        "azureendpoint",
        "azure_endpoint",
        "signingsecret",
        "signing_secret",
        "webhooksecret",
        "webhook_secret",
    }
)
SHARED_CODE_DIRS = frozenset(
    {
        "src",
        "lib",
        "shared",
        "common",
        "utils",
        "core",
        "config",
        "configs",
        "pkg",
        "packages",
        "app",
        "apps",
        "backend",
        "server",
        "client",
        "agents",
        "tools",
        "prompts",
        "types",
        "schemas",
    }
)

PY_CONSTRUCTOR_SDK_KEYS: dict[str, tuple[str, ...]] = {
    "OpenAI": ("OPENAI_API_KEY",),
    "AsyncOpenAI": ("OPENAI_API_KEY",),
    "ChatOpenAI": ("OPENAI_API_KEY",),
    "OpenAIChat": ("OPENAI_API_KEY",),
    "OpenAIEmbeddings": ("OPENAI_API_KEY",),
    "OpenAILLMService": ("OPENAI_API_KEY",),
    "OpenAIRealtimeBetaLLMService": ("OPENAI_API_KEY",),
    "OpenAITTSService": ("OPENAI_API_KEY",),
    "OpenAISTTService": ("OPENAI_API_KEY",),
    "AzureOpenAI": ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
    "AsyncAzureOpenAI": ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
    "AzureChatOpenAI": ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
    "Anthropic": ("ANTHROPIC_API_KEY",),
    "AsyncAnthropic": ("ANTHROPIC_API_KEY",),
    "ChatAnthropic": ("ANTHROPIC_API_KEY",),
    "Claude": ("ANTHROPIC_API_KEY",),
    "AnthropicLLMService": ("ANTHROPIC_API_KEY",),
    "Gemini": ("GOOGLE_API_KEY",),
    "Groq": ("GROQ_API_KEY",),
    "AsyncGroq": ("GROQ_API_KEY",),
    "ChatGroq": ("GROQ_API_KEY",),
    "GroqLLMService": ("GROQ_API_KEY",),
    "ChatMistralAI": ("MISTRAL_API_KEY",),
    "Mistral": ("MISTRAL_API_KEY",),
    "MistralClient": ("MISTRAL_API_KEY",),
    "ChatCohere": ("COHERE_API_KEY",),
    "ChatTogether": ("TOGETHER_API_KEY",),
    "Together": ("TOGETHER_API_KEY",),
    "AsyncTogether": ("TOGETHER_API_KEY",),
    "ChatFireworks": ("FIREWORKS_API_KEY",),
    "ChatDeepSeek": ("DEEPSEEK_API_KEY",),
    "ChatXAI": ("XAI_API_KEY",),
    "Cerebras": ("CEREBRAS_API_KEY",),
    "CerebrasLLMService": ("CEREBRAS_API_KEY",),
    "Deepgram": ("DEEPGRAM_API_KEY",),
    "DeepgramSTTService": ("DEEPGRAM_API_KEY",),
    "DeepgramTTSService": ("DEEPGRAM_API_KEY",),
    "AssemblyAISTTService": ("ASSEMBLYAI_API_KEY",),
    "AssemblyAI": ("ASSEMBLYAI_API_KEY",),
    "Cartesia": ("CARTESIA_API_KEY",),
    "CartesiaTTSService": ("CARTESIA_API_KEY",),
    "CartesiaSTTService": ("CARTESIA_API_KEY",),
    "ElevenLabsTTSService": ("ELEVENLABS_API_KEY",),
    "ElevenLabsHttpTTSService": ("ELEVENLABS_API_KEY",),
    "ElevenLabsTools": ("ELEVENLABS_API_KEY",),
    "ElevenLabs": ("ELEVENLABS_API_KEY",),
    "RimeTTSService": ("RIME_API_KEY",),
    "RimeHttpTTSService": ("RIME_API_KEY",),
    "SonioxSTTService": ("SONIOX_API_KEY",),
    "TavilySearch": ("TAVILY_API_KEY",),
    "TavilySearchResults": ("TAVILY_API_KEY",),
    "TavilyTools": ("TAVILY_API_KEY",),
    "TavilyClient": ("TAVILY_API_KEY",),
    "AsyncTavilyClient": ("TAVILY_API_KEY",),
    "Exa": ("EXA_API_KEY",),
    "ExaTools": ("EXA_API_KEY",),
    "ExaSearchResults": ("EXA_API_KEY",),
    "GoogleSerperAPIWrapper": ("SERPER_API_KEY",),
    "SerperDevTool": ("SERPER_API_KEY",),
    "SerperTools": ("SERPER_API_KEY",),
    "SerpAPIWrapper": ("SERPAPI_API_KEY",),
    "SerpApiTools": ("SERPAPI_API_KEY",),
    "GoogleSearchTool": ("SERPAPI_API_KEY",),
    "BraveSearch": ("BRAVE_API_KEY",),
    "FirecrawlApp": ("FIRECRAWL_API_KEY",),
    "FirecrawlLoader": ("FIRECRAWL_API_KEY",),
    "FirecrawlScrapeWebsiteTool": ("FIRECRAWL_API_KEY",),
    "FirecrawlTools": ("FIRECRAWL_API_KEY",),
    "ComposioToolSet": ("COMPOSIO_API_KEY",),
    "Browserbase": ("BROWSERBASE_API_KEY",),
    "Retell": ("RETELL_API_KEY",),
    "AsyncRetell": ("RETELL_API_KEY",),
    "Vapi": ("VAPI_API_KEY",),
    "AsyncVapi": ("VAPI_API_KEY",),
}

PY_IMPORT_SDK_KEYS: dict[str, tuple[str, ...]] = {
    "livekit.agents": ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
    "livekit.plugins.deepgram": ("DEEPGRAM_API_KEY",),
    "livekit.plugins.cartesia": ("CARTESIA_API_KEY",),
    "livekit.plugins.elevenlabs": ("ELEVEN_API_KEY",),
    "livekit.plugins.openai": ("OPENAI_API_KEY",),
    "livekit.plugins.anthropic": ("ANTHROPIC_API_KEY",),
    "livekit.plugins.google": ("GOOGLE_API_KEY",),
    "livekit.plugins.groq": ("GROQ_API_KEY",),
    "livekit.plugins.assemblyai": ("ASSEMBLYAI_API_KEY",),
    "livekit.plugins.rime": ("RIME_API_KEY",),
    "livekit.plugins.sarvam": ("SARVAM_API_KEY",),
    "claude_agent_sdk": ("ANTHROPIC_API_KEY",),
    "claude_code_sdk": ("ANTHROPIC_API_KEY",),
    "google.adk": ("GOOGLE_API_KEY",),
}

JS_IMPORT_SDK_KEYS: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),
    "@ai-sdk/openai": ("OPENAI_API_KEY",),
    "@langchain/openai": ("OPENAI_API_KEY",),
    "@llamaindex/openai": ("OPENAI_API_KEY",),
    "@openai/agents": ("OPENAI_API_KEY",),
    "@openai/agents-realtime": ("OPENAI_API_KEY",),
    "@anthropic-ai/sdk": ("ANTHROPIC_API_KEY",),
    "@anthropic-ai/claude-agent-sdk": ("ANTHROPIC_API_KEY",),
    "@anthropic-ai/claude-code": ("ANTHROPIC_API_KEY",),
    "@ai-sdk/anthropic": ("ANTHROPIC_API_KEY",),
    "@langchain/anthropic": ("ANTHROPIC_API_KEY",),
    "@google/genai": ("GEMINI_API_KEY",),
    "@google/generative-ai": ("GOOGLE_API_KEY",),
    "@ai-sdk/google": ("GOOGLE_GENERATIVE_AI_API_KEY",),
    "@langchain/google-genai": ("GOOGLE_API_KEY",),
    "@ai-sdk/azure": ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
    "@ai-sdk/groq": ("GROQ_API_KEY",),
    "groq-sdk": ("GROQ_API_KEY",),
    "@langchain/groq": ("GROQ_API_KEY",),
    "@ai-sdk/mistral": ("MISTRAL_API_KEY",),
    "@mistralai/mistralai": ("MISTRAL_API_KEY",),
    "@ai-sdk/cohere": ("COHERE_API_KEY",),
    "cohere-ai": ("COHERE_API_KEY",),
    "@openrouter/ai-sdk-provider": ("OPENROUTER_API_KEY",),
    "@ai-sdk/togetherai": ("TOGETHER_API_KEY",),
    "@ai-sdk/fireworks": ("FIREWORKS_API_KEY",),
    "@ai-sdk/perplexity": ("PERPLEXITY_API_KEY",),
    "@ai-sdk/deepseek": ("DEEPSEEK_API_KEY",),
    "@ai-sdk/xai": ("XAI_API_KEY",),
    "@ai-sdk/cerebras": ("CEREBRAS_API_KEY",),
    "@livekit/agents": ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
    "@livekit/agents-plugin-deepgram": ("DEEPGRAM_API_KEY",),
    "@livekit/agents-plugin-cartesia": ("CARTESIA_API_KEY",),
    "@livekit/agents-plugin-elevenlabs": ("ELEVENLABS_API_KEY",),
    "@livekit/agents-plugin-openai": ("OPENAI_API_KEY",),
    "@livekit/agents-plugin-silero": (),
    "@vapi-ai/server-sdk": ("VAPI_API_KEY",),
    "retell-sdk": ("RETELL_API_KEY",),
    "@tavily/core": ("TAVILY_API_KEY",),
    "exa-js": ("EXA_API_KEY",),
    "@mendable/firecrawl-js": ("FIRECRAWL_API_KEY",),
    "firecrawl": ("FIRECRAWL_API_KEY",),
}

MODEL_PREFIX_TO_KEY: dict[str, str] = {
    "openai:": "OPENAI_API_KEY",
    "openai/": "OPENAI_API_KEY",
    "gpt-": "OPENAI_API_KEY",
    "o1-": "OPENAI_API_KEY",
    "o3-": "OPENAI_API_KEY",
    "o4-": "OPENAI_API_KEY",
    "anthropic:": "ANTHROPIC_API_KEY",
    "anthropic/": "ANTHROPIC_API_KEY",
    "claude-": "ANTHROPIC_API_KEY",
    "google:": "GOOGLE_API_KEY",
    "google/": "GOOGLE_API_KEY",
    "gemini:": "GEMINI_API_KEY",
    "gemini/": "GEMINI_API_KEY",
    "gemini-": "GOOGLE_API_KEY",
    "google-gla:": "GOOGLE_API_KEY",
    "groq:": "GROQ_API_KEY",
    "groq/": "GROQ_API_KEY",
    "mistral:": "MISTRAL_API_KEY",
    "mistral/": "MISTRAL_API_KEY",
    "cohere:": "COHERE_API_KEY",
    "cohere/": "COHERE_API_KEY",
    "openrouter/": "OPENROUTER_API_KEY",
    "openrouter:": "OPENROUTER_API_KEY",
    "together_ai/": "TOGETHER_API_KEY",
    "together/": "TOGETHER_API_KEY",
    "fireworks_ai/": "FIREWORKS_API_KEY",
    "perplexity/": "PERPLEXITY_API_KEY",
    "deepseek/": "DEEPSEEK_API_KEY",
    "deepseek:": "DEEPSEEK_API_KEY",
    "xai/": "XAI_API_KEY",
    "xai:": "XAI_API_KEY",
    "cerebras/": "CEREBRAS_API_KEY",
}

SPECIFIC_WEB_RUNNERS = (
    "mastra",
    "next",
    "vite",
    "electron-vite",
    "nuxt",
    "svelte-kit",
    "nest",
    "astro",
    "remix",
    "webpack",
    "uvicorn",
    "gunicorn",
    "hypercorn",
    "fastapi",
    "flask",
    "streamlit",
    "gradio",
    "chainlit",
    "langgraph",
    "adk",
    "wrangler",
)

PREFERRED_PY_RUNNER_NAMES = (
    "main.py",
    "__main__.py",
    "server.py",
    "api.py",
    "app.py",
    "backend_app.py",
    "run_service.py",
    "run_worker.py",
    "run.py",
    "run_cli.py",
    "streamlit.py",
    "streamlit_app.py",
    "gradio_app.py",
    "chainlit_app.py",
    "auth_server.py",
    "cli.py",
    "chat.py",
    "bot.py",
    "agent.py",
    "hello_world.py",
    "simple.py",
)

LAUNCHER_PY_BASENAMES = frozenset(
    {
        "main.py",
        "__main__.py",
        "app.py",
        "server.py",
        "api.py",
        "run.py",
        "run_service.py",
        "run_worker.py",
        "run_cli.py",
        "cli.py",
        "bot.py",
        "backend.py",
        "backend_app.py",
        "web.py",
        "wsgi.py",
        "asgi.py",
        "manage.py",
        "streamlit.py",
        "streamlit_app.py",
        "gradio_app.py",
        "chainlit_app.py",
        "chat.py",
        "auth_server.py",
    }
)

LAUNCHER_JS_BASENAMES = frozenset(
    {
        "server.ts",
        "server.js",
        "main.ts",
        "main.js",
        "index.ts",
        "index.tsx",
        "index.js",
        "app.ts",
        "app.js",
        "cli.ts",
        "cli.tsx",
        "cli.js",
    }
)

NON_LAUNCHER_AGENT_BASENAMES = frozenset(
    {
        "agents.py",
        "crew.py",
        "graph.py",
        "loop.py",
        "workflow.py",
        "engine.py",
        "setup.py",
        "voice.py",
        "tasks.py",
        "tools.py",
        "models.py",
        "schemas.py",
        "config.py",
        "utils.py",
        "helpers.py",
        "base.py",
        "baseclass.py",
        "factory.py",
        "provider.py",
        "llm.py",
        "prompts.py",
        "state.py",
        "ai-client.ts",
        "agent.ts",
        "livekit.ts",
        "hosted.ts",
    }
)

PREFERRED_JS_RUNNER_NAMES = (
    "server.ts",
    "main.ts",
    "index.ts",
    "index.tsx",
    "server.js",
    "main.js",
    "index.js",
    "app.ts",
    "cli.ts",
    "cli.tsx",
)

SECONDARY_HELPER_BASENAMES = frozenset(
    {
        "agents.py",
        "crew.py",
        "tasks.py",
        "tools.py",
        "models.py",
        "schemas.py",
        "config.py",
        "utils.py",
        "helpers.py",
        "base.py",
        "baseclass.py",
        "factory.py",
        "provider.py",
        "llm.py",
        "prompts.py",
        "state.py",
    }
)

AUX_SCRIPT_DIRS = frozenset(
    {
        "tools",
        "mcp",
        "mcp_server",
        "mcp-server",
        "eval",
        "evals",
        "evaluation",
        "bench",
        "benchmarks",
        "integration",
        "probes",
        "cloud",
        "www",
        "website",
        "landing",
    }
)

AUX_SCRIPT_BASENAME_RE = re.compile(
    r"^(?:simulate.*|sim_.*|exercise.*|.*_mcp|mcp_.*|eval.*|.*_eval|bench.*|.*_bench|prewarm|seed|migrate|harness_bot|hub-bridge|stt|tts)\.(?:py|[jt]sx?|mjs|cjs)$",
    re.IGNORECASE,
)


def _is_helper_or_aux_script(rel: str) -> bool:
    clean = rel.replace("\\", "/").strip("/")
    parts = clean.split("/")
    base = parts[-1].lower() if parts else ""
    if AUX_SCRIPT_BASENAME_RE.match(base):
        return True
    return any(p.lower() in AUX_SCRIPT_DIRS for p in parts[:-1])


@dataclass
class EnvEvidence:
    hard_required: bool = False
    hard_in_core: bool = False
    soft_required: bool = False
    entrypoint_read: bool = False
    direct_call_arg: bool = False
    conditional_required: bool = False
    optional_explicit: bool = False
    code_optional: bool = False
    has_optional_if: bool = False
    registry_optional: bool = False
    empty_str_settings: bool = False
    compose_defaulted: bool = False
    template_blank: bool = False
    template_optional: bool = False
    template_commented: bool = False
    sdk_implicit: bool = False
    sdk_from_import: bool = False
    sdk_from_ctor: bool = False
    sdk_conditional: bool = False
    readme_only: bool = False
    primary_seen: bool = False
    sources: list[str] = field(default_factory=list)

    def add_source(self, src: str) -> None:
        if src not in self.sources and len(self.sources) < 8:
            self.sources.append(src)


@dataclass
class EnvCollector:
    records: dict[str, EnvEvidence] = field(
        default_factory=lambda: defaultdict(EnvEvidence)
    )
    either_pairs: list[set[str]] = field(default_factory=list)
    local_llm_only_signals: bool = False
    cloud_llm_signals: bool = False
    ui_key_input_signals: bool = False
    vertex_explicit_true: bool = False
    vertex_explicit_false: bool = False
    custom_openai_key_used: bool = False
    template_blank_count: int = 0
    ast_seen_names: set[str] = field(default_factory=set)
    explicit_google_named: set[str] = field(default_factory=set)

    def record(
        self,
        name: str,
        source: str,
        *,
        hard_required: bool = False,
        hard_in_core: bool = False,
        soft_required: bool = False,
        entrypoint_read: bool = False,
        direct_call_arg: bool = False,
        conditional_required: bool = False,
        optional_explicit: bool = False,
        code_optional: bool = False,
        has_optional_if: bool = False,
        registry_optional: bool = False,
        empty_str_settings: bool = False,
        compose_defaulted: bool = False,
        template_blank: bool = False,
        template_optional: bool = False,
        template_commented: bool = False,
        sdk_implicit: bool = False,
        sdk_from_import: bool = False,
        sdk_from_ctor: bool = False,
        sdk_conditional: bool = False,
        readme_only: bool = False,
        primary: bool = True,
        from_ast: bool = False,
    ) -> None:
        clean = _clean_env_name(name)
        if not clean:
            return
        ev = self.records[clean]
        ev.add_source(source)
        if primary:
            ev.primary_seen = True
        if from_ast:
            self.ast_seen_names.add(clean)
        if (
            clean in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GEMINI_API_KEY")
            and (from_ast or template_blank)
            and primary
        ):
            self.explicit_google_named.add(clean)
        if hard_required and primary:
            ev.hard_required = True
        if hard_in_core and primary:
            ev.hard_in_core = True
        if soft_required and primary:
            ev.soft_required = True
        if entrypoint_read and primary:
            ev.entrypoint_read = True
        if direct_call_arg and primary:
            ev.direct_call_arg = True
        if conditional_required and primary:
            ev.conditional_required = True
        if optional_explicit:
            ev.optional_explicit = True
        if code_optional:
            ev.code_optional = True
        if has_optional_if and primary:
            ev.has_optional_if = True
        if registry_optional:
            ev.registry_optional = True
        if empty_str_settings and primary:
            ev.empty_str_settings = True
        if compose_defaulted:
            ev.compose_defaulted = True
        if template_blank and primary:
            ev.template_blank = True
        if template_optional:
            ev.template_optional = True
        if template_commented:
            ev.template_commented = True
        if sdk_implicit and primary:
            ev.sdk_implicit = True
        if sdk_from_import and primary:
            ev.sdk_from_import = True
        if sdk_from_ctor and primary:
            ev.sdk_from_ctor = True
        if sdk_conditional and primary:
            ev.sdk_conditional = True
        if readme_only:
            ev.readme_only = True

    def add_pair(self, names: set[str], *, primary: bool = True) -> None:
        if not primary:
            return
        cleaned = {c for n in names if (c := _clean_env_name(n))}
        if len(cleaned) >= 2:
            self.either_pairs.append(cleaned)


def _clean_env_name(raw: str) -> str:
    s = str(raw or "").strip().upper()
    if not s or not ENV_VAR_RE.match(s):
        return ""
    if s in ENV_NOISE_VARS or any(s.startswith(pref) for pref in ENV_NOISE_PREFIXES):
        return ""
    return s


def _is_observability_var(name: str) -> bool:
    return name in OBSERVABILITY_OPTIONAL_VARS or any(
        name.startswith(p) for p in OBSERVABILITY_PREFIXES
    )


def _is_placeholder_value(val: str) -> bool:
    s = str(val or "").strip().strip("\"'")
    if not s:
        return True
    if PLACEHOLDER_RE.fullmatch(s):
        return True
    return bool(PLACEHOLDER_SUBSTR_RE.search(s))


def _is_named_placeholder(val: str) -> bool:
    s = str(val or "").strip().strip("\"'")
    if not s:
        return False
    return _is_placeholder_value(s)


def _is_safe_env_template(path: Path) -> bool:
    low = path.name.lower()
    if low in SAFE_ENV_TEMPLATE_NAMES:
        return True
    if low.startswith(
        (".env.example.", ".env.sample.", ".env.template.", ".env.dist.")
    ):
        return True
    return low.endswith((".env.example", ".env.sample", ".env.template"))


def _is_compose_file(path: Path) -> bool:
    low = path.name.lower()
    if low in COMPOSE_FILENAMES:
        return True
    if not low.endswith((".yml", ".yaml")):
        return False
    return low.startswith(("docker-compose.", "compose.")) and not any(
        bad in low for bad in (".example.", ".sample.", ".bak.", ".template.")
    )


def _is_dockerfile(path: Path) -> bool:
    name = path.name
    if name.lower() == "dockerfile":
        return True
    if name.startswith("Dockerfile.") and not name.endswith(
        (".dockerignore", ".md", ".txt", ".json")
    ):
        return True
    return name.endswith((".Dockerfile", ".dockerfile"))


def _is_test_filename(name: str) -> bool:
    low = name.lower()
    if (
        low == "conftest.py"
        or (low.startswith("test_") and low.endswith(".py"))
        or low.endswith(("_test.py", "_spec.py"))
    ):
        return True
    return bool(re.search(r"\.(test|spec)\.[jt]sx?$", low))


def _strip_dot_slash(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _normalize_excluded(
    exclude_subfolders: Iterable[str],
) -> tuple[set[str], tuple[str, ...]]:
    excluded = {
        _strip_dot_slash(sub).rstrip("/")
        for sub in (exclude_subfolders or ())
        if sub and _strip_dot_slash(sub).rstrip("/")
    }
    return excluded, tuple(s + "/" for s in excluded)


def _is_excluded_rel(
    rel: str, excluded: set[str], excluded_prefixes: tuple[str, ...]
) -> bool:
    if not excluded or not rel:
        return False
    norm = rel.strip("/")
    return norm in excluded or norm.startswith(excluded_prefixes)


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (ValueError, OSError):
        return False


def _has_symlink_under(path: Path, root: Path) -> bool:
    try:
        cur = path
        root_res = root.resolve()
        while True:
            if cur.is_symlink():
                return True
            if cur == root or cur.resolve() == root_res:
                return False
            parent = cur.parent
            if parent == cur:
                return False
            cur = parent
    except OSError:
        return True


def _is_confined_file(path: Path, root: Path) -> bool:
    try:
        if _has_symlink_under(path, root):
            return False
        return _is_within(path, root) and path.is_file()
    except OSError:
        return False


def _is_confined_dir(path: Path, root: Path) -> bool:
    try:
        if _has_symlink_under(path, root):
            return False
        return _is_within(path, root) and path.is_dir()
    except OSError:
        return False


def _safe_read_text(path: Path, max_bytes: int = MAX_FILE_BYTES) -> str | None:
    try:
        if path.is_symlink():
            return None
        low = path.name.lower()
        if low == ".env" or (
            low.startswith(".env.") and not _is_safe_env_template(path)
        ):
            return None
        st = path.stat()
        if st.st_size > max_bytes:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _is_minified_js(text: str) -> bool:
    if len(text) < 20_000:
        return False
    lines = text.splitlines()
    if not lines:
        return False
    return (len(text) / max(1, len(lines))) > 300


def _norm_rel(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.name


def _safe_ast_parse(content: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _safe_ast_walk(node: ast.AST) -> list[ast.AST]:
    try:
        return list(ast.walk(node))
    except RecursionError:
        return []


def _is_provider_adapter_path(rel: str) -> bool:
    parts = [p.lower() for p in Path(rel).parts]
    if any(p in OPTIONAL_ADAPTER_DIRS for p in parts[:-1]):
        return True
    stem = Path(rel).stem.lower()
    return stem.endswith(
        ("-models", "_models", "-provider", "_provider", "-sandbox", "_sandbox")
    )


def _collect_minimal_no_agent(
    target_dir: Path,
) -> tuple[list[tuple[Path, str, bool]], dict[str, list[Path]]]:
    files: list[tuple[Path, str, bool]] = []
    special: dict[str, list[Path]] = defaultdict(list)
    code_exts = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    target_str = str(target_dir)
    try:
        with os.scandir(target_str) as scan_it:
            top_entries = sorted(scan_it, key=lambda e: e.name)
    except OSError:
        return files, special
    subdirs: list[tuple[str, str]] = []
    for ent in top_entries:
        if ent.is_symlink():
            continue
        name = ent.name
        low = name.lower()
        if ent.is_dir(follow_symlinks=False):
            if (
                name not in SKIP_DIRS
                and low not in SKIP_DIRS
                and low not in TEST_DOC_DIRS
                and len(subdirs) < 20
            ):
                subdirs.append((ent.path, name))
        elif ent.is_file(follow_symlinks=False):
            p = Path(ent.path)
            if _is_compose_file(p):
                special["compose"].append(p)
            elif _is_dockerfile(p):
                special["dockerfiles"].append(p)
            elif low == "futureagi.json":
                special["futureagi"].append(p)
            elif (
                low.endswith(code_exts)
                and not _is_test_filename(name)
                and len(files) < 40
            ):
                files.append((p, name, True))
    if len(files) < 12:
        for dpath, dname in subdirs:
            if len(files) >= 40:
                break
            try:
                with os.scandir(dpath) as sub_it:
                    sub_entries = sorted(sub_it, key=lambda e: e.name)
            except OSError:
                continue
            for ent in sub_entries:
                if ent.is_symlink() or not ent.is_file(follow_symlinks=False):
                    continue
                name = ent.name
                low = name.lower()
                p = Path(ent.path)
                if _is_compose_file(p):
                    special["compose"].append(p)
                elif _is_dockerfile(p):
                    special["dockerfiles"].append(p)
                elif (
                    low.endswith(code_exts)
                    and not _is_test_filename(name)
                    and len(files) < 40
                ):
                    files.append((p, f"{dname}/{name}", True))
    return files, special


def _collect_scan_files(
    target_dir: Path,
    entrypoints: list[str],
    effective_root: Path,
    deadline: float | None = None,
    exclude_subfolders: Iterable[str] = (),
) -> tuple[list[tuple[Path, str, bool]], dict[str, list[Path]], set[str]]:
    target_res = target_dir.resolve()
    root_res = effective_root.resolve()
    target_str = str(target_res)
    root_str = str(root_res)
    ep_norm = [
        _strip_dot_slash(ep) for ep in entrypoints if ep and _strip_dot_slash(ep)
    ]
    excluded, excluded_prefixes = _normalize_excluded(exclude_subfolders)
    allow_examples = any(
        any(part.lower() in EXAMPLE_DIRS for part in ep.split("/")[:-1])
        for ep in ep_norm
    )
    ep_infra_parts = {
        part.lower()
        for ep in ep_norm
        for part in ep.split("/")[:-1]
        if part.lower() in NON_PRIMARY_INFRA_DIRS
    }

    ep_rel_dirs: set[str] = set()
    ep_ancestors: set[str] = {""}
    for ep in ep_norm:
        parent_rel = posixpath.dirname(ep)
        ep_rel_dirs.add(parent_rel)
        cur_p = parent_rel
        while cur_p:
            ep_ancestors.add(cur_p)
            nxt = posixpath.dirname(cur_p)
            if nxt == cur_p:
                break
            cur_p = nxt

    manifest_dirs: set[str] = set()
    top_level_dirs: set[str] = set()
    all_files: list[tuple[Path, str, str]] = []
    seen_rels: set[str] = set()
    special: dict[str, list[Path]] = defaultdict(list)

    for ep in ep_norm:
        cand = target_res / ep
        if _is_confined_file(cand, target_res) and ep not in seen_rels:
            seen_rels.add(ep)
            all_files.append((cand, ep, posixpath.dirname(ep)))

    tier0: deque[tuple[str, str]] = deque([(target_str, "")])
    tier1: deque[tuple[str, str]] = deque()
    tier2: deque[tuple[str, str]] = deque()
    visited_rel_dirs: set[str] = set()
    count = len(all_files)
    scan_exts = (
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".yml",
        ".yaml",
    )
    manifest_names = frozenset(
        {
            "pyproject.toml",
            "package.json",
            "requirements.txt",
            "uv.lock",
            "poetry.lock",
            "pipfile",
        }
    )
    readme_names = frozenset({"readme.md", "readme.rst", "readme.txt"})

    while (tier0 or tier1 or tier2) and count < MAX_SCAN_FILES:
        if deadline is not None and time.monotonic() > deadline:
            break
        if tier0:
            cur_str, rel_dir = tier0.popleft()
        elif tier1:
            cur_str, rel_dir = tier1.popleft()
        else:
            cur_str, rel_dir = tier2.popleft()

        if rel_dir in visited_rel_dirs:
            continue
        visited_rel_dirs.add(rel_dir)

        try:
            with os.scandir(cur_str) as scan_it:
                entries = sorted(scan_it, key=lambda e: e.name)
        except OSError:
            continue

        for ent in entries:
            if ent.is_symlink():
                continue
            name = ent.name
            low = name.lower()
            if ent.is_dir(follow_symlinks=False):
                if name in SKIP_DIRS or low in SKIP_DIRS or low in TEST_DOC_DIRS:
                    continue
                if not allow_examples and low in EXAMPLE_DIRS:
                    continue
                child_rel = f"{rel_dir}/{name}" if rel_dir else name
                if excluded and (
                    child_rel in excluded or child_rel.startswith(excluded_prefixes)
                ):
                    continue
                if not rel_dir:
                    top_level_dirs.add(name)
                if child_rel in ep_rel_dirs or child_rel in ep_ancestors:
                    tier0.append((ent.path, child_rel))
                elif low in NON_PRIMARY_INFRA_DIRS and low not in ep_infra_parts:
                    tier2.append((ent.path, child_rel))
                elif low in (
                    "config",
                    "configs",
                    "settings",
                    "env",
                    "agent",
                    "agents",
                    "tools",
                    "prompts",
                    "src",
                    "app",
                    "backend",
                    "server",
                    "api",
                ):
                    tier1.appendleft((ent.path, child_rel))
                else:
                    tier1.append((ent.path, child_rel))
            elif ent.is_file(follow_symlinks=False):
                if low == ".env":
                    continue
                if low.startswith(".env."):
                    p = Path(ent.path)
                    if _is_safe_env_template(p):
                        special["env_templates"].append(p)
                    continue
                if _is_test_filename(name):
                    continue
                if low in manifest_names:
                    manifest_dirs.add(rel_dir)
                if low in SAFE_ENV_TEMPLATE_NAMES or low.endswith(
                    (".env.example", ".env.sample", ".env.template")
                ):
                    special["env_templates"].append(Path(ent.path))
                elif low in COMPOSE_FILENAMES or (
                    low.endswith((".yml", ".yaml"))
                    and low.startswith(("docker-compose.", "compose."))
                    and not any(
                        bad in low
                        for bad in (".example.", ".sample.", ".bak.", ".template.")
                    )
                ):
                    special["compose"].append(Path(ent.path))
                elif (
                    low == "dockerfile"
                    or (
                        name.startswith("Dockerfile.")
                        and not name.endswith((".dockerignore", ".md", ".txt", ".json"))
                    )
                    or name.endswith((".Dockerfile", ".dockerfile"))
                ):
                    special["dockerfiles"].append(Path(ent.path))
                elif low == "procfile":
                    special["procfiles"].append(Path(ent.path))
                elif low == "langgraph.json":
                    special["langgraph"].append(Path(ent.path))
                elif low == "futureagi.json":
                    special["futureagi"].append(Path(ent.path))
                elif low in readme_names:
                    if rel_dir == "" or rel_dir in ep_rel_dirs:
                        special["readmes"].append(Path(ent.path))
                elif low.endswith(scan_exts):
                    rel = f"{rel_dir}/{name}" if rel_dir else name
                    if rel not in seen_rels:
                        seen_rels.add(rel)
                        all_files.append((Path(ent.path), rel, rel_dir))
                        count += 1
                        if count >= MAX_SCAN_FILES:
                            break

    sibling_roots: set[str] = set()
    if ep_rel_dirs and len(manifest_dirs) > 1:
        for mdir in manifest_dirs:
            if not mdir:
                continue
            mdir_pref = mdir + "/"
            is_related = any(
                epd == mdir
                or epd.startswith(mdir_pref)
                or (epd != "" and mdir.startswith(epd + "/"))
                for epd in ep_rel_dirs
            )
            if not is_related:
                sibling_roots.add(mdir)
    if (
        "" not in manifest_dirs
        and ep_norm
        and all("/" in ep for ep in ep_norm)
        and len(manifest_dirs) >= 2
    ):
        ep_top_dirs = {ep.split("/")[0] for ep in ep_norm}
        for top_d in top_level_dirs:
            if top_d not in ep_top_dirs and top_d.lower() not in SHARED_CODE_DIRS:
                sibling_roots.add(top_d)
    sibling_prefixes = tuple(s + "/" for s in sibling_roots)

    result_files: list[tuple[Path, str, bool]] = []
    for fpath, rel, rel_dir in all_files:
        is_sibling = bool(sibling_roots) and (
            rel_dir in sibling_roots or rel_dir.startswith(sibling_prefixes)
        )
        is_non_primary_infra = False
        if rel_dir:
            for part in rel_dir.split("/"):
                pl = part.lower()
                if pl in NON_PRIMARY_INFRA_DIRS and pl not in ep_infra_parts:
                    is_non_primary_infra = True
                    break
        result_files.append((fpath, rel, not is_sibling and not is_non_primary_infra))

    if target_str != root_str:
        cur_anc = target_res.parent
        root_pref = root_str.rstrip("/") + "/"
        while str(cur_anc) == root_str or str(cur_anc).startswith(root_pref):
            try:
                with os.scandir(str(cur_anc)) as anc_it:
                    anc_entries = sorted(anc_it, key=lambda e: e.name)
                for ent in anc_entries:
                    if ent.is_file(follow_symlinks=False) and not ent.is_symlink():
                        child = Path(ent.path)
                        if _is_safe_env_template(child):
                            special["ancestor_env_templates"].append(child)
            except OSError:
                pass
            if cur_anc == root_res:
                break
            cur_anc = cur_anc.parent

    return result_files, special, sibling_roots


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_provider_if_test(test: ast.AST) -> bool:
    for sub in _safe_ast_walk(test):
        if isinstance(sub, ast.Name) and PROVIDER_BRANCH_RE.search(sub.id):
            return True
        if isinstance(sub, ast.Attribute) and PROVIDER_BRANCH_RE.search(sub.attr):
            return True
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            low = sub.value.lower()
            if low in (
                "openai",
                "anthropic",
                "claude",
                "google",
                "gemini",
                "groq",
                "mistral",
                "cohere",
                "ollama",
                "azure",
                "bedrock",
                "vertex",
                "deepseek",
                "openrouter",
                "together",
                "fireworks",
                "deepgram",
                "cartesia",
                "elevenlabs",
                "twilio",
                "telnyx",
                "plivo",
            ):
                return True
    return False


def _extract_python_env_from_call(
    node: ast.Call,
    os_aliases: set[str],
    environ_aliases: set[str],
    getenv_aliases: set[str],
    decouple_aliases: set[str],
    environs_aliases: set[str],
) -> tuple[str, str, str | None] | None:
    fn = _dotted_name(node.func)
    if not fn:
        return None
    parts = fn.split(".")

    is_getenv = (
        fn in getenv_aliases
        or (len(parts) == 2 and parts[0] in os_aliases and parts[1] == "getenv")
        or (
            len(parts) == 3
            and parts[0] in os_aliases
            and parts[1] == "environ"
            and parts[2] == "get"
        )
        or (len(parts) == 2 and parts[0] in environ_aliases and parts[1] == "get")
    )
    if is_getenv and node.args:
        key = _const_str(node.args[0])
        if key:
            default_node = node.args[1] if len(node.args) > 1 else None
            if default_node is None:
                for kw in node.keywords:
                    if kw.arg == "default":
                        default_node = kw.value
                        break
            if default_node is None or (
                isinstance(default_node, ast.Constant) and default_node.value is None
            ):
                return (key, "getenv_nodefault", None)
            dstr = _const_str(default_node)
            if dstr is not None:
                if dstr == "":
                    return (key, "getenv_empty", "")
                if _is_named_placeholder(dstr):
                    return (key, "getenv_placeholder", dstr)
                return (key, "getenv_default", dstr)
            return (key, "getenv_default", "<expr>")

    is_pop = (
        len(parts) == 3
        and parts[0] in os_aliases
        and parts[1] == "environ"
        and parts[2] == "pop"
    ) or (len(parts) == 2 and parts[0] in environ_aliases and parts[1] == "pop")
    if is_pop and node.args:
        key = _const_str(node.args[0])
        if key:
            if len(node.args) == 1 and not any(
                kw.arg == "default" for kw in node.keywords
            ):
                return (key, "strict", None)
            return (key, "getenv_default", "<pop>")

    if parts[0] in decouple_aliases and len(parts) == 1 and node.args:
        key = _const_str(node.args[0])
        if key:
            has_def = len(node.args) > 1 or any(
                kw.arg == "default" for kw in node.keywords
            )
            return (key, "getenv_default" if has_def else "strict", None)

    if parts[0] in environs_aliases and node.args:
        method = parts[1] if len(parts) > 1 else ""
        if method in (
            "",
            "str",
            "int",
            "float",
            "bool",
            "list",
            "dict",
            "json",
            "url",
            "path",
            "uuid",
        ):
            key = _const_str(node.args[0])
            if key:
                has_def = len(node.args) > 1 or any(
                    kw.arg == "default" for kw in node.keywords
                )
                return (key, "getenv_default" if has_def else "strict", None)

    if REQUIRE_ENV_HELPER_RE.match(parts[-1]) and node.args:
        key = _const_str(node.args[0])
        if key:
            return (key, "strict", None)

    if fn.endswith((".option", ".Option")) and node.keywords:
        envvar_val = None
        req_flag = False
        has_default = False
        for kw in node.keywords:
            if kw.arg == "envvar":
                envvar_val = _const_str(kw.value)
            elif (
                kw.arg == "required"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
            ):
                req_flag = True
            elif kw.arg == "default" and not (
                isinstance(kw.value, ast.Constant) and kw.value.value is None
            ):
                has_default = True
        if envvar_val:
            return (
                envvar_val,
                "strict" if (req_flag and not has_default) else "getenv_default",
                None,
            )

    return None


def _base_settings_prefix(cls: ast.ClassDef) -> str:
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "model_config":
                    val = stmt.value
                    if isinstance(val, ast.Call):
                        for kw in val.keywords:
                            if kw.arg == "env_prefix":
                                s = _const_str(kw.value)
                                if s:
                                    return s
                    elif isinstance(val, ast.Dict):
                        for k, v in zip(val.keys, val.values, strict=False):
                            if _const_str(k) == "env_prefix":
                                s = _const_str(v)
                                if s:
                                    return s
        elif isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
            for inner in stmt.body:
                if isinstance(inner, ast.Assign):
                    for tgt in inner.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "env_prefix":
                            s = _const_str(inner.value)
                            if s:
                                return s
    return ""


def _is_optional_annotation(ann: ast.AST | None) -> bool:
    if ann is None:
        return False
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        for side in (ann.left, ann.right):
            if (isinstance(side, ast.Constant) and side.value is None) or (
                isinstance(side, ast.Name) and side.id == "None"
            ):
                return True
    if isinstance(ann, ast.Subscript):
        base = _dotted_name(ann.value)
        if base.endswith("Optional"):
            return True
        if base.endswith("Union") and isinstance(ann.slice, ast.Tuple):
            for elt in ann.slice.elts:
                if isinstance(elt, ast.Constant) and elt.value is None:
                    return True
    return False


def _extract_base_settings_extras(
    cls: ast.ClassDef,
    rel: str,
    primary: bool,
    collector: EnvCollector,
    classified: dict[str, tuple[str, int, str]],
) -> None:
    prefix = _base_settings_prefix(cls)
    for stmt in cls.body:
        if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
            continue
        fname = stmt.target.id
        if fname.startswith("_") or fname in ("model_config", "Config"):
            continue
        if isinstance(stmt.annotation, ast.Subscript) and _dotted_name(
            stmt.annotation.value
        ).endswith("ClassVar"):
            continue

        alias_names: list[str] = []
        placeholder_empty = False
        required = True
        is_opt_ann = _is_optional_annotation(stmt.annotation)
        val = stmt.value
        if val is None:
            required = True
        elif isinstance(val, ast.Constant):
            if val.value is Ellipsis:
                required = True
            elif (
                isinstance(val.value, str)
                and _is_named_placeholder(val.value)
                and not is_opt_ann
            ):
                required = False
                placeholder_empty = True
            else:
                required = False
        elif isinstance(val, ast.Call):
            fn = _dotted_name(val.func)
            if fn.endswith("Field"):
                has_real_default = False
                if val.args:
                    first = val.args[0]
                    if not (
                        isinstance(first, ast.Constant) and first.value is Ellipsis
                    ):
                        if (
                            isinstance(first, ast.Constant)
                            and isinstance(first.value, str)
                            and _is_named_placeholder(first.value)
                            and not is_opt_ann
                        ):
                            placeholder_empty = True
                        has_real_default = True
                for kw in val.keywords:
                    if kw.arg == "default":
                        if not (
                            isinstance(kw.value, ast.Constant)
                            and kw.value.value is Ellipsis
                        ):
                            if (
                                isinstance(kw.value, ast.Constant)
                                and isinstance(kw.value.value, str)
                                and _is_named_placeholder(kw.value.value)
                                and not is_opt_ann
                            ):
                                placeholder_empty = True
                            has_real_default = True
                    elif kw.arg == "default_factory":
                        has_real_default = True
                    elif kw.arg in ("alias", "validation_alias", "env"):
                        s = _const_str(kw.value)
                        if s:
                            alias_names.append(s)
                        elif isinstance(kw.value, ast.Call) and _dotted_name(
                            kw.value.func
                        ).endswith("AliasChoices"):
                            for a in kw.value.args:
                                s2 = _const_str(a)
                                if s2:
                                    alias_names.append(s2)
                        elif isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                            for a in kw.value.elts:
                                s2 = _const_str(a)
                                if s2:
                                    alias_names.append(s2)
                required = not has_real_default
            else:
                required = False
        else:
            required = False

        if (
            is_opt_ann
            and val is not None
            and not (isinstance(val, ast.Constant) and val.value is Ellipsis)
        ):
            required = False

        env_names = (
            [a.upper() for a in alias_names]
            if alias_names
            else [f"{prefix}{fname}".upper()]
        )
        src = f"{rel}:{stmt.lineno}:BaseSettings.{cls.name}"
        if len(env_names) >= 2:
            if required:
                collector.add_pair(set(env_names), primary=primary)
                for en in env_names:
                    collector.record(
                        en,
                        src,
                        conditional_required=True,
                        primary=primary,
                        from_ast=True,
                    )
            else:
                for en in env_names:
                    collector.record(
                        en, src, optional_explicit=True, primary=primary, from_ast=True
                    )
        elif placeholder_empty and env_names:
            collector.record(
                env_names[0],
                src,
                empty_str_settings=True,
                optional_explicit=True,
                primary=primary,
                from_ast=True,
            )
        elif env_names and env_names[0] not in classified:
            if required and not is_opt_ann:
                collector.record(
                    env_names[0],
                    src,
                    hard_required=True,
                    hard_in_core=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    env_names[0],
                    src,
                    optional_explicit=True,
                    primary=primary,
                    from_ast=True,
                )


_PY_ENV_PREFILTER_RE = re.compile(
    r"environ|getenv|basesettings|decouple|environs|envvar|require[_-]?env|openai|anthropic|claude|"
    r"google|gemini|vertex|groq|mistral|cohere|together|fireworks|deepseek|cerebras|deepgram|"
    r"cartesia|elevenlabs|assemblyai|rime|soniox|livekit|tavily|exa|serper|serpapi|brave|"
    r"firecrawl|composio|browserbase|retell|vapi|litellm|ollama|text_input|textbox|base_url|api_base",
    re.IGNORECASE,
)

_TS_ENV_PREFILTER_RE = re.compile(
    r"\benv\b|process\.env|import\.meta\.env|bun\.env|deno\.env|createenv|cleanenv|config\.|z\.object|"
    r"required\s*:|openai|anthropic|claude|google|gemini|azure|groq|mistral|cohere|openrouter|"
    r"together|fireworks|perplexity|deepseek|xai|cerebras|livekit|deepgram|cartesia|elevenlabs|"
    r"vapi|retell|tavily|exa-js|firecrawl|ollama|\bmastra\b|\bagent\b",
    re.IGNORECASE,
)


def _extract_python_env_ast(
    content: str,
    rel: str,
    primary: bool,
    is_entrypoint: bool,
    collector: EnvCollector,
) -> None:
    if not is_entrypoint and not _PY_ENV_PREFILTER_RE.search(content):
        return
    tree = _safe_ast_parse(content)
    if tree is None:
        for m in re.finditer(
            r"os\.environ\s*\[\s*['\"]([A-Z][A-Z0-9_]{1,80})['\"]\s*\]", content
        ):
            collector.record(
                m.group(1),
                f"{rel}:regex_environ",
                hard_required=True,
                entrypoint_read=is_entrypoint,
                primary=primary,
                from_ast=True,
            )
        for m in re.finditer(
            r"(?:os\.getenv|os\.environ\.get)\s*\(\s*['\"]([A-Z][A-Z0-9_]{1,80})['\"](?:\s*,\s*([^)]+))?",
            content,
        ):
            d = (m.group(2) or "").strip()
            if d and not _is_named_placeholder(d):
                collector.record(
                    m.group(1),
                    f"{rel}:regex_getenv",
                    optional_explicit=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    m.group(1),
                    f"{rel}:regex_getenv",
                    soft_required=True,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
        return

    os_aliases: set[str] = {"os"}
    environ_aliases: set[str] = set()
    getenv_aliases: set[str] = set()
    decouple_aliases: set[str] = set()
    environs_aliases: set[str] = set()
    base_settings_names: set[str] = {"BaseSettings"}
    imported_modules: dict[str, str] = {}
    livekit_plugin_aliases: dict[str, str] = {}
    is_provider_file = _is_provider_adapter_path(rel)

    class_defs: list[ast.ClassDef] = []
    for node in _safe_ast_walk(tree):
        if isinstance(node, ast.ClassDef):
            class_defs.append(node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imported_modules[local] = alias.name
                if alias.name == "os":
                    os_aliases.add(local)
                if alias.name.startswith("livekit.plugins."):
                    plug = alias.name.split(".")[2]
                    livekit_plugin_aliases[alias.asname or alias.name] = plug
                    livekit_plugin_aliases[plug] = plug
                if alias.name in PY_IMPORT_SDK_KEYS and primary:
                    for key in PY_IMPORT_SDK_KEYS[alias.name]:
                        is_lk_core = key.startswith("LIVEKIT_")
                        collector.record(
                            key,
                            f"{rel}:{node.lineno}:sdk:{alias.name}",
                            sdk_implicit=is_lk_core or not is_provider_file,
                            sdk_from_import=True,
                            sdk_conditional=(not is_lk_core) and is_provider_file,
                            primary=primary,
                        )
                if alias.name in ("ollama", "langchain_ollama"):
                    collector.local_llm_only_signals = True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                local = alias.asname or alias.name
                full = f"{mod}.{alias.name}" if mod else alias.name
                imported_modules[local] = full
                if mod == "os":
                    if alias.name == "environ":
                        environ_aliases.add(local)
                    elif alias.name == "getenv":
                        getenv_aliases.add(local)
                elif (mod == "decouple" and alias.name == "config") or (
                    mod == "starlette.config" and alias.name == "Config"
                ):
                    decouple_aliases.add(local)
                elif mod == "environs" and alias.name == "Env":
                    environs_aliases.add(local)
                elif (
                    mod in ("pydantic_settings", "pydantic", "pydantic.v1")
                    and alias.name == "BaseSettings"
                ):
                    base_settings_names.add(local)
                elif mod == "livekit.plugins":
                    livekit_plugin_aliases[local] = alias.name
                if mod in PY_IMPORT_SDK_KEYS and primary:
                    for key in PY_IMPORT_SDK_KEYS[mod]:
                        is_lk_core = key.startswith("LIVEKIT_")
                        collector.record(
                            key,
                            f"{rel}:{node.lineno}:sdk:{mod}",
                            sdk_implicit=is_lk_core or not is_provider_file,
                            sdk_from_import=True,
                            sdk_conditional=(not is_lk_core) and is_provider_file,
                            primary=primary,
                        )
                if full in PY_IMPORT_SDK_KEYS and primary:
                    for key in PY_IMPORT_SDK_KEYS[full]:
                        is_lk_core = key.startswith("LIVEKIT_")
                        collector.record(
                            key,
                            f"{rel}:{node.lineno}:sdk:{full}",
                            sdk_implicit=is_lk_core or not is_provider_file,
                            sdk_from_import=True,
                            sdk_conditional=(not is_lk_core) and is_provider_file,
                            primary=primary,
                        )
                if mod.startswith(("ollama", "langchain_ollama")):
                    collector.local_llm_only_signals = True
        elif isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Call):
                fn = _dotted_name(node.value.func)
                if fn in environs_aliases or fn.endswith(".Env"):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            environs_aliases.add(tgt.id)
                elif (
                    fn in decouple_aliases or fn.endswith("Config")
                ) and imported_modules.get(fn.split(".")[0], "").startswith(
                    ("starlette.config", "decouple")
                ):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            decouple_aliases.add(tgt.id)
            elif (
                isinstance(node.value, ast.Attribute)
                and _dotted_name(node.value) in {f"{a}.environ" for a in os_aliases}
            ) or (
                isinstance(node.value, ast.Name) and node.value.id in environ_aliases
            ):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        environ_aliases.add(tgt.id)

    is_core_file = is_entrypoint or Path(rel).name.lower() in (
        "config.py",
        "settings.py",
        "env.py",
        "main.py",
        "app.py",
        "server.py",
    )
    or_pair_keys: set[str] = set()
    for node in _safe_ast_walk(tree):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            env_hits: list[str] = []
            has_real_literal = False
            for val in node.values:
                if isinstance(val, ast.Call):
                    res = _extract_python_env_from_call(
                        val,
                        os_aliases,
                        environ_aliases,
                        getenv_aliases,
                        decouple_aliases,
                        environs_aliases,
                    )
                    if res:
                        if res[1] == "getenv_default":
                            has_real_literal = True
                        else:
                            env_hits.append(res[0])
                        continue
                if isinstance(val, ast.Constant) and (
                    (
                        isinstance(val.value, str)
                        and not _is_named_placeholder(val.value)
                    )
                    or isinstance(val.value, (int, float, bool))
                ):
                    has_real_literal = True
            if not has_real_literal and len(env_hits) >= 2:
                cleaned_hits = [c for h in env_hits if (c := _clean_env_name(h))]
                if len(cleaned_hits) >= 2 and _is_valid_provider_group(
                    set(cleaned_hits)
                ):
                    collector.add_pair(set(cleaned_hits), primary=primary)
                    for eh in cleaned_hits:
                        or_pair_keys.add(eh)
                        collector.record(
                            eh,
                            f"{rel}:{node.lineno}:or_pair",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )

    try:
        py_reads = classify_python_env_ast(tree)
    except (_OverBudget, RecursionError):
        py_reads = {}
    for name, (kind, lineno, reason) in py_reads.items():
        if name in or_pair_keys and kind != "required":
            continue
        src = f"{rel}:{lineno}:{reason or kind}"
        if kind == "required":
            if is_provider_file:
                collector.record(
                    name,
                    src,
                    conditional_required=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    name,
                    src,
                    hard_required=True,
                    hard_in_core=is_core_file or reason == "base_settings_req",
                    direct_call_arg=reason == "call_arg",
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
        elif kind == "optional":
            if reason == "base_settings_empty":
                collector.record(
                    name,
                    src,
                    empty_str_settings=not is_provider_file,
                    optional_explicit=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    name,
                    src,
                    optional_explicit=True,
                    code_optional=True,
                    has_optional_if=reason == "optional_if",
                    primary=primary,
                    from_ast=True,
                )
        else:
            if reason == "empty_read":
                collector.record(
                    name,
                    src,
                    empty_str_settings=not is_provider_file,
                    optional_explicit=True,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
            elif reason == "conditional":
                collector.record(
                    name,
                    src,
                    conditional_required=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    name,
                    src,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )

    for node in class_defs:
        for base in node.bases:
            bname = _dotted_name(base).split(".")[-1]
            if bname in base_settings_names:
                _extract_base_settings_extras(node, rel, primary, collector, py_reads)
                break

    def _is_environ_obj(node: ast.AST) -> bool:
        d = _dotted_name(node)
        if d in environ_aliases:
            return True
        parts = d.split(".")
        return len(parts) == 2 and parts[0] in os_aliases and parts[1] == "environ"

    def _check_sdk_call(call: ast.Call, in_provider_branch: bool) -> None:
        if not primary:
            return
        fn = _dotted_name(call.func)
        if not fn:
            return
        parts = fn.split(".")
        leaf = parts[-1]
        resolved = imported_modules.get(parts[0], parts[0])
        full_resolved = ".".join([resolved, *parts[1:]]) if len(parts) > 1 else resolved
        cond_eff = in_provider_branch or is_provider_file

        base_url_str: str | None = None
        has_explicit_api_key = False
        explicit_key_env: str | None = None
        vertex_kw: bool | None = None
        model_str: str | None = None

        for kw in call.keywords:
            if kw.arg in ("base_url", "openai_api_base", "api_base"):
                s = _const_str(kw.value)
                if s:
                    base_url_str = s
            elif kw.arg in (
                "api_key",
                "openai_api_key",
                "anthropic_api_key",
                "google_api_key",
                "groq_api_key",
                "tavily_api_key",
            ):
                has_explicit_api_key = True
                if isinstance(kw.value, ast.Call):
                    res = _extract_python_env_from_call(
                        kw.value,
                        os_aliases,
                        environ_aliases,
                        getenv_aliases,
                        decouple_aliases,
                        environs_aliases,
                    )
                    if res:
                        explicit_key_env = res[0]
                elif isinstance(kw.value, ast.Subscript) and _is_environ_obj(
                    kw.value.value
                ):
                    explicit_key_env = _const_str(kw.value.slice)
            elif kw.arg == "vertexai":
                if isinstance(kw.value, ast.Constant) and isinstance(
                    kw.value.value, bool
                ):
                    vertex_kw = kw.value.value
            elif kw.arg in ("model", "model_name", "llm"):
                s = _const_str(kw.value)
                if s:
                    model_str = s

        if explicit_key_env and _clean_env_name(explicit_key_env):
            if (
                leaf in ("OpenAI", "AsyncOpenAI", "ChatOpenAI")
                and explicit_key_env.upper() != "OPENAI_API_KEY"
            ):
                collector.custom_openai_key_used = True
        elif (
            has_explicit_api_key
            and leaf in ("OpenAI", "AsyncOpenAI", "ChatOpenAI")
            and any(
                kw.arg == "api_key"
                and isinstance(kw.value, ast.Name)
                and kw.value.id.upper() != "OPENAI_API_KEY"
                for kw in call.keywords
            )
        ):
            collector.custom_openai_key_used = True

        if leaf in ("text_input", "Textbox") and any(
            isinstance(a, ast.Constant)
            and isinstance(a.value, str)
            and any(
                tok in a.value.lower()
                for tok in (
                    "api key",
                    "api_key",
                    "openai key",
                    "anthropic key",
                    "gemini key",
                    "token",
                )
            )
            for a in call.args
        ):
            collector.ui_key_input_signals = True

        if base_url_str:
            low_url = base_url_str.lower()
            for needle, mapped_key in BASE_URL_PROVIDER_MAP:
                if needle in low_url:
                    if mapped_key is None:
                        collector.local_llm_only_signals = True
                        return
                    if not has_explicit_api_key:
                        collector.cloud_llm_signals = True
                        collector.record(
                            mapped_key,
                            f"{rel}:{call.lineno}:base_url:{needle}",
                            sdk_implicit=not cond_eff,
                            sdk_conditional=cond_eff,
                            primary=primary,
                        )
                    return

        if leaf in ("ChatOllama", "Ollama", "OllamaLLM", "OllamaEmbeddings"):
            collector.local_llm_only_signals = True
            return

        if full_resolved == "vertexai.init" or (
            parts[0] == "vertexai" and leaf == "init"
        ):
            collector.vertex_explicit_true = True
            collector.record(
                "GOOGLE_CLOUD_PROJECT",
                f"{rel}:{call.lineno}:sdk:vertexai.init",
                sdk_implicit=True,
                primary=primary,
            )
            return

        if (
            len(parts) >= 2
            and parts[0] in livekit_plugin_aliases
            and leaf in ("LLM", "STT", "TTS", "RealtimeModel")
        ):
            plug = livekit_plugin_aliases[parts[0]]
            plug_key_map = {
                "deepgram": "DEEPGRAM_API_KEY",
                "cartesia": "CARTESIA_API_KEY",
                "elevenlabs": "ELEVEN_API_KEY",
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
                "google": "GOOGLE_API_KEY",
                "groq": "GROQ_API_KEY",
                "assemblyai": "ASSEMBLYAI_API_KEY",
                "rime": "RIME_API_KEY",
            }
            if plug == "google" and vertex_kw is True:
                collector.vertex_explicit_true = True
                collector.record(
                    "GOOGLE_CLOUD_PROJECT",
                    f"{rel}:{call.lineno}:sdk:vertex",
                    sdk_implicit=True,
                    primary=primary,
                )
            elif plug in plug_key_map and not has_explicit_api_key:
                collector.cloud_llm_signals = True
                collector.record(
                    plug_key_map[plug],
                    f"{rel}:{call.lineno}:sdk:livekit.{plug}",
                    sdk_implicit=not cond_eff,
                    sdk_conditional=cond_eff,
                    primary=primary,
                )
            return

        if full_resolved in (
            "google.genai.Client",
            "genai.Client",
            "langchain_google_genai.ChatGoogleGenerativeAI",
        ) or leaf in (
            "ChatGoogleGenerativeAI",
            "GenerativeModel",
            "GoogleLLMService",
            "GeminiMultimodalLiveLLMService",
        ):
            collector.cloud_llm_signals = True
            if vertex_kw is True:
                collector.vertex_explicit_true = True
                collector.record(
                    "GOOGLE_CLOUD_PROJECT",
                    f"{rel}:{call.lineno}:sdk:vertex",
                    sdk_implicit=True,
                    primary=primary,
                )
            elif not has_explicit_api_key:
                if full_resolved in ("google.genai.Client", "genai.Client"):
                    collector.record(
                        "GOOGLE_API_KEY",
                        f"{rel}:{call.lineno}:sdk:google.genai",
                        sdk_conditional=True,
                        primary=primary,
                    )
                    collector.record(
                        "GEMINI_API_KEY",
                        f"{rel}:{call.lineno}:sdk:google.genai",
                        sdk_conditional=True,
                        primary=primary,
                    )
                else:
                    collector.record(
                        "GOOGLE_API_KEY",
                        f"{rel}:{call.lineno}:sdk:{leaf}",
                        sdk_implicit=not cond_eff,
                        sdk_conditional=cond_eff,
                        primary=primary,
                    )
            return

        if leaf in PY_CONSTRUCTOR_SDK_KEYS:
            if not has_explicit_api_key:
                collector.cloud_llm_signals = True
                for key in PY_CONSTRUCTOR_SDK_KEYS[leaf]:
                    collector.record(
                        key,
                        f"{rel}:{call.lineno}:sdk:{leaf}",
                        sdk_implicit=not cond_eff,
                        sdk_from_ctor=not cond_eff,
                        sdk_conditional=cond_eff,
                        primary=primary,
                    )
            return

        if full_resolved in (
            "agents.Agent",
            "agents.Runner.run",
            "agents.Runner.run_sync",
            "agents.Runner.run_streamed",
        ):
            collector.cloud_llm_signals = True
            if model_str:
                low_m = model_str.lower()
                for pref, mkey in MODEL_PREFIX_TO_KEY.items():
                    if low_m.startswith(pref):
                        collector.record(
                            mkey,
                            f"{rel}:{call.lineno}:model:{model_str}",
                            sdk_implicit=not cond_eff,
                            sdk_conditional=cond_eff,
                            primary=primary,
                        )
                        return
            collector.record(
                "OPENAI_API_KEY",
                f"{rel}:{call.lineno}:sdk:openai_agents",
                sdk_conditional=True,
                primary=primary,
            )
            return

        if (
            leaf
            in ("Agent", "LlmAgent", "AssistantAgent", "OpenAIChatCompletionClient")
            and model_str
        ):
            low_m = model_str.lower()
            if low_m.startswith(("ollama:", "ollama/")):
                collector.local_llm_only_signals = True
                return
            for pref, mkey in MODEL_PREFIX_TO_KEY.items():
                if low_m.startswith(pref):
                    collector.cloud_llm_signals = True
                    collector.record(
                        mkey,
                        f"{rel}:{call.lineno}:model:{model_str}",
                        sdk_implicit=not cond_eff,
                        sdk_conditional=cond_eff,
                        primary=primary,
                    )
                    return

        if (
            full_resolved.startswith(("litellm.completion", "litellm.acompletion"))
            and model_str
        ):
            low_m = model_str.lower()
            if low_m.startswith(("ollama/", "ollama_chat/")):
                collector.local_llm_only_signals = True
                return
            for pref, mkey in MODEL_PREFIX_TO_KEY.items():
                if low_m.startswith(pref):
                    collector.cloud_llm_signals = True
                    collector.record(
                        mkey,
                        f"{rel}:{call.lineno}:litellm:{model_str}",
                        sdk_implicit=not cond_eff,
                        sdk_conditional=cond_eff,
                        primary=primary,
                    )
                    return

    def _if_splits_sdk_providers(stmt: ast.If) -> bool:
        if not isinstance(stmt, ast.If):
            return False
        branches: list[list[ast.stmt]] = []
        cur: ast.If | None = stmt
        while cur is not None:
            branches.append(cur.body)
            if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                cur = cur.orelse[0]
            else:
                if cur.orelse:
                    branches.append(cur.orelse)
                cur = None
        if len(branches) < 2:
            return False
        per_branch = [_branch_llm_sdk_keys(b) for b in branches]
        non_empty = [ks for ks in per_branch if ks]
        return len(non_empty) >= 2 and len(set().union(*non_empty)) >= 2

    def _branch_llm_sdk_keys(stmts: list[ast.stmt]) -> set[str]:
        found: set[str] = set()
        stack: list[ast.AST] = list(stmts)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(cur, ast.Call):
                fn = _dotted_name(cur.func)
                if fn:
                    leaf = fn.split(".")[-1]
                    has_key = any(
                        kw.arg
                        in (
                            "api_key",
                            "openai_api_key",
                            "anthropic_api_key",
                            "google_api_key",
                            "groq_api_key",
                        )
                        for kw in cur.keywords
                    )
                    if not has_key:
                        if leaf in PY_CONSTRUCTOR_SDK_KEYS:
                            for k in PY_CONSTRUCTOR_SDK_KEYS[leaf]:
                                if k in CORE_LLM_PROVIDER_KEYS:
                                    found.add(k)
                        elif leaf in (
                            "ChatGoogleGenerativeAI",
                            "GenerativeModel",
                            "GoogleLLMService",
                            "GeminiMultimodalLiveLLMService",
                        ):
                            found.add("GOOGLE_API_KEY")
            stack.extend(ast.iter_child_nodes(cur))
        return found

    def _match_splits_sdk_providers(stmt: ast.AST) -> bool:
        cases = getattr(stmt, "cases", None)
        if not cases or len(cases) < 2:
            return False
        non_empty = [ks for c in cases if (ks := _branch_llm_sdk_keys(c.body))]
        return len(non_empty) >= 2 and len(set().union(*non_empty)) >= 2

    def _walk_block(
        stmts: list[ast.stmt],
        in_provider_branch: bool,
    ) -> None:
        match_cls = getattr(ast, "Match", None)
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                if (
                    len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Subscript)
                    and _is_environ_obj(stmt.targets[0].value)
                ):
                    k_written = _const_str(stmt.targets[0].slice)
                    v_written = _const_str(stmt.value)
                    if (
                        k_written == "GOOGLE_GENAI_USE_VERTEXAI"
                        and v_written is not None
                    ):
                        if v_written.strip().lower() in ("false", "0", "no"):
                            collector.vertex_explicit_false = True
                        elif v_written.strip().lower() in ("true", "1", "yes"):
                            collector.vertex_explicit_true = True
                _walk_expr(stmt.value, in_provider_branch)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    _walk_expr(stmt.value, in_provider_branch)
            elif isinstance(stmt, ast.If):
                branch_flag = (
                    in_provider_branch
                    or _is_provider_if_test(stmt.test)
                    or _if_splits_sdk_providers(stmt)
                )
                _walk_expr(stmt.test, in_provider_branch)
                _walk_block(stmt.body, branch_flag)
                if stmt.orelse:
                    _walk_block(stmt.orelse, branch_flag)
            elif match_cls is not None and isinstance(stmt, match_cls):
                subject = getattr(stmt, "subject", None)
                branch_flag = (
                    in_provider_branch
                    or (subject is not None and _is_provider_if_test(subject))
                    or _match_splits_sdk_providers(stmt)
                )
                if subject is not None:
                    _walk_expr(subject, in_provider_branch)
                for case in getattr(stmt, "cases", ()):
                    guard = getattr(case, "guard", None)
                    if guard is not None:
                        _walk_expr(guard, branch_flag)
                    _walk_block(case.body, branch_flag)
            elif isinstance(stmt, ast.Try):
                _walk_block(stmt.body, in_provider_branch)
                for h in stmt.handlers:
                    _walk_block(h.body, True)
                if stmt.orelse:
                    _walk_block(stmt.orelse, in_provider_branch)
                if stmt.finalbody:
                    _walk_block(stmt.finalbody, in_provider_branch)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _walk_expr(dec, in_provider_branch)
                _walk_block(stmt.body, in_provider_branch)
            elif isinstance(stmt, ast.ClassDef):
                _walk_block(stmt.body, in_provider_branch)
            elif isinstance(
                stmt, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)
            ):
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        _walk_expr(child, in_provider_branch)
                if hasattr(stmt, "body"):
                    _walk_block(stmt.body, in_provider_branch)
                if hasattr(stmt, "orelse") and stmt.orelse:
                    _walk_block(stmt.orelse, True)
            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        _walk_expr(child, in_provider_branch)

    def _walk_expr(expr: ast.AST, in_provider_branch: bool) -> None:
        cond_eff = in_provider_branch or is_provider_file
        if isinstance(expr, ast.Call):
            fn = _dotted_name(expr.func)
            parts = fn.split(".") if fn else []
            is_third_party_env = bool(
                parts
                and (
                    (parts[0] in decouple_aliases and len(parts) == 1)
                    or parts[0] in environs_aliases
                    or REQUIRE_ENV_HELPER_RE.match(parts[-1])
                    or fn.endswith((".option", ".Option"))
                )
            )
            if is_third_party_env:
                res = _extract_python_env_from_call(
                    expr,
                    os_aliases,
                    environ_aliases,
                    getenv_aliases,
                    decouple_aliases,
                    environs_aliases,
                )
                if res:
                    key, kind, _ = res
                    if kind == "strict":
                        if cond_eff:
                            collector.record(
                                key,
                                f"{rel}:{expr.lineno}:cond_strict",
                                conditional_required=True,
                                primary=primary,
                                from_ast=True,
                            )
                        else:
                            collector.record(
                                key,
                                f"{rel}:{expr.lineno}:strict_read",
                                hard_required=True,
                                hard_in_core=is_core_file,
                                entrypoint_read=is_entrypoint,
                                primary=primary,
                                from_ast=True,
                            )
                    else:
                        collector.record(
                            key,
                            f"{rel}:{expr.lineno}:default_read",
                            optional_explicit=True,
                            code_optional=True,
                            primary=primary,
                            from_ast=True,
                        )
            _check_sdk_call(expr, in_provider_branch)
            for kw in expr.keywords:
                _walk_expr(kw.value, in_provider_branch)
            for arg in expr.args:
                _walk_expr(arg, in_provider_branch)
            _walk_expr(expr.func, in_provider_branch)
            return
        if isinstance(expr, ast.IfExp):
            _walk_expr(expr.test, in_provider_branch)
            _walk_expr(expr.body, True)
            _walk_expr(expr.orelse, True)
            return
        for child in ast.iter_child_nodes(expr):
            if isinstance(child, ast.expr):
                _walk_expr(child, in_provider_branch)

    try:
        _walk_block(tree.body, False)
    except RecursionError:
        pass


def _is_valid_provider_group(keys: set[str]) -> bool:
    if len(keys) < 2:
        return False
    if all(k in LLM_PROVIDER_KEYS or k == "OLLAMA_BASE_URL" for k in keys):
        return True
    if all(k in VOICE_PROVIDER_KEYS for k in keys):
        return True
    if all(k in TELEPHONY_PROVIDER_KEYS for k in keys):
        return True
    return keys == {"GEMINI_API_KEY", "GOOGLE_API_KEY"}


_TS_LANG_LOCK = threading.Lock()
_TS_LANGS: dict[str, Any] = {}


def _get_ts_parser(suffix: str) -> Any | None:
    if (
        tree_sitter is None
        or tree_sitter_typescript is None
        or tree_sitter_javascript is None
    ):
        return None
    key = "tsx" if suffix == ".tsx" else ("ts" if suffix == ".ts" else "js")
    lang = _TS_LANGS.get(key)
    if lang is None:
        with _TS_LANG_LOCK:
            lang = _TS_LANGS.get(key)
            if lang is None:
                if key == "tsx":
                    lang = tree_sitter.Language(tree_sitter_typescript.language_tsx())
                elif key == "ts":
                    lang = tree_sitter.Language(
                        tree_sitter_typescript.language_typescript()
                    )
                else:
                    lang = tree_sitter.Language(tree_sitter_javascript.language())
                _TS_LANGS[key] = lang
    return tree_sitter.Parser(lang)


def _ts_text(node: Any, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _strip_quotes(text: str) -> str:
    t = text.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"', "`"):
        return t[1:-1]
    return t


_TS_OPENAI_CTOR_NAMES = frozenset(
    {"OpenAI", "ChatOpenAI", "OpenAIEmbeddings", "OpenAILLM", "createOpenAI", "openai"}
)
_TS_OPENAI_CTOR_BYTES = tuple(name.encode("ascii") for name in _TS_OPENAI_CTOR_NAMES)
_TS_API_KEY_PROPS = frozenset({"apiKey", "openAIApiKey", "api_key"})
_TS_API_KEY_PROP_BYTES = tuple(prop.encode("ascii") for prop in _TS_API_KEY_PROPS)
_TS_OPENAI_CALL_RE = re.compile(
    r"\b(ChatOpenAI|OpenAIEmbeddings|OpenAILLM|OpenAI|createOpenAI|openai)\s*\("
)
_TS_OPENAI_EXPLICIT_KEY_RE = re.compile(
    r"(?:^|[{,\s])['\"]?(?:apiKey|openAIApiKey|api_key)['\"]?\s*(?::|,|\})"
)
_TS_CREATE_OPENAI_BIND_RE = re.compile(
    r"(?:\b(?:const|let|var)[ \t]+|(?:^|[;\n])[ \t]*)([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*=[ \t]*(?:[A-Za-z_$][A-Za-z0-9_$]*\.)?createOpenAI[ \t]*\("
)
_TS_OBJ_VAR_ASSIGN_RE = re.compile(
    r"(?:\b(?:const|let|var)[ \t]+|(?:^|[;\n])[ \t]*)([A-Za-z_$][A-Za-z0-9_$]*)(?:[ \t]*:[^=\n]{0,80})?[ \t]*=[ \t]*\{"
)
_TS_DECL_KEYWORD_RE = re.compile(r"\b(let|var|const)\s")
_TS_EXPR_ARROW_RE = re.compile(r"=>(?![ \t\n]*\{)")
_TS_ARROW_BLOCK_RE = re.compile(r"=>[ \t\n]*\{")
_TS_CONTINUE_CHARS = frozenset(".?:+-*/%&|^=<>,!")
_TS_PROP_API_KEY_ASSIGN_RE = re.compile(
    r"\b([A-Za-z_$][A-Za-z0-9_$]*)\.(?:apiKey|openAIApiKey|api_key)[ \t]*=(?!=)"
)
_TS_TYPED_PARAM_OBJ_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\??[ \t]*:[ \t]*\{")
_TS_TYPED_PARAM_API_KEY_RE = re.compile(
    r"(?:^|[{;,\s])['\"]?(?:apiKey|openAIApiKey|api_key)['\"]?[ \t]*:[ \t]*string\b(?![ \t]*\()"
)
_TS_IDENT_ONLY_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_TS_SPREAD_IDENT_RE = re.compile(r"\.\.\.[ \t]*([A-Za-z_$][A-Za-z0-9_$]*)\b")
_TS_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|'(?:\\.|[^'\\\n])*'?|\"(?:\\.|[^\"\\\n])*\"?|`(?:\\[\s\S]|[^`\\])*`?"
)
_TS_NON_NEWLINE_RE = re.compile(r"[^\n]")
_TS_CREATE_OPENAI_RHS_RE = re.compile(
    r"[ \t]*(?:[A-Za-z_$][A-Za-z0-9_$]*\.)?createOpenAI[ \t]*\("
)
_TS_AI_SDK_OPENAI_NAMED_IMPORT_RE = re.compile(
    r"""\bimport\s+(?:type\s+)?\{([^}]{0,400})\}\s*from\s*['"]@ai-sdk/openai['"]|\{([^}]{0,400})\}\s*=\s*require\s*\(\s*['"]@ai-sdk/openai['"]"""
)
_TS_CALL_OPEN_TAIL_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][A-Za-z0-9_$]*)\s*\(\s*$")
_TS_TEXT_SCAN_BUDGET = 65_536
_TS_BRACKET_RE = re.compile(r"[(){}\[\]]")
_TS_IMPORT_STMT_RE = re.compile(
    r"\bimport\b[^;]{0,600}?\bfrom\b|\bimport\s+[A-Za-z_$][A-Za-z0-9_$]*\s*="
)
_TS_DESTRUCTURE_DECL_RE = re.compile(r"\b(?:const|let|var)\s*([{\[])")
_TS_IDENT_TOKEN_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][A-Za-z0-9_$]*)")
_TS_PARAM_HEAD_EXCLUDED = frozenset({"if", "for", "while", "switch", "with"})
_TS_TRAILING_WORD_RE = re.compile(r"([A-Za-z_$][A-Za-z0-9_$]*)\s*$")
_TS_BRANCH_HEAD_WORDS = frozenset({"if", "for", "while", "with"})
_TS_CONDITIONAL_TYPES = frozenset(
    {
        "if_statement",
        "ternary_expression",
        "for_statement",
        "for_in_statement",
        "while_statement",
        "do_statement",
        "switch_statement",
        "try_statement",
    }
)
_TS_LOGICAL_OPS = frozenset({"&&", "||", "??"})
_TS_BINDING_FIELDS = {
    "arrow_function": "parameter",
    "catch_clause": "parameter",
    "for_in_statement": "left",
    "pair_pattern": "value",
    "assignment_pattern": "left",
    "object_assignment_pattern": "left",
}
_TS_BINDING_LISTS = frozenset(
    {
        "array_pattern",
        "rest_pattern",
        "object_pattern",
        "formal_parameters",
        "import_clause",
        "namespace_import",
    }
)
_TS_BINDING_IDENT_TYPES = frozenset(
    {"identifier", "shorthand_property_identifier_pattern"}
)
_TS_SCOPE_TYPES = frozenset(
    {
        "program",
        "function_declaration",
        "function_expression",
        "arrow_function",
        "method_definition",
        "generator_function_declaration",
        "generator_function",
    }
)
_TS_WRAPPER_TYPES = frozenset(
    {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
        "type_assertion",
    }
)


def _ts_unwrap_expr(node: Any) -> Any:
    cur = node
    for _ in range(8):
        if cur is None or cur.type not in _TS_WRAPPER_TYPES:
            return cur
        inner = cur.child_by_field_name("expression")
        if inner is None:
            named = [c for c in cur.named_children if c.type != "type_identifier"]
            inner = named[0] if named else None
        if inner is None or inner.id == cur.id:
            return cur
        cur = inner
    return cur


def _ts_callee_name(node: Any, src: bytes) -> tuple[str, bool]:
    callee = node.child_by_field_name(
        "constructor" if node.type == "new_expression" else "function"
    )
    if callee is None:
        return "", False
    if callee.type == "identifier":
        return _ts_text(callee, src).strip(), True
    if callee.type == "member_expression":
        prop = callee.child_by_field_name("property")
        if prop is not None:
            return _ts_text(prop, src).strip(), False
    return "", False


def _ts_is_require_of(node: Any, module: str, src: bytes) -> bool:
    if node is None or node.type != "call_expression":
        return False
    if _ts_callee_name(node, src) != ("require", True):
        return False
    args_n = node.child_by_field_name("arguments")
    first = args_n.named_children[0] if args_n and args_n.named_children else None
    return (
        first is not None
        and first.type == "string"
        and _strip_quotes(_ts_text(first, src)) == module
    )


def _ts_ident_in_scope(
    name: str,
    scope_chain: tuple[int, ...],
    scoped_set: set[tuple[int, str]],
    declared_in_scope: set[tuple[int, str]],
) -> bool:
    for sid in reversed(scope_chain):
        if (sid, name) in scoped_set:
            return True
        if (sid, name) in declared_in_scope:
            return False
    return False


def _ts_object_has_api_key_prop(
    obj_node: Any,
    src: bytes,
    scope_chain: tuple[int, ...] = (),
    scoped_vars_with_key: set[tuple[int, str]] | None = None,
    declared_in_scope: set[tuple[int, str]] | None = None,
) -> bool:
    obj = _ts_unwrap_expr(obj_node)
    if obj is None or obj.type != "object":
        return False
    for ch in obj.named_children:
        if ch.type == "pair":
            knode = ch.child_by_field_name("key")
            if (
                knode is not None
                and _strip_quotes(_ts_text(knode, src)) in _TS_API_KEY_PROPS
            ):
                return True
        elif ch.type == "shorthand_property_identifier":
            if _ts_text(ch, src).strip() in _TS_API_KEY_PROPS:
                return True
        elif (
            ch.type == "spread_element"
            and scoped_vars_with_key
            and declared_in_scope is not None
        ):
            for inner in ch.named_children:
                unwrapped = _ts_unwrap_expr(inner)
                if (
                    unwrapped is not None
                    and unwrapped.type == "identifier"
                    and _ts_ident_in_scope(
                        _ts_text(unwrapped, src).strip(),
                        scope_chain,
                        scoped_vars_with_key,
                        declared_in_scope,
                    )
                ):
                    return True
    return False


def _ts_object_type_has_api_key_prop(type_node: Any, src: bytes) -> bool:
    if type_node is None:
        return False
    stack: list[Any] = [type_node]
    seen = 0
    while stack and seen < 64:
        cur = stack.pop()
        seen += 1
        if cur.type == "property_signature":
            if any(c.type == "?" for c in cur.children):
                continue
            name_n = cur.child_by_field_name("name")
            if (
                name_n is not None
                and _strip_quotes(_ts_text(name_n, src)) in _TS_API_KEY_PROPS
            ):
                return True
            continue
        if cur.type in ("type_annotation", "object_type", "intersection_type"):
            stack.extend(cur.named_children)
    return False


def _ts_arg_passes_api_key(
    arg: Any,
    src: bytes,
    scope_chain: tuple[int, ...],
    scoped_vars_with_key: set[tuple[int, str]],
    declared_in_scope: set[tuple[int, str]],
) -> bool:
    if _ts_object_has_api_key_prop(
        arg, src, scope_chain, scoped_vars_with_key, declared_in_scope
    ):
        return True
    unwrapped = _ts_unwrap_expr(arg)
    return (
        unwrapped is not None
        and unwrapped.type == "identifier"
        and _ts_ident_in_scope(
            _ts_text(unwrapped, src).strip(),
            scope_chain,
            scoped_vars_with_key,
            declared_in_scope,
        )
    )


def _ts_decl_scope(
    name: str, scope_chain: tuple[int, ...], declared_in_scope: set[tuple[int, str]]
) -> int:
    for sid in reversed(scope_chain):
        if (sid, name) in declared_in_scope:
            return sid
    return scope_chain[-1]


def _ts_runs_unconditionally_in(node: Any, scope_id: int, src: bytes) -> bool:
    cur = node.parent
    for _ in range(256):
        if cur is None:
            return False
        if cur.id == scope_id:
            return True
        if cur.type in _TS_SCOPE_TYPES or cur.type in _TS_CONDITIONAL_TYPES:
            return False
        if cur.type == "binary_expression":
            op = cur.child_by_field_name("operator")
            if op is not None and _ts_text(op, src).strip() in _TS_LOGICAL_OPS:
                return False
        cur = cur.parent
    return False


def _ts_bound_names(node: Any, src: bytes) -> list[str]:
    field_name = _TS_BINDING_FIELDS.get(node.type)
    if field_name is not None:
        targets = [node.child_by_field_name(field_name)]
    else:
        targets = list(node.named_children)
    return [
        _ts_text(t, src).strip()
        for t in targets
        if t is not None and t.type in _TS_BINDING_IDENT_TYPES
    ]


def _ts_ast_openai_key_scan(root: Any, src: bytes) -> tuple[bool, frozenset[int]]:
    if not any(k in src for k in _TS_API_KEY_PROP_BYTES):
        return False, frozenset()
    if not any(tok in src for tok in _TS_OPENAI_CTOR_BYTES):
        return False, frozenset()

    scoped_vars_with_key: set[tuple[int, str]] = set()
    declared_in_scope: set[tuple[int, str]] = set()
    obj_var_nodes: list[tuple[str, Any, tuple[int, ...], Any]] = []
    bind_values: list[tuple[str, Any, tuple[int, ...], bool, Any]] = []
    uninit_keys: set[tuple[int, str]] = set()
    prop_key_assigns: list[tuple[str, Any, tuple[int, ...]]] = []
    openai_calls: list[tuple[str, str, bool, Any, tuple[int, ...]]] = []
    bare_calls: list[tuple[str, Any, tuple[int, ...]]] = []
    default_openai_aliases: set[str] = set()
    unkeyed_bindings: set[tuple[int, str]] = set()

    stack: list[tuple[Any, tuple[int, ...]]] = [(root, (root.id,))]
    while stack:
        node, scope_chain = stack.pop()
        ntype = node.type
        cur_scope = scope_chain[-1]
        next_chain = (
            scope_chain + (node.id,)
            if ntype in _TS_SCOPE_TYPES and node.id != cur_scope
            else scope_chain
        )
        if ntype == "variable_declarator":
            lhs = node.child_by_field_name("name")
            rhs = _ts_unwrap_expr(node.child_by_field_name("value"))
            if lhs is not None and lhs.type == "identifier":
                vname = _ts_text(lhs, src).strip()
                declared_in_scope.add((cur_scope, vname))
                if rhs is None:
                    uninit_keys.add((cur_scope, vname))
                else:
                    bind_values.append((vname, rhs, scope_chain, True, node))
                    if rhs.type == "object":
                        obj_var_nodes.append((vname, rhs, scope_chain, node))
            elif (
                lhs is not None
                and lhs.type == "object_pattern"
                and _ts_is_require_of(rhs, "@ai-sdk/openai", src)
            ):
                for prop in lhs.named_children:
                    if prop.type == "shorthand_property_identifier_pattern":
                        if _ts_text(prop, src).strip() == "openai":
                            default_openai_aliases.add("openai")
                    elif prop.type == "pair_pattern":
                        key_n = prop.child_by_field_name("key")
                        val_n = prop.child_by_field_name("value")
                        if (
                            key_n is not None
                            and val_n is not None
                            and val_n.type == "identifier"
                            and _strip_quotes(_ts_text(key_n, src)) == "openai"
                        ):
                            default_openai_aliases.add(_ts_text(val_n, src).strip())
        elif ntype == "assignment_expression":
            lhs = node.child_by_field_name("left")
            rhs = _ts_unwrap_expr(node.child_by_field_name("right"))
            if lhs is not None and rhs is not None:
                if lhs.type == "identifier":
                    vname = _ts_text(lhs, src).strip()
                    bind_values.append((vname, rhs, scope_chain, False, node))
                    if rhs.type == "object":
                        obj_var_nodes.append((vname, rhs, scope_chain, node))
                elif lhs.type == "member_expression":
                    obj_n = lhs.child_by_field_name("object")
                    prop_n = lhs.child_by_field_name("property")
                    if (
                        obj_n is not None
                        and obj_n.type == "identifier"
                        and prop_n is not None
                        and _ts_text(prop_n, src).strip() in _TS_API_KEY_PROPS
                    ):
                        prop_key_assigns.append(
                            (_ts_text(obj_n, src).strip(), node, scope_chain)
                        )
        elif ntype in ("required_parameter", "optional_parameter"):
            pat = node.child_by_field_name("pattern")
            tann = node.child_by_field_name("type")
            if pat is not None and pat.type == "identifier":
                vname = _ts_text(pat, src).strip()
                declared_in_scope.add((cur_scope, vname))
                if _ts_object_type_has_api_key_prop(tann, src):
                    scoped_vars_with_key.add((cur_scope, vname))
        elif ntype == "import_specifier":
            imported = node.child_by_field_name("name")
            alias = node.child_by_field_name("alias")
            local_n = alias if alias is not None else imported
            if local_n is not None:
                local_key = (cur_scope, _ts_text(local_n, src).strip())
                declared_in_scope.add(local_key)
                unkeyed_bindings.add(local_key)
            stmt = node.parent
            while stmt is not None and stmt.type != "import_statement":
                stmt = stmt.parent
            source = stmt.child_by_field_name("source") if stmt is not None else None
            if (
                imported is not None
                and alias is not None
                and source is not None
                and _ts_text(imported, src).strip() == "openai"
                and _strip_quotes(_ts_text(source, src)) == "@ai-sdk/openai"
            ):
                default_openai_aliases.add(_ts_text(alias, src).strip())
        elif ntype in _TS_BINDING_FIELDS or ntype in _TS_BINDING_LISTS:
            bind_scope = node.id if ntype == "arrow_function" else cur_scope
            for bname in _ts_bound_names(node, src):
                declared_in_scope.add((bind_scope, bname))
                unkeyed_bindings.add((bind_scope, bname))
        elif ntype in ("new_expression", "call_expression"):
            name, is_bare = _ts_callee_name(node, src)
            args_node = node.child_by_field_name("arguments")
            if name in _TS_OPENAI_CTOR_NAMES:
                openai_calls.append((ntype, name, is_bare, args_node, scope_chain))
            if ntype == "call_expression" and is_bare and args_node is not None:
                bare_calls.append((name, args_node, scope_chain))
        for ch in node.children:
            stack.append((ch, next_chain))

    if not openai_calls:
        return False, frozenset()

    late_ready: dict[tuple[int, str], int] = {}

    def keyed_at(pos: int, s_chain: tuple[int, ...]) -> set[tuple[int, str]]:
        if not late_ready:
            return scoped_vars_with_key
        return scoped_vars_with_key | {
            key
            for key, ready in late_ready.items()
            if ready <= pos and key[0] == s_chain[-1]
        }

    def _mark_late(key: tuple[int, str], ready: int) -> None:
        if key not in late_ready or ready < late_ready[key]:
            late_ready[key] = ready

    reassigned: set[tuple[int, str]] = set()
    nonobject_assigned: set[tuple[int, str]] = set()
    for vname, rhs, s_chain, is_decl, _ in bind_values:
        key = (_ts_decl_scope(vname, s_chain, declared_in_scope), vname)
        if not is_decl:
            reassigned.add(key)
        if rhs.type != "object":
            nonobject_assigned.add(key)

    for obj_name, assign_node, s_chain in prop_key_assigns:
        decl_scope = _ts_decl_scope(obj_name, s_chain, declared_in_scope)
        key = (decl_scope, obj_name)
        if (
            key not in reassigned
            and key not in uninit_keys
            and key not in unkeyed_bindings
            and _ts_runs_unconditionally_in(assign_node, decl_scope, src)
        ):
            _mark_late(key, assign_node.end_byte)
    scoped_vars_with_key -= unkeyed_bindings

    obj_values: dict[tuple[int, str], list[tuple[Any, tuple[int, ...], Any]]] = {}
    for vname, obj_n, s_chain, stmt in obj_var_nodes:
        key = (_ts_decl_scope(vname, s_chain, declared_in_scope), vname)
        if key not in nonobject_assigned and key not in unkeyed_bindings:
            obj_values.setdefault(key, []).append((obj_n, s_chain, stmt))
    for _ in range(3):
        added = False
        for key, values in obj_values.items():
            if key in scoped_vars_with_key or key in late_ready:
                continue
            if not all(
                _ts_object_has_api_key_prop(
                    obj_n,
                    src,
                    s_chain,
                    keyed_at(obj_n.start_byte, s_chain),
                    declared_in_scope,
                )
                for obj_n, s_chain, _ in values
            ):
                continue
            if key not in uninit_keys:
                scoped_vars_with_key.add(key)
                added = True
                continue
            ready = [
                stmt.end_byte
                for _, _, stmt in values
                if _ts_runs_unconditionally_in(stmt, key[0], src)
            ]
            if ready:
                _mark_late(key, min(ready))
                added = True
        if not added:
            break

    def _is_keyed_factory_call(rhs: Any, s_chain: tuple[int, ...]) -> bool:
        if rhs.type != "call_expression":
            return False
        if _ts_callee_name(rhs, src)[0] != "createOpenAI":
            return False
        args_n = rhs.child_by_field_name("arguments")
        return args_n is not None and any(
            _ts_arg_passes_api_key(
                arg, src, s_chain, keyed_at(rhs.start_byte, s_chain), declared_in_scope
            )
            for arg in args_n.named_children
        )

    factory_values: dict[tuple[int, str], list[tuple[bool, Any]]] = {}
    for vname, rhs, s_chain, is_decl, stmt in bind_values:
        key = (
            s_chain[-1]
            if is_decl
            else _ts_decl_scope(vname, s_chain, declared_in_scope),
            vname,
        )
        factory_values.setdefault(key, []).append(
            (_is_keyed_factory_call(rhs, s_chain), stmt)
        )
    factory_ready: dict[tuple[int, str], int] = {}
    for key, values in factory_values.items():
        if key in unkeyed_bindings or not all(keyed for keyed, _ in values):
            continue
        if key not in uninit_keys:
            factory_ready[key] = 0
            continue
        ready = [
            stmt.end_byte
            for _, stmt in values
            if _ts_runs_unconditionally_in(stmt, key[0], src)
        ]
        if ready:
            factory_ready[key] = min(ready)

    def _is_keyed_factory_ref(name: str, s_chain: tuple[int, ...], pos: int) -> bool:
        for sid in reversed(s_chain):
            if (sid, name) in factory_ready:
                return factory_ready[(sid, name)] <= pos and (
                    (sid, name) not in uninit_keys or sid == s_chain[-1]
                )
            if (sid, name) in declared_in_scope:
                return False
        return False

    keyed_model_arg_starts = frozenset(
        arg.start_byte
        for name, args_node, s_chain in bare_calls
        if _is_keyed_factory_ref(name, s_chain, args_node.start_byte)
        for arg in args_node.named_children
        if arg.type in ("string", "template_string")
    )

    if any(
        name in default_openai_aliases
        and (
            (key := (_ts_decl_scope(name, s_chain, declared_in_scope), name))
            not in declared_in_scope
            or key in unkeyed_bindings
        )
        for name, _, s_chain in bare_calls
    ):
        return False, keyed_model_arg_starts

    found = 0
    for ntype, name, is_bare, args_node, s_chain in openai_calls:
        call_pos = args_node.start_byte if args_node is not None else 0
        if (
            ntype == "call_expression"
            and is_bare
            and name == "openai"
            and _is_keyed_factory_ref("openai", s_chain, call_pos)
        ):
            continue
        found += 1
        call_keyed = keyed_at(call_pos, s_chain)
        has_key = args_node is not None and any(
            _ts_arg_passes_api_key(arg, src, s_chain, call_keyed, declared_in_scope)
            for arg in args_node.named_children
        )
        if not has_key:
            return False, keyed_model_arg_starts
    return found > 0, keyed_model_arg_starts


def _ts_scan_balanced(
    content: str, start: int, open_ch: str, close_ch: str, max_len: int = 4096
) -> int | None:
    depth = 1
    i = start
    limit = min(len(content), start + max_len)
    in_str = ""
    while i < limit and depth > 0:
        ch = content[i]
        if in_str:
            if ch == "\\" and i + 1 < limit:
                i += 2
                continue
            if ch == in_str:
                in_str = ""
        else:
            if ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "/" and i + 1 < limit and content[i + 1] == "/":
                nl = content.find("\n", i + 2, limit)
                i = limit if nl == -1 else nl + 1
                continue
            elif ch == "/" and i + 1 < limit and content[i + 1] == "*":
                end_c = content.find("*/", i + 2, limit)
                i = limit if end_c == -1 else end_c + 2
                continue
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
        i += 1
    return i if depth == 0 else None


def _ts_text_arg_passes_api_key(arg_text: str, vars_with_key: set[str]) -> bool:
    if _TS_OPENAI_EXPLICIT_KEY_RE.search(arg_text):
        return True
    if not vars_with_key:
        return False
    stripped = arg_text.strip()
    if stripped in vars_with_key:
        return True
    for part in stripped.split(","):
        tok = part.strip().rstrip("!").strip()
        if " as " in tok:
            tok = tok.split(" as ", 1)[0].strip()
        if _TS_IDENT_ONLY_RE.match(tok) and tok in vars_with_key:
            return True
    for sm in _TS_SPREAD_IDENT_RE.finditer(arg_text):
        if sm.group(1) in vars_with_key:
            return True
    return False


def _ts_mask_span(text: str) -> str:
    blank = _TS_NON_NEWLINE_RE.sub(" ", text)
    if text[0] not in ("'", '"', "`"):
        return blank
    if len(text) > 1 and text[-1] == text[0]:
        return text[0] + blank[1:-1] + text[-1]
    return text[0] + blank[1:]


def _ts_mask_comments_and_strings(content: str) -> str:
    return _TS_COMMENT_OR_STRING_RE.sub(lambda m: _ts_mask_span(m.group(0)), content)


def _ts_text_default_openai_locals(content: str) -> set[str]:
    locals_: set[str] = set()
    for m in _TS_AI_SDK_OPENAI_NAMED_IMPORT_RE.finditer(content):
        for spec in (m.group(1) or m.group(2) or "").split(","):
            tok = spec.strip()
            if tok.startswith("type "):
                tok = tok[5:].strip()
            parts = re.split(r"\s+as\s+|\s*:\s*", tok, maxsplit=1)
            if parts[0] == "openai":
                locals_.add(parts[-1].strip())
    return locals_


def _ts_text_paren_head(masked: str, close_idx: int) -> str | None:
    depth = 0
    for i in range(close_idx, max(-1, close_idx - 1024), -1):
        ch = masked[i]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                wm = _TS_TRAILING_WORD_RE.search(masked, max(0, i - 40), i)
                return wm.group(1) if wm else ""
    return None


def _ts_text_prev_token(masked: str, pos: int) -> tuple[int, bool]:
    j = pos - 1
    saw_newline = False
    while j >= 0 and masked[j].isspace():
        saw_newline = saw_newline or masked[j] == "\n"
        j -= 1
    return j, saw_newline


def _ts_text_is_branch_body(masked: str, pos: int) -> bool:
    j, saw_newline = _ts_text_prev_token(masked, pos)
    if j < 0 or masked[j] in ";{}":
        return False
    ch = masked[j]
    if ch == ")":
        head = _ts_text_paren_head(masked, j)
        return head is None or head in _TS_BRANCH_HEAD_WORDS
    if ch.isalnum() or ch in "_$'\"`]":
        wm = _TS_TRAILING_WORD_RE.search(masked, max(0, j - 40), j + 1)
        if wm is not None and wm.group(1) in ("else", "do"):
            return True
        return not saw_newline
    return True


@dataclass
class _TsTextLayout:
    masked: str
    brace_pos: list[int]
    brace_top: list[int]
    pattern_tokens: dict[str, dict[int, int | None]]
    func_bodies: set[int] = field(default_factory=set)
    arrow_starts: list[int] = field(default_factory=list)
    arrow_ends: list[int] = field(default_factory=list)
    decl_heads: list[int] = field(default_factory=list)
    _fscope_cache: dict[int, int] = field(default_factory=dict)

    def block_of(self, pos: int) -> int:
        i = bisect_left(self.brace_pos, pos)
        return self.brace_top[i - 1] if i else -1

    def function_scope_of_block(self, block: int) -> int:
        path: list[int] = []
        cur = block
        while cur >= 0 and cur not in self.func_bodies:
            cached = self._fscope_cache.get(cur)
            if cached is not None:
                cur = cached
                break
            path.append(cur)
            cur = self.block_of(cur)
        for seen in path:
            self._fscope_cache[seen] = cur
        return cur

    def call_scope_of(self, pos: int) -> int:
        i = bisect_right(self.arrow_starts, pos) - 1
        if i >= 0 and pos < self.arrow_ends[i]:
            return -2
        return self.function_scope_of_block(self.block_of(pos))

    def effective_block(self, block: int) -> int:
        cur = block
        for _ in range(64):
            if cur < 0:
                return cur
            j, _ = _ts_text_prev_token(self.masked, cur)
            if j < 0 or self.masked[j] in ";{}":
                cur = self.block_of(cur)
                continue
            wm = _TS_TRAILING_WORD_RE.search(self.masked, max(0, j - 8), j + 1)
            if wm is None or wm.group(1) != "static":
                return cur
            class_body = self.block_of(cur)
            cur = self.block_of(class_body) if class_body >= 0 else class_body
        return cur


@dataclass
class _TsTextKeyed:
    layout: _TsTextLayout | None = None
    ready: dict[str, int] = field(default_factory=dict)
    scopes: dict[str, frozenset[int]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.ready)

    def at(self, name: str, pos: int) -> bool:
        ready = self.ready.get(name)
        if ready is None or ready >= pos:
            return False
        scopes = self.scopes.get(name)
        if scopes is None:
            return True
        return self.layout is not None and self.layout.call_scope_of(pos) in scopes

    def names_at(self, pos: int) -> set[str]:
        return {name for name in self.ready if self.at(name, pos)}


def _ts_text_arrow_body(masked: str, pos: int) -> int | None:
    k = pos
    while k < len(masked) and masked[k].isspace():
        k += 1
    return k if k < len(masked) and masked[k] == "{" else None


def _ts_text_param_body(
    masked: str, open_idx: int, close_idx: int
) -> int | None | bool:
    n = len(masked)
    k = close_idx + 1
    while k < n and masked[k].isspace():
        k += 1
    if masked.startswith("=>", k):
        return _ts_text_arrow_body(masked, k + 2)
    if k < n and masked[k] == "{":
        wm = _TS_TRAILING_WORD_RE.search(masked, max(0, open_idx - 40), open_idx)
        if wm is not None and wm.group(1) in _TS_PARAM_HEAD_EXCLUDED:
            return False
        return k
    if k < n and masked[k] == ":":
        for j in range(k + 1, min(n, k + 200)):
            if masked.startswith("=>", j):
                return _ts_text_arrow_body(masked, j + 2)
            if masked[j] == "{":
                p, _ = _ts_text_prev_token(masked, j)
                if p >= 0 and masked[p] not in ":<|&,(=":
                    return j
        return None
    return False


def _ts_text_expr_arrow_end(masked: str, start: int) -> int:
    limit = min(len(masked), start + 4096)
    depth = 0
    last = ""
    k = start
    while k < limit:
        ch = masked[k]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return k
            depth -= 1
        elif depth == 0 and ch in ",;":
            return k
        elif depth == 0 and ch == "\n" and last and last not in _TS_CONTINUE_CHARS:
            nxt = k + 1
            while nxt < limit and masked[nxt].isspace():
                nxt += 1
            if nxt >= limit or masked[nxt] not in _TS_CONTINUE_CHARS:
                return k
        if not ch.isspace():
            last = ch
        k += 1
    return limit


def _ts_text_declarator(layout: _TsTextLayout, pos: int) -> str | None:
    masked = layout.masked
    j, _ = _ts_text_prev_token(masked, pos)
    if j < 0:
        return None
    if masked[j] != ",":
        wm = _TS_TRAILING_WORD_RE.search(masked, max(0, j - 8), j + 1)
        if wm is not None and wm.group(1) in ("let", "var", "const"):
            return wm.group(1)
        return None
    hi = bisect_left(layout.decl_heads, j)
    for idx in range(hi - 1, max(-1, hi - 9), -1):
        head = _TS_DECL_KEYWORD_RE.match(masked, layout.decl_heads[idx])
        if head is None or head.start() < j - 2048:
            break
        depth = 0
        ok = True
        for ch in masked[head.end() : j]:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
                if depth < 0:
                    ok = False
                    break
            elif ch == ";" and depth == 0:
                ok = False
                break
        if ok and depth == 0:
            return head.group(1)
    return None


def _ts_text_declarator_has_init(masked: str, end: int) -> bool:
    n = len(masked)
    k = end
    while k < n and masked[k] in " \t":
        k += 1
    if k >= n or masked[k] != ":":
        return masked.startswith("=", k) and not masked.startswith(("==", "=>"), k)
    depth = 0
    for i in range(k + 1, min(n, k + 400)):
        ch = masked[i]
        if ch in "([{<":
            depth += 1
        elif ch == ">" and masked[i - 1] == "=":
            continue
        elif ch in ")]}>":
            depth -= 1
            if depth < 0:
                return False
        elif depth == 0:
            if ch == "=":
                return masked[i + 1 : i + 2] not in ("=", ">")
            if ch in ",;":
                return False
            if ch == "\n":
                rest = masked[i + 1 : i + 80].lstrip()
                if not rest or rest[0] not in "|&=":
                    return False
    return False


def _ts_text_layout(masked: str) -> _TsTextLayout:
    brace_pos: list[int] = []
    brace_top: list[int] = []
    close_of: dict[int, int] = {}
    stacks: dict[str, list[int]] = {"(": [], "{": [], "[": []}
    openers = {")": "(", "}": "{", "]": "["}
    paren_pairs: list[tuple[int, int]] = []
    for bm in _TS_BRACKET_RE.finditer(masked):
        ch = bm.group(0)
        pos = bm.start()
        if ch in stacks:
            stacks[ch].append(pos)
        else:
            stack = stacks[openers[ch]]
            if stack:
                opened = stack.pop()
                close_of[opened] = pos
                if ch == ")":
                    paren_pairs.append((opened, pos))
        if ch in "{}":
            brace_pos.append(pos)
            brace_top.append(stacks["{"][-1] if stacks["{"] else -1)
    pattern_tokens: dict[str, dict[int, int | None]] = {}

    def _add_tokens(start: int, end: int, block: int | None) -> None:
        for t in _TS_IDENT_TOKEN_RE.finditer(masked, start, end):
            pattern_tokens.setdefault(t.group(1), {})[t.start()] = block

    func_bodies: set[int] = set()
    for open_idx, close_idx in paren_pairs:
        body = _ts_text_param_body(masked, open_idx, close_idx)
        if body is not False:
            _add_tokens(open_idx + 1, close_idx, body)
        if body is not False and body is not None:
            wm = _TS_TRAILING_WORD_RE.search(masked, max(0, open_idx - 40), open_idx)
            if wm is None or wm.group(1) != "catch":
                func_bodies.add(body)
    for m in _TS_ARROW_BLOCK_RE.finditer(masked):
        func_bodies.add(m.end() - 1)
    arrow_starts: list[int] = []
    arrow_ends: list[int] = []
    for m in _TS_EXPR_ARROW_RE.finditer(masked):
        start = m.end()
        if arrow_ends and start < arrow_ends[-1]:
            continue
        end = _ts_text_expr_arrow_end(masked, start)
        if arrow_ends and start == arrow_ends[-1]:
            arrow_ends[-1] = end
        else:
            arrow_starts.append(start)
            arrow_ends.append(end)
    decl_heads = [m.start() for m in _TS_DECL_KEYWORD_RE.finditer(masked)]
    for m in _TS_IMPORT_STMT_RE.finditer(masked):
        _add_tokens(m.start(), m.end(), None)
    for m in _TS_DESTRUCTURE_DECL_RE.finditer(masked):
        close_idx = close_of.get(m.start(1))
        if close_idx is not None:
            _add_tokens(m.start(1) + 1, close_idx, None)
    return _TsTextLayout(
        masked,
        brace_pos,
        brace_top,
        pattern_tokens,
        func_bodies,
        arrow_starts,
        arrow_ends,
        decl_heads,
    )


def _ts_text_binding_sites(
    layout: _TsTextLayout, name: str
) -> dict[int, tuple[str, int | None]]:
    masked = layout.masked
    esc = re.escape(name)
    sites: dict[int, tuple[str, int | None]] = {
        pos: ("body" if block is not None else "other", block)
        for pos, block in layout.pattern_tokens.get(name, {}).items()
    }
    site_re = re.compile(
        rf"(?P<assign>(?<![\w$.]){esc})(?:[ \t]*:[^=;\n(){{}}]{{0,80}})?[ \t]*=(?![=>])"
        rf"|\b(?:const|let|var)\s+(?P<loop>{esc})\s+(?:of|in)\b"
        rf"|\b(?:function\s*\*?|class)\s+(?P<decl>{esc})(?![\w$])"
        rf"|(?P<arrow>(?<![\w$.]){esc})\s*=>"
        rf"|(?:\b(?:let|var|const)\s+|,\s*)(?P<listed>{esc})(?![\w$])"
    )
    assign_re = re.compile(rf"{esc}(?:[ \t]*:[^=;\n(){{}}]{{0,80}})?[ \t]*=(?![=>])")
    for m in site_re.finditer(masked):
        kind = m.lastgroup or "decl"
        pos = m.start(kind)
        if kind in ("assign", "listed"):
            declarator = _ts_text_declarator(layout, pos)
            if declarator is not None and not _ts_text_declarator_has_init(
                masked, m.end(kind)
            ):
                if declarator != "const":
                    sites[pos] = ("uninit", layout.block_of(pos))
            elif (
                kind == "assign"
                or declarator is not None
                or assign_re.match(masked, pos)
            ):
                sites[pos] = ("assign", layout.block_of(pos))
        elif kind == "arrow":
            body = _ts_text_arrow_body(masked, m.end())
            sites[pos] = ("body" if body is not None else "other", body)
        else:
            sites[pos] = ("other", None)
    return sites


def _ts_text_group_by_block(
    layout: _TsTextLayout, positions: list[int]
) -> dict[int, list[int]]:
    groups: dict[int, list[int]] = {}
    for p in sorted(positions):
        if not _ts_text_is_branch_body(layout.masked, p):
            block = layout.effective_block(layout.block_of(p))
            groups.setdefault(block, []).append(p)
    return groups


def _ts_text_first_in_block(
    layout: _TsTextLayout,
    groups: dict[int, list[int]],
    after: int,
    block: int | None,
) -> int | None:
    if block is None:
        return None
    found = groups.get(layout.effective_block(block), [])
    i = bisect_right(found, after)
    return found[i] if i < len(found) else None


def _ts_text_keyed_names(
    layout: _TsTextLayout,
    sites_by_name: dict[str, dict[int, tuple[str, int | None]]],
    site_ready: dict[int, int],
) -> _TsTextKeyed:
    keyed = _TsTextKeyed(layout)
    for name, sites in sites_by_name.items():
        if not sites or not all(site in site_ready for site in sites):
            continue
        keyed.ready[name] = max(site_ready[site] for site in sites)
        late = {
            layout.function_scope_of_block(block if block is not None else -1)
            for site, (_, block) in sites.items()
            if site_ready[site] >= 0
        }
        if late:
            keyed.scopes[name] = frozenset(late)
    return keyed


def _ts_text_top_level(body: str) -> str:
    out: list[str] = []
    depth = 0
    for ch in body:
        if ch == "{":
            depth += 1
            out.append(ch if depth == 1 else " ")
        elif ch == "}":
            out.append(ch if depth == 1 else " ")
            depth -= 1
        else:
            out.append(ch if depth <= 1 else " ")
    return "".join(out)


def _ts_text_keyed_option_vars(content: str, layout: _TsTextLayout) -> _TsTextKeyed:
    masked = layout.masked
    scan_budget = _TS_TEXT_SCAN_BUDGET
    obj_sites: list[tuple[str, int, str]] = []
    for vm in _TS_OBJ_VAR_ASSIGN_RE.finditer(masked):
        if scan_budget <= 0:
            break
        span = min(4096, scan_budget)
        end = _ts_scan_balanced(masked, vm.end(), "{", "}", max_len=span)
        scan_budget -= (end - vm.end()) if end is not None else span
        if end is not None:
            obj_sites.append((vm.group(1), vm.start(1), content[vm.end() - 1 : end]))
    typed_keyed: dict[int, str] = {}
    for vm in _TS_TYPED_PARAM_OBJ_RE.finditer(masked):
        if scan_budget <= 0:
            break
        span = min(4096, scan_budget)
        end = _ts_scan_balanced(masked, vm.end(), "{", "}", max_len=span)
        scan_budget -= (end - vm.end()) if end is not None else span
        if end is not None and _TS_TYPED_PARAM_API_KEY_RE.search(
            _ts_text_top_level(content[vm.end() - 1 : end])
        ):
            typed_keyed[vm.start(1)] = vm.group(1)
    prop_assigns: dict[str, list[int]] = {}
    for m in _TS_PROP_API_KEY_ASSIGN_RE.finditer(masked):
        prop_assigns.setdefault(m.group(1), []).append(m.start())

    candidates = sorted(
        {name for name, _, _ in obj_sites}
        | set(typed_keyed.values())
        | set(prop_assigns)
    )[:32]
    sites_by_name = {name: _ts_text_binding_sites(layout, name) for name in candidates}
    obj_positions = {pos for _, pos, _ in obj_sites}
    for name, sites in sites_by_name.items():
        obj_assign_re = re.compile(
            rf"{re.escape(name)}(?:[ \t]*:[^=;\n(){{}}]{{0,80}})?[ \t]*=[ \t]*\{{"
        )
        for site, (kind, _) in sites.items():
            if kind != "assign" or site in obj_positions or scan_budget <= 0:
                continue
            am = obj_assign_re.match(masked, site)
            if am is None:
                continue
            span = min(4096, scan_budget)
            end = _ts_scan_balanced(masked, am.end(), "{", "}", max_len=span)
            scan_budget -= (end - am.end()) if end is not None else span
            if end is not None:
                obj_sites.append((name, site, content[am.end() - 1 : end]))
    base_ready: dict[int, int] = dict.fromkeys(typed_keyed, -1)
    for name, positions in prop_assigns.items():
        groups = _ts_text_group_by_block(layout, positions)
        for site, (kind, block) in sites_by_name.get(name, {}).items():
            if kind in ("assign", "body") and site not in base_ready:
                ready = _ts_text_first_in_block(layout, groups, site, block)
                if ready is not None:
                    base_ready[site] = ready

    keyed = _TsTextKeyed(layout)
    for _ in range(4):
        site_ready = dict(base_ready)
        keyed_obj: dict[str, list[int]] = {}
        for name, pos, body in obj_sites:
            if sites_by_name.get(name, {}).get(pos, ("",))[0] == "uninit":
                continue
            if pos not in site_ready and _ts_text_arg_passes_api_key(
                body, keyed.names_at(pos)
            ):
                site_ready[pos] = -1
                keyed_obj.setdefault(name, []).append(pos)
        for name, sites in sites_by_name.items():
            groups = _ts_text_group_by_block(layout, keyed_obj.get(name, []))
            for site, (kind, block) in sites.items():
                if kind == "uninit":
                    ready = _ts_text_first_in_block(layout, groups, site, block)
                    if ready is not None:
                        site_ready[site] = ready
        names = _ts_text_keyed_names(layout, sites_by_name, site_ready)
        if (names.ready, names.scopes) == (keyed.ready, keyed.scopes):
            break
        keyed = names
    return keyed


def _ts_text_keyed_factory_bindings(
    content: str, layout: _TsTextLayout, vars_with_key: _TsTextKeyed
) -> _TsTextKeyed:
    if "createOpenAI" not in content:
        return _TsTextKeyed(layout)
    masked = layout.masked
    names = {m.group(1) for m in _TS_CREATE_OPENAI_BIND_RE.finditer(masked)}
    sites_by_name: dict[str, dict[int, tuple[str, int | None]]] = {}
    site_ready: dict[int, int] = {}
    for name in names:
        assign_re = re.compile(
            rf"{re.escape(name)}(?:[ \t]*:[^=;\n(){{}}]{{0,80}})?[ \t]*=(?![=>])"
        )

        def _is_keyed_factory_site(pos: int) -> bool:
            am = assign_re.match(masked, pos)
            fm = _TS_CREATE_OPENAI_RHS_RE.match(masked, am.end()) if am else None
            if fm is None:
                return False
            end = _ts_scan_balanced(content, fm.end(), "(", ")")
            return end is not None and _ts_text_arg_passes_api_key(
                content[fm.end() : end - 1], vars_with_key.names_at(pos)
            )

        sites = _ts_text_binding_sites(layout, name)
        assigns = [pos for pos, (kind, _) in sites.items() if kind == "assign"]
        if not all(_is_keyed_factory_site(pos) for pos in assigns):
            continue
        sites_by_name[name] = sites
        groups = _ts_text_group_by_block(layout, assigns)
        for site, (kind, block) in sites.items():
            if kind == "assign":
                site_ready[site] = -1
            elif kind == "uninit":
                first = _ts_text_first_in_block(layout, groups, site, block)
                if first is not None:
                    site_ready[site] = first
    return _ts_text_keyed_names(layout, sites_by_name, site_ready)


def _ts_text_openai_key_scan(content: str) -> tuple[bool, _TsTextKeyed]:
    if not any(k in content for k in _TS_API_KEY_PROPS):
        return False, _TsTextKeyed()
    if _TS_OPENAI_CALL_RE.search(content) is None:
        return False, _TsTextKeyed()
    layout = _ts_text_layout(_ts_mask_comments_and_strings(content))
    masked = layout.masked
    vars_with_key = _ts_text_keyed_option_vars(content, layout)
    default_locals = (
        _ts_text_default_openai_locals(content)
        if "@ai-sdk/openai" in content
        else set()
    )
    keyed_factory_bindings = _ts_text_keyed_factory_bindings(
        content, layout, vars_with_key
    )
    for local in default_locals - {"openai"}:
        if re.search(rf"(?<![\w$.]){re.escape(local)}\s*\(", masked):
            return False, keyed_factory_bindings

    found = 0
    for m in _TS_OPENAI_CALL_RE.finditer(content):
        callee = m.group(1)
        prefix = content[max(0, m.start() - 24) : m.start()]
        if re.search(r"\b(?:function|class|interface|type|import|from)\s+$", prefix):
            continue
        if (
            callee == "openai"
            and keyed_factory_bindings.at("openai", m.start())
            and not re.search(r"\bnew\s+$", prefix)
            and not prefix.rstrip().endswith(".")
        ):
            continue
        end = _ts_scan_balanced(content, m.end(), "(", ")")
        if end is None:
            return False, keyed_factory_bindings
        found += 1
        arg_text = content[m.end() : end - 1]
        if not _ts_text_arg_passes_api_key(arg_text, vars_with_key.names_at(m.start())):
            return False, keyed_factory_bindings
    return found > 0, keyed_factory_bindings


def _ts_text_model_str_outside_keyed_factory(
    content: str, start: int, end: int, pref: str, keyed_bindings: _TsTextKeyed
) -> bool:
    for quote in ("'", '"'):
        needle = quote + pref
        i = content.find(needle, start, end)
        while i != -1:
            tail = _TS_CALL_OPEN_TAIL_RE.search(content, max(0, i - 120), i)
            if tail is None or not keyed_bindings.at(tail.group(1), i):
                return True
            i = content.find(needle, i + 1, end)
    return False


def _ts_ast_model_str_outside_keyed_factory(
    src: bytes, start: int, end: int, pref: str, keyed_starts: frozenset[int]
) -> bool:
    for quote in (b"'", b'"'):
        needle = quote + pref.encode("utf-8")
        i = src.find(needle, start, end)
        while i != -1:
            if i not in keyed_starts:
                return True
            i = src.find(needle, i + 1, end)
    return False


def _extract_ts_env_fallback(
    content: str,
    rel: str,
    primary: bool,
    is_entrypoint: bool,
    collector: EnvCollector,
) -> None:
    is_provider_file = _is_provider_adapter_path(rel)
    is_clients_file = not is_entrypoint and "clients" in {
        p.lower() for p in Path(rel).parts[:-1]
    }
    has_custom_base_url = bool(
        re.search(
            r"\b(?:baseURL|baseUrl|base_url)\s*:\s*['\"`][^'\"`]*(?:localhost|127\.0\.0\.1|ollama|azure|github|foundry|docker|11434)",
            content,
            re.IGNORECASE,
        )
    )
    has_azure_in_file = "AZURE_OPENAI_" in content
    has_explicit_api_key, keyed_factory_bindings = _ts_text_openai_key_scan(content)
    is_core = is_entrypoint or Path(rel).name.lower() in (
        "env.ts",
        "env.js",
        "config.ts",
        "config.js",
        "server.ts",
        "index.ts",
        "main.ts",
    )

    if primary:
        for m in re.finditer(
            r"""(?:import\s+(?:[^;]{0,400}\s+from\s+)?|require\s*\(\s*)['"]([^'"\n]{1,200})['"]""",
            content,
        ):
            mod = m.group(1)
            line = content.count("\n", 0, m.start()) + 1
            if mod in JS_IMPORT_SDK_KEYS:
                if mod in (
                    "openai",
                    "@ai-sdk/openai",
                    "@langchain/openai",
                    "@llamaindex/openai",
                ) and (
                    has_custom_base_url or has_azure_in_file or has_explicit_api_key
                ):
                    continue
                if mod == "@google/genai":
                    collector.cloud_llm_signals = True
                    collector.record(
                        "GEMINI_API_KEY",
                        f"{rel}:{line}:sdk:{mod}",
                        sdk_conditional=True,
                        primary=primary,
                    )
                    collector.record(
                        "GOOGLE_API_KEY",
                        f"{rel}:{line}:sdk:{mod}",
                        sdk_conditional=True,
                        primary=primary,
                    )
                else:
                    if JS_IMPORT_SDK_KEYS[mod]:
                        collector.cloud_llm_signals = True
                    for key in JS_IMPORT_SDK_KEYS[mod]:
                        is_lk_core = key.startswith("LIVEKIT_")
                        collector.record(
                            key,
                            f"{rel}:{line}:sdk:{mod}",
                            sdk_implicit=is_lk_core or not is_provider_file,
                            sdk_from_import=True,
                            sdk_conditional=(not is_lk_core) and is_provider_file,
                            primary=primary,
                        )
            elif "ollama" in mod.lower():
                collector.local_llm_only_signals = True

        for m in re.finditer(
            r"""\b(?:Agent|Mastra|openai|anthropic|google|groq|mistral)\s*\(([^)]{0,400})\)""",
            content,
        ):
            arg_txt = m.group(1)
            line = content.count("\n", 0, m.start()) + 1
            for pref, mkey in MODEL_PREFIX_TO_KEY.items():
                if f'"{pref}' in arg_txt or f"'{pref}" in arg_txt:
                    if (
                        mkey == "OPENAI_API_KEY"
                        and keyed_factory_bindings
                        and not _ts_text_model_str_outside_keyed_factory(
                            content, m.start(1), m.end(1), pref, keyed_factory_bindings
                        )
                    ):
                        continue
                    collector.cloud_llm_signals = True
                    collector.record(
                        mkey,
                        f"{rel}:{line}:ts_model:{pref}",
                        sdk_implicit=not is_provider_file,
                        sdk_conditional=is_provider_file,
                        primary=primary,
                    )

    for m in re.finditer(
        r"""\b([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*['"`]([A-Z][A-Z0-9_]{1,80})['"`]""",
        content,
    ):
        if REQUIRE_ENV_HELPER_RE.match(m.group(1)):
            line = content.count("\n", 0, m.start()) + 1
            collector.record(
                m.group(2),
                f"{rel}:{line}:ts_requireEnv",
                hard_required=not is_provider_file,
                hard_in_core=is_core and not is_provider_file,
                conditional_required=is_provider_file,
                entrypoint_read=is_entrypoint,
                primary=primary,
                from_ast=True,
            )

    var_to_env: dict[str, tuple[str, int]] = {}
    for m in re.finditer(
        r"""(?:const|let|var)\s*\{([^}]{1,600})\}\s*=\s*(?:process\.env|import\.meta\.env|Bun\.env)\b""",
        content,
    ):
        line = content.count("\n", 0, m.start()) + 1
        for item in m.group(1).split(","):
            part = item.strip()
            if not part:
                continue
            has_default = "=" in part
            left = part.split("=", 1)[0].strip()
            key_raw = left.split(":", 1)[0].strip()
            alias_raw = left.split(":", 1)[1].strip() if ":" in left else key_raw
            if not ENV_VAR_RE.match(key_raw):
                continue
            if has_default:
                collector.record(
                    key_raw,
                    f"{rel}:{line}:ts_destruct_default",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                if alias_raw:
                    var_to_env[alias_raw] = (key_raw, line)
                collector.record(
                    key_raw,
                    f"{rel}:{line}:ts_destruct",
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )

    env_expr_re = re.compile(
        r"""(?:process\.env|import\.meta\.env|Bun\.env)\.([A-Z][A-Z0-9_]{1,80})"""
        r"""|(?:process\.env|import\.meta\.env|Bun\.env)\[\s*['"`]([A-Z][A-Z0-9_]{1,80})['"`]\s*\]"""
        r"""|(?:Deno\.env\.get|process\.env\.get)\s*\(\s*['"`]([A-Z][A-Z0-9_]{1,80})['"`]\s*\)"""
    )

    lines = content.splitlines()
    for m in env_expr_re.finditer(content):
        key = m.group(1) or m.group(2) or m.group(3)
        if not key:
            continue
        start, end = m.start(), m.end()
        line_idx = content.count("\n", 0, start)
        line_no = line_idx + 1
        line_start = content.rfind("\n", 0, start) + 1
        line_end = content.find("\n", end)
        if line_end == -1:
            line_end = len(content)
        before_on_line = content[line_start:start]
        after_on_line = content[end:line_end]
        after_stripped = after_on_line.lstrip()

        if re.match(r"^=(?!=)", after_stripped):
            continue

        bind_m = re.search(
            r"""(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*$""",
            before_on_line,
        )
        if bind_m:
            var_to_env[bind_m.group(1)] = (key, line_no)

        if after_stripped.startswith("!") and not after_stripped.startswith("!="):
            collector.record(
                key,
                f"{rel}:{line_no}:ts_non_null",
                hard_required=not is_provider_file,
                hard_in_core=is_core and not is_provider_file,
                conditional_required=is_provider_file,
                entrypoint_read=is_entrypoint,
                primary=primary,
                from_ast=True,
            )
            continue

        after_norm = re.sub(r"^(?:\?\.|\.)trim\(\s*\)", "", after_stripped).lstrip()
        fb_m = re.match(r"^(\?\?|\|\|)\s*(.+)$", after_norm)
        if fb_m:
            rhs = fb_m.group(2).strip().rstrip(";,)")
            other_m = env_expr_re.match(rhs)
            if other_m:
                other_key = other_m.group(1) or other_m.group(2) or other_m.group(3)
                k1, k2 = _clean_env_name(key), _clean_env_name(other_key or "")
                if k1 and k2 and _is_valid_provider_group({k1, k2}):
                    collector.add_pair({k1, k2}, primary=primary)
                    collector.record(
                        k1,
                        f"{rel}:{line_no}:ts_or_pair",
                        conditional_required=True,
                        primary=primary,
                        from_ast=True,
                    )
                    collector.record(
                        k2,
                        f"{rel}:{line_no}:ts_or_pair",
                        conditional_required=True,
                        primary=primary,
                        from_ast=True,
                    )
                continue
            if "throw " in rhs:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_or_throw",
                    hard_required=not is_provider_file,
                    hard_in_core=is_core and not is_provider_file,
                    conditional_required=is_provider_file,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
                continue
            if rhs in ("undefined", "null"):
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_env",
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
                continue
            if rhs in ('""', "''", "``"):
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_empty_default",
                    empty_str_settings=not is_provider_file,
                    optional_explicit=True,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
                continue
            if (
                rhs
                and rhs[0] in ("'", '"', "`")
                and _is_named_placeholder(_strip_quotes(rhs))
            ):
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_placeholder_default",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
                continue
            collector.record(
                key,
                f"{rel}:{line_no}:ts_fallback",
                optional_explicit=True,
                code_optional=True,
                primary=primary,
                from_ast=True,
            )
            continue

        next_line_stripped = (
            lines[line_idx + 1].lstrip() if line_idx + 1 < len(lines) else ""
        )
        if re.match(r"^\?(?!\.|\?)", after_norm) or (
            not after_norm and re.match(r"^\?(?!\.|\?)", next_line_stripped)
        ):
            ternary_window = after_norm or next_line_stripped
            if "throw " in ternary_window:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_ternary_throw",
                    hard_required=not is_provider_file,
                    hard_in_core=is_core and not is_provider_file,
                    conditional_required=is_provider_file,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_ternary",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
            continue

        if re.match(r"^(?:===|!==|==|!=)", after_norm):
            window = "\n".join(lines[line_idx : min(len(lines), line_idx + 4)])
            if (
                re.search(r"\bif\s*\(", before_on_line)
                and re.match(r"^(?:===|==)\s*(?:undefined|null|['\"]['\"])", after_norm)
                and ("throw " in window or "process.exit" in window)
            ):
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_guard_throw",
                    hard_required=not is_provider_file,
                    hard_in_core=is_core and not is_provider_file,
                    conditional_required=is_provider_file,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_compare",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
            continue

        if re.search(r"\bif\s*\(\s*!\s*$", before_on_line):
            window = "\n".join(lines[line_idx : min(len(lines), line_idx + 4)])
            if "throw " in window or "process.exit" in window or "Deno.exit" in window:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_guard_throw",
                    hard_required=not is_provider_file,
                    hard_in_core=is_core and not is_provider_file,
                    conditional_required=is_provider_file,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    key,
                    f"{rel}:{line_no}:ts_bool_neg",
                    optional_explicit=True,
                    code_optional=True,
                    has_optional_if=True,
                    primary=primary,
                    from_ast=True,
                )
            continue

        if re.search(r"(?:\bif\s*\(\s*|Boolean\s*\(\s*|!\s*)$", before_on_line):
            collector.record(
                key,
                f"{rel}:{line_no}:ts_optional_if",
                optional_explicit=True,
                code_optional=True,
                has_optional_if=True,
                primary=primary,
                from_ast=True,
            )
            continue

        prop_m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*$", before_on_line)
        if (
            prop_m
            and prop_m.group(1).lower() in TS_REQUIRED_PROP_NAMES
            and not _is_observability_var(key)
            and not is_provider_file
            and not is_clients_file
        ):
            collector.record(
                key,
                f"{rel}:{line_no}:ts_prop:{prop_m.group(1)}",
                soft_required=True,
                direct_call_arg=True,
                entrypoint_read=is_entrypoint,
                primary=primary,
                from_ast=True,
            )
            continue

        collector.record(
            key,
            f"{rel}:{line_no}:ts_env",
            conditional_required=is_provider_file,
            entrypoint_read=is_entrypoint,
            primary=primary,
            from_ast=True,
        )

    for vname, (ek, _) in var_to_env.items():
        esc = re.escape(vname)
        for gm in re.finditer(
            rf"\bif\s*\(\s*(?:!\s*{esc}|{esc}\s*(?:===|==)\s*(?:undefined|null|['\"]['\"]))\s*\)",
            content,
        ):
            gline_idx = content.count("\n", 0, gm.start())
            window = "\n".join(lines[gline_idx : min(len(lines), gline_idx + 4)])
            if "throw " in window or "process.exit" in window or "Deno.exit" in window:
                collector.record(
                    ek,
                    f"{rel}:{gline_idx + 1}:ts_var_guard",
                    hard_required=not is_provider_file,
                    hard_in_core=is_core and not is_provider_file,
                    conditional_required=is_provider_file,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )
        for om in re.finditer(
            rf"(?:\bif\s*\(\s*{esc}\s*\)|!\s*{esc}\s*&&|\b{esc}\s*\?(?!\.|\?))",
            content,
        ):
            oline_idx = content.count("\n", 0, om.start())
            window = "\n".join(lines[oline_idx : min(len(lines), oline_idx + 4)])
            if "else" in window and ("throw " in window or "process.exit" in window):
                continue
            collector.record(
                ek,
                f"{rel}:{oline_idx + 1}:ts_var_optional_if",
                optional_explicit=True,
                code_optional=True,
                has_optional_if=True,
                primary=primary,
                from_ast=True,
            )


def _extract_ts_env_ast(
    content: str,
    suffix: str,
    rel: str,
    primary: bool,
    is_entrypoint: bool,
    collector: EnvCollector,
) -> None:
    if _is_minified_js(content):
        return
    if not is_entrypoint and not _TS_ENV_PREFILTER_RE.search(content):
        return
    parser = _get_ts_parser(suffix)
    if parser is None:
        _extract_ts_env_fallback(content, rel, primary, is_entrypoint, collector)
        return

    src = content.encode("utf-8", errors="replace")
    tree = parser.parse(src)
    root = tree.root_node

    is_provider_file = _is_provider_adapter_path(rel)
    is_clients_file = not is_entrypoint and "clients" in {
        p.lower() for p in Path(rel).parts[:-1]
    }
    has_custom_base_url = bool(
        re.search(
            r"\b(?:baseURL|baseUrl|base_url)\s*:\s*['\"`][^'\"`]*(?:localhost|127\.0\.0\.1|ollama|azure|github|foundry|docker|11434)",
            content,
            re.IGNORECASE,
        )
    )
    has_azure_in_file = "AZURE_OPENAI_" in content
    has_explicit_api_key, keyed_model_arg_starts = _ts_ast_openai_key_scan(root, src)

    env_obj_aliases: set[str] = set()
    var_to_env: dict[str, tuple[str, int]] = {}

    def _in_provider_branch(node: Any) -> bool:
        p = node.parent
        while p is not None:
            if p.type == "switch_case":
                return True
            if p.type == "if_statement":
                cond = p.child_by_field_name("condition")
                if cond is not None:
                    if (
                        node.start_byte >= cond.start_byte
                        and node.end_byte <= cond.end_byte
                    ):
                        p = p.parent
                        continue
                    ct = _ts_text(cond, src)
                    if PROVIDER_BRANCH_RE.search(ct) or "process.env." in ct:
                        return True
            p = p.parent
        return False

    def _record_ts_model_strings(node: Any, args_node: Any, line: int) -> None:
        arg_txt = _ts_text(args_node, src)
        for pref, mkey in MODEL_PREFIX_TO_KEY.items():
            if f'"{pref}' in arg_txt or f"'{pref}" in arg_txt:
                if (
                    mkey == "OPENAI_API_KEY"
                    and keyed_model_arg_starts
                    and not _ts_ast_model_str_outside_keyed_factory(
                        src,
                        args_node.start_byte,
                        args_node.end_byte,
                        pref,
                        keyed_model_arg_starts,
                    )
                ):
                    continue
                collector.cloud_llm_signals = True
                in_cond = _in_provider_branch(node) or is_provider_file
                collector.record(
                    mkey,
                    f"{rel}:{line}:ts_model:{pref}",
                    sdk_implicit=not in_cond,
                    sdk_conditional=in_cond,
                    primary=primary,
                )

    def _is_env_root_expr(node: Any) -> bool:
        txt = _ts_text(node, src).strip()
        return (
            txt in ("process.env", "import.meta.env", "Bun.env")
            or txt in env_obj_aliases
        )

    def _env_key_from_node(node: Any) -> str | None:
        if node.type == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if obj is not None and prop is not None and _is_env_root_expr(obj):
                return _ts_text(prop, src).strip()
        elif node.type == "subscript_expression":
            obj = node.child_by_field_name("object")
            idx = node.child_by_field_name("index")
            if obj is not None and idx is not None and _is_env_root_expr(obj):
                raw = _ts_text(idx, src).strip()
                if raw and raw[0] in ("'", '"', "`"):
                    return _strip_quotes(raw)
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if (
                fn is not None
                and args is not None
                and _ts_text(fn, src).strip() in ("Deno.env.get", "process.env.get")
            ):
                for ch in args.named_children:
                    raw = _ts_text(ch, src).strip()
                    if raw and raw[0] in ("'", '"', "`"):
                        return _strip_quotes(raw)
                    break
        return None

    def _classify_env_use(node: Any, key: str) -> None:
        line = node.start_point[0] + 1
        p = node.parent
        if p is not None and p.type == "assignment_expression":
            left = p.child_by_field_name("left")
            if left is not None and left.id == node.id:
                return

        if p is not None and p.type == "non_null_expression":
            in_cond = _in_provider_branch(node) or is_provider_file
            collector.record(
                key,
                f"{rel}:{line}:ts_non_null",
                hard_required=not in_cond,
                conditional_required=in_cond,
                entrypoint_read=is_entrypoint,
                primary=primary,
                from_ast=True,
            )
            return

        if p is not None and p.type == "binary_expression":
            op_node = p.child_by_field_name("operator")
            left = p.child_by_field_name("left")
            right = p.child_by_field_name("right")
            op = _ts_text(op_node, src).strip() if op_node else ""
            if (
                op in ("??", "||")
                and left is not None
                and left.id == node.id
                and right is not None
            ):
                other_key = _env_key_from_node(right)
                if other_key:
                    k1, k2 = _clean_env_name(key), _clean_env_name(other_key)
                    if k1 and k2 and _is_valid_provider_group({k1, k2}):
                        collector.add_pair({k1, k2}, primary=primary)
                        collector.record(
                            k1,
                            f"{rel}:{line}:ts_or_pair",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )
                        collector.record(
                            k2,
                            f"{rel}:{line}:ts_or_pair",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )
                    else:
                        in_cond = _in_provider_branch(node) or is_provider_file
                        if k1:
                            collector.record(
                                k1,
                                f"{rel}:{line}:ts_or_primary",
                                soft_required=not in_cond,
                                conditional_required=in_cond,
                                entrypoint_read=is_entrypoint,
                                primary=primary,
                                from_ast=True,
                            )
                        if k2:
                            collector.record(
                                k2,
                                f"{rel}:{line}:ts_or_alias",
                                optional_explicit=True,
                                primary=primary,
                                from_ast=True,
                            )
                    return
                rtxt = _ts_text(right, src).strip()
                if "throw " in rtxt:
                    if is_provider_file or _in_provider_branch(node):
                        collector.record(
                            key,
                            f"{rel}:{line}:ts_or_throw",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )
                    else:
                        collector.record(
                            key,
                            f"{rel}:{line}:ts_or_throw",
                            hard_required=True,
                            hard_in_core=is_entrypoint,
                            entrypoint_read=is_entrypoint,
                            primary=primary,
                            from_ast=True,
                        )
                    return
                unq = _strip_quotes(rtxt)
                if rtxt[0:1] in ("'", '"', "`") and _is_named_placeholder(unq):
                    in_cond = _in_provider_branch(node) or is_provider_file
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_placeholder_default",
                        soft_required=not in_cond,
                        conditional_required=in_cond,
                        entrypoint_read=is_entrypoint,
                        primary=primary,
                        from_ast=True,
                    )
                    return
                if rtxt[0:1] in ("'", '"', "`") and unq == "":
                    in_cond = _in_provider_branch(node) or is_provider_file
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_empty_default",
                        empty_str_settings=not in_cond,
                        optional_explicit=True,
                        entrypoint_read=is_entrypoint,
                        primary=primary,
                        from_ast=True,
                    )
                    return
                if rtxt in ("undefined", "null"):
                    anc = p.parent
                    if anc is not None and anc.type == "variable_declarator":
                        name_node = anc.child_by_field_name("name")
                        if name_node is not None and name_node.type == "identifier":
                            var_to_env[_ts_text(name_node, src).strip()] = (key, line)
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_env",
                        entrypoint_read=is_entrypoint,
                        primary=primary,
                        from_ast=True,
                    )
                    return
                collector.record(
                    key,
                    f"{rel}:{line}:ts_fallback",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
                return
            if op in ("===", "!==", "==", "!="):
                collector.record(
                    key,
                    f"{rel}:{line}:ts_compare",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
                return

        if p is not None and p.type == "ternary_expression":
            cond = p.child_by_field_name("condition")
            alt = p.child_by_field_name("alternative")
            if cond is not None and cond.id == node.id:
                if alt is not None and "throw " in _ts_text(alt, src):
                    if is_provider_file or _in_provider_branch(node):
                        collector.record(
                            key,
                            f"{rel}:{line}:ts_ternary_throw",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )
                    else:
                        collector.record(
                            key,
                            f"{rel}:{line}:ts_ternary_throw",
                            hard_required=True,
                            hard_in_core=is_entrypoint,
                            primary=primary,
                            from_ast=True,
                        )
                else:
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_ternary",
                        optional_explicit=True,
                        code_optional=True,
                        primary=primary,
                        from_ast=True,
                    )
                return

        if p is not None and p.type == "unary_expression":
            op_node = p.child_by_field_name("operator")
            if op_node is not None and _ts_text(op_node, src).strip() == "!":
                gp = p.parent
                if (
                    gp is not None
                    and gp.type == "parenthesized_expression"
                    and gp.parent is not None
                    and gp.parent.type == "if_statement"
                ):
                    cons = gp.parent.child_by_field_name("consequence")
                    if cons is not None:
                        ct = _ts_text(cons, src)
                        if "throw " in ct or "process.exit" in ct or "Deno.exit" in ct:
                            if is_provider_file or _in_provider_branch(node):
                                collector.record(
                                    key,
                                    f"{rel}:{line}:ts_guard_throw",
                                    conditional_required=True,
                                    primary=primary,
                                    from_ast=True,
                                )
                            else:
                                is_core = is_entrypoint or Path(rel).name.lower() in (
                                    "env.ts",
                                    "env.js",
                                    "config.ts",
                                    "config.js",
                                    "server.ts",
                                    "index.ts",
                                    "main.ts",
                                )
                                collector.record(
                                    key,
                                    f"{rel}:{line}:ts_guard_throw",
                                    hard_required=True,
                                    hard_in_core=is_core,
                                    entrypoint_read=is_entrypoint,
                                    primary=primary,
                                    from_ast=True,
                                )
                            return
                collector.record(
                    key,
                    f"{rel}:{line}:ts_bool_neg",
                    optional_explicit=True,
                    code_optional=True,
                    has_optional_if=True,
                    primary=primary,
                    from_ast=True,
                )
                return

        if (
            p is not None
            and p.type == "parenthesized_expression"
            and p.parent is not None
            and p.parent.type == "if_statement"
        ):
            alt = p.parent.child_by_field_name("alternative")
            if alt is not None and (
                "throw " in _ts_text(alt, src) or "process.exit" in _ts_text(alt, src)
            ):
                if is_provider_file or _in_provider_branch(node):
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_if_else_throw",
                        conditional_required=True,
                        primary=primary,
                        from_ast=True,
                    )
                else:
                    collector.record(
                        key,
                        f"{rel}:{line}:ts_if_else_throw",
                        hard_required=True,
                        hard_in_core=is_entrypoint,
                        entrypoint_read=is_entrypoint,
                        primary=primary,
                        from_ast=True,
                    )
            else:
                collector.record(
                    key,
                    f"{rel}:{line}:ts_optional_if",
                    optional_explicit=True,
                    code_optional=True,
                    has_optional_if=True,
                    primary=primary,
                    from_ast=True,
                )
            return

        decl_node = p
        while decl_node is not None and decl_node.type in (
            "member_expression",
            "call_expression",
            "parenthesized_expression",
            "non_null_expression",
            "as_expression",
            "binary_expression",
        ):
            if decl_node.type == "binary_expression":
                op_n = decl_node.child_by_field_name("operator")
                r_n = decl_node.child_by_field_name("right")
                op_t = _ts_text(op_n, src).strip() if op_n else ""
                r_t = _ts_text(r_n, src).strip() if r_n else ""
                if not (op_t in ("||", "??") and r_t in ("undefined", "null")):
                    break
            decl_node = decl_node.parent
        if decl_node is not None and decl_node.type == "variable_declarator":
            name_node = decl_node.child_by_field_name("name")
            if name_node is not None and name_node.type == "identifier":
                var_to_env[_ts_text(name_node, src).strip()] = (key, line)

        in_cond = _in_provider_branch(node) or is_provider_file
        is_direct_prop = False
        if p is not None and p.type == "pair" and not in_cond and not is_clients_file:
            knode = p.child_by_field_name("key")
            vnode = p.child_by_field_name("value")
            if knode is not None and vnode is not None and vnode.id == node.id:
                ktxt = _strip_quotes(_ts_text(knode, src).strip()).lower()
                if ktxt in TS_REQUIRED_PROP_NAMES and not _is_observability_var(key):
                    is_direct_prop = True
        collector.record(
            key,
            f"{rel}:{line}:ts_env",
            conditional_required=in_cond,
            soft_required=is_direct_prop,
            direct_call_arg=is_direct_prop,
            entrypoint_read=is_entrypoint,
            primary=primary,
            from_ast=True,
        )

    def _inspect_zod_or_t3_object(obj_node: Any, line: int) -> None:
        if obj_node is None or obj_node.type != "object":
            return
        for ch in obj_node.named_children:
            if ch.type != "pair":
                continue
            knode = ch.child_by_field_name("key")
            vnode = ch.child_by_field_name("value")
            if knode is None or vnode is None:
                continue
            kname = _strip_quotes(_ts_text(knode, src).strip())
            if not ENV_VAR_RE.match(kname):
                continue
            vtxt = _ts_text(vnode, src)
            is_opt = any(
                tok in vtxt
                for tok in (
                    ".optional(",
                    ".default(",
                    ".nullish(",
                    ".catch(",
                    "devDefault",
                )
            ) or bool(re.search(r"\boptional", vtxt, re.IGNORECASE))
            if is_opt:
                collector.record(
                    kname,
                    f"{rel}:{line}:ts_schema_opt",
                    optional_explicit=True,
                    code_optional=True,
                    primary=primary,
                    from_ast=True,
                )
            else:
                collector.record(
                    kname,
                    f"{rel}:{line}:ts_schema_req",
                    hard_required=True,
                    hard_in_core=True,
                    entrypoint_read=is_entrypoint,
                    primary=primary,
                    from_ast=True,
                )

    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        ntype = node.type

        if ntype == "import_statement":
            src_node = node.child_by_field_name("source")
            if src_node is not None and primary:
                mod = _strip_quotes(_ts_text(src_node, src))
                if mod in JS_IMPORT_SDK_KEYS:
                    if mod in (
                        "openai",
                        "@ai-sdk/openai",
                        "@langchain/openai",
                        "@llamaindex/openai",
                    ) and (
                        has_custom_base_url or has_azure_in_file or has_explicit_api_key
                    ):
                        continue
                    if mod == "@google/genai":
                        collector.cloud_llm_signals = True
                        collector.record(
                            "GEMINI_API_KEY",
                            f"{rel}:{node.start_point[0] + 1}:sdk:{mod}",
                            sdk_conditional=True,
                            primary=primary,
                        )
                        collector.record(
                            "GOOGLE_API_KEY",
                            f"{rel}:{node.start_point[0] + 1}:sdk:{mod}",
                            sdk_conditional=True,
                            primary=primary,
                        )
                    else:
                        if JS_IMPORT_SDK_KEYS[mod]:
                            collector.cloud_llm_signals = True
                        for key in JS_IMPORT_SDK_KEYS[mod]:
                            is_lk_core = key.startswith("LIVEKIT_")
                            collector.record(
                                key,
                                f"{rel}:{node.start_point[0] + 1}:sdk:{mod}",
                                sdk_implicit=is_lk_core or not is_provider_file,
                                sdk_from_import=True,
                                sdk_conditional=(not is_lk_core) and is_provider_file,
                                primary=primary,
                            )
                elif "ollama" in mod.lower():
                    collector.local_llm_only_signals = True
            continue

        if ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if (
                name_node is not None
                and val_node is not None
                and _is_env_root_expr(val_node)
            ):
                if name_node.type == "identifier":
                    env_obj_aliases.add(_ts_text(name_node, src).strip())
                elif name_node.type == "object_pattern":
                    line = node.start_point[0] + 1
                    for prop in name_node.named_children:
                        if prop.type == "shorthand_property_identifier_pattern":
                            k = _ts_text(prop, src).strip()
                            var_to_env[k] = (k, line)
                            collector.record(
                                k,
                                f"{rel}:{line}:ts_destruct",
                                soft_required=not is_provider_file,
                                conditional_required=is_provider_file,
                                entrypoint_read=is_entrypoint,
                                primary=primary,
                                from_ast=True,
                            )
                        elif prop.type == "object_assignment_pattern":
                            left = prop.child_by_field_name("left")
                            right = prop.child_by_field_name("right")
                            if left is not None:
                                k = _ts_text(left, src).strip()
                                rtxt = _ts_text(right, src).strip() if right else ""
                                if (
                                    rtxt
                                    and rtxt[0] in ("'", '"', "`")
                                    and _is_named_placeholder(_strip_quotes(rtxt))
                                ):
                                    collector.record(
                                        k,
                                        f"{rel}:{line}:ts_destruct_placeholder",
                                        soft_required=True,
                                        primary=primary,
                                        from_ast=True,
                                    )
                                else:
                                    collector.record(
                                        k,
                                        f"{rel}:{line}:ts_destruct_default",
                                        optional_explicit=True,
                                        primary=primary,
                                        from_ast=True,
                                    )
                        elif prop.type == "pair_pattern":
                            knode = prop.child_by_field_name("key")
                            vnode = prop.child_by_field_name("value")
                            if knode is not None:
                                k = _strip_quotes(_ts_text(knode, src).strip())
                                if (
                                    vnode is not None
                                    and vnode.type == "assignment_pattern"
                                ):
                                    collector.record(
                                        k,
                                        f"{rel}:{line}:ts_destruct_default",
                                        optional_explicit=True,
                                        primary=primary,
                                        from_ast=True,
                                    )
                                else:
                                    if vnode is not None and vnode.type == "identifier":
                                        var_to_env[_ts_text(vnode, src).strip()] = (
                                            k,
                                            line,
                                        )
                                    collector.record(
                                        k,
                                        f"{rel}:{line}:ts_destruct",
                                        soft_required=not is_provider_file,
                                        conditional_required=is_provider_file,
                                        entrypoint_read=is_entrypoint,
                                        primary=primary,
                                        from_ast=True,
                                    )

        if ntype in ("member_expression", "subscript_expression"):
            ek = _env_key_from_node(node)
            if ek:
                _classify_env_use(node, ek)
                continue

        if ntype == "call_expression":
            fn_node = node.child_by_field_name("function")
            args_node = node.child_by_field_name("arguments")
            if fn_node is not None and args_node is not None:
                fnt = _ts_text(fn_node, src).strip()
                line = node.start_point[0] + 1
                leaf = fnt.split(".")[-1]

                if fnt in ("Deno.env.get", "process.env.get"):
                    ek = _env_key_from_node(node)
                    if ek:
                        _classify_env_use(node, ek)
                        continue

                if REQUIRE_ENV_HELPER_RE.match(leaf):
                    for arg in args_node.named_children:
                        raw = _ts_text(arg, src).strip()
                        if raw and raw[0] in ("'", '"', "`"):
                            if is_provider_file or _in_provider_branch(node):
                                collector.record(
                                    _strip_quotes(raw),
                                    f"{rel}:{line}:ts_requireEnv",
                                    conditional_required=True,
                                    primary=primary,
                                    from_ast=True,
                                )
                            else:
                                is_core = is_entrypoint or Path(rel).name.lower() in (
                                    "env.ts",
                                    "env.js",
                                    "config.ts",
                                    "config.js",
                                    "server.ts",
                                    "index.ts",
                                    "main.ts",
                                )
                                collector.record(
                                    _strip_quotes(raw),
                                    f"{rel}:{line}:ts_requireEnv",
                                    hard_required=True,
                                    hard_in_core=is_core,
                                    entrypoint_read=is_entrypoint,
                                    primary=primary,
                                    from_ast=True,
                                )
                        break

                if leaf == "createEnv":
                    for arg in args_node.named_children:
                        if arg.type == "object":
                            for ch in arg.named_children:
                                if ch.type == "pair":
                                    knode = ch.child_by_field_name("key")
                                    kn = (
                                        _strip_quotes(_ts_text(knode, src).strip())
                                        if knode
                                        else ""
                                    )
                                    if kn in ("server", "client", "shared"):
                                        _inspect_zod_or_t3_object(
                                            ch.child_by_field_name("value"), line
                                        )

                if leaf == "cleanEnv":
                    named = args_node.named_children
                    if len(named) >= 2 and named[1].type == "object":
                        for ch in named[1].named_children:
                            if ch.type == "pair":
                                knode = ch.child_by_field_name("key")
                                vnode = ch.child_by_field_name("value")
                                if knode and vnode:
                                    kname = _strip_quotes(_ts_text(knode, src).strip())
                                    vtxt = _ts_text(vnode, src)
                                    if "default:" in vtxt or "devDefault:" in vtxt:
                                        collector.record(
                                            kname,
                                            f"{rel}:{line}:envalid_opt",
                                            optional_explicit=True,
                                            primary=primary,
                                            from_ast=True,
                                        )
                                    else:
                                        collector.record(
                                            kname,
                                            f"{rel}:{line}:envalid_req",
                                            hard_required=True,
                                            primary=primary,
                                            from_ast=True,
                                        )

                if (
                    fnt.endswith((".parse", ".safeParse"))
                    and "process.env" in _ts_text(args_node, src)
                    and fn_node.type == "member_expression"
                ):
                    obj = fn_node.child_by_field_name("object")
                    if obj is not None and obj.type == "call_expression":
                        sub_fn = obj.child_by_field_name("function")
                        sub_args = obj.child_by_field_name("arguments")
                        if (
                            sub_fn
                            and sub_args
                            and _ts_text(sub_fn, src).strip().endswith(".object")
                        ):
                            for a in sub_args.named_children:
                                _inspect_zod_or_t3_object(a, line)

                if fnt.endswith("z.object") or fnt == "object":
                    parent_txt = _ts_text(node.parent, src) if node.parent else ""
                    if (
                        "process.env" in parent_txt
                        or "envschema" in parent_txt.lower()
                        or "ENV" in _ts_text(node, src)
                    ):
                        for a in args_node.named_children:
                            if a.type == "object":
                                keys_in_obj = [
                                    _strip_quotes(
                                        _ts_text(
                                            c.child_by_field_name("key"), src
                                        ).strip()
                                    )
                                    for c in a.named_children
                                    if c.type == "pair" and c.child_by_field_name("key")
                                ]
                                env_like = [
                                    k
                                    for k in keys_in_obj
                                    if ENV_VAR_RE.match(k) and "_" in k
                                ]
                                if env_like and len(env_like) >= len(keys_in_obj) * 0.5:
                                    _inspect_zod_or_t3_object(a, line)

                if fnt in (
                    "Config.redacted",
                    "Config.string",
                    "Config.number",
                    "Config.boolean",
                    "Config.secret",
                    "Config.nonEmptyString",
                    "Config.integer",
                    "Config.url",
                ):
                    for a in args_node.named_children:
                        raw = _ts_text(a, src).strip()
                        if raw and raw[0] in ("'", '"', "`"):
                            kname = _strip_quotes(raw)
                            anc = (
                                node.parent.parent
                                if node.parent and node.parent.parent
                                else (node.parent or node)
                            )
                            anc_txt = _ts_text(anc, src)
                            is_opt = any(
                                tok in anc_txt
                                for tok in (
                                    "Config.option",
                                    "Config.withDefault",
                                    "Config.orElse",
                                    "withDefault(",
                                )
                            )
                            if is_opt:
                                collector.record(
                                    kname,
                                    f"{rel}:{line}:effect_config_opt",
                                    optional_explicit=True,
                                    primary=primary,
                                    from_ast=True,
                                )
                            else:
                                collector.record(
                                    kname,
                                    f"{rel}:{line}:effect_config_req",
                                    hard_required=True,
                                    primary=primary,
                                    from_ast=True,
                                )
                        break

                if leaf == "require" and primary:
                    for a in args_node.named_children:
                        raw = _ts_text(a, src).strip()
                        if raw and raw[0] in ("'", '"', "`"):
                            mod = _strip_quotes(raw)
                            if mod in JS_IMPORT_SDK_KEYS:
                                if mod in (
                                    "openai",
                                    "@ai-sdk/openai",
                                    "@langchain/openai",
                                    "@llamaindex/openai",
                                ) and (
                                    has_custom_base_url
                                    or has_azure_in_file
                                    or has_explicit_api_key
                                ):
                                    break
                                for key in JS_IMPORT_SDK_KEYS[mod]:
                                    collector.record(
                                        key,
                                        f"{rel}:{line}:sdk:{mod}",
                                        sdk_implicit=not is_provider_file,
                                        sdk_conditional=is_provider_file,
                                        primary=primary,
                                    )
                        break

                if leaf in ("Agent", "Mastra") or fnt in (
                    "openai",
                    "anthropic",
                    "google",
                    "groq",
                    "mistral",
                ):
                    _record_ts_model_strings(node, args_node, line)

        if ntype == "new_expression":
            ctor_node = node.child_by_field_name("constructor")
            args_node = node.child_by_field_name("arguments")
            if (
                ctor_node is not None
                and args_node is not None
                and _ts_text(ctor_node, src).strip().split(".")[-1]
                in ("Agent", "Mastra")
            ):
                _record_ts_model_strings(node, args_node, node.start_point[0] + 1)

        if ntype == "object":
            pairs: dict[str, str] = {}
            for ch in node.named_children:
                if ch.type == "pair":
                    kn = ch.child_by_field_name("key")
                    vn = ch.child_by_field_name("value")
                    if kn and vn:
                        pairs[_strip_quotes(_ts_text(kn, src).strip())] = _ts_text(
                            vn, src
                        ).strip()
            env_candidate = _strip_quotes(
                pairs.get("key")
                or pairs.get("env")
                or pairs.get("envVar")
                or pairs.get("name")
                or ""
            )
            if (
                env_candidate
                and ENV_VAR_RE.match(env_candidate)
                and "_" in env_candidate
                and "required" in pairs
            ):
                req_val = pairs["required"].lower()
                line = node.start_point[0] + 1
                if req_val == "true":
                    collector.record(
                        env_candidate,
                        f"{rel}:{line}:ts_registry_req",
                        hard_required=True,
                        hard_in_core=True,
                        primary=primary,
                        from_ast=True,
                    )
                elif req_val == "false":
                    collector.record(
                        env_candidate,
                        f"{rel}:{line}:ts_registry_opt",
                        optional_explicit=True,
                        code_optional=True,
                        registry_optional=True,
                        primary=primary,
                        from_ast=True,
                    )

        if ntype == "unary_expression":
            op_node = node.child_by_field_name("operator")
            arg_node = node.child_by_field_name("argument")
            if (
                op_node is not None
                and arg_node is not None
                and _ts_text(op_node, src).strip() == "!"
                and arg_node.type == "identifier"
            ):
                vname = _ts_text(arg_node, src).strip()
                if vname in var_to_env:
                    gp = node.parent
                    in_throw_if = False
                    if (
                        gp is not None
                        and gp.type == "parenthesized_expression"
                        and gp.parent is not None
                        and gp.parent.type == "if_statement"
                    ):
                        cons = gp.parent.child_by_field_name("consequence")
                        if cons is not None and (
                            "throw " in _ts_text(cons, src)
                            or "process.exit" in _ts_text(cons, src)
                        ):
                            in_throw_if = True
                    if not in_throw_if:
                        ek, _ = var_to_env[vname]
                        collector.record(
                            ek,
                            f"{rel}:{node.start_point[0] + 1}:ts_var_optional_if",
                            optional_explicit=True,
                            code_optional=True,
                            has_optional_if=True,
                            primary=primary,
                            from_ast=True,
                        )

        if ntype == "if_statement":
            cond = node.child_by_field_name("condition")
            cons = node.child_by_field_name("consequence")
            if cond is not None and cons is not None:
                cond_txt = _ts_text(cond, src).strip().lstrip("(").rstrip(")").strip()
                cons_txt = _ts_text(cons, src)
                guard_vname: str | None = None
                if cond_txt.startswith("!"):
                    guard_vname = cond_txt[1:].strip()
                else:
                    eq_m = re.match(
                        r"^([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:===|==)\s*(?:undefined|null|['\"]['\"])$",
                        cond_txt,
                    )
                    if eq_m:
                        guard_vname = eq_m.group(1)
                if (
                    guard_vname
                    and guard_vname in var_to_env
                    and ("throw " in cons_txt or "process.exit" in cons_txt)
                ):
                    ek, _ = var_to_env[guard_vname]
                    if is_provider_file or _in_provider_branch(node):
                        collector.record(
                            ek,
                            f"{rel}:{node.start_point[0] + 1}:ts_var_guard",
                            conditional_required=True,
                            primary=primary,
                            from_ast=True,
                        )
                    else:
                        is_core = is_entrypoint or Path(rel).name.lower() in (
                            "env.ts",
                            "env.js",
                            "config.ts",
                            "config.js",
                            "server.ts",
                            "index.ts",
                            "main.ts",
                            "route.ts",
                            "route.tsx",
                            "route.js",
                        )
                        collector.record(
                            ek,
                            f"{rel}:{node.start_point[0] + 1}:ts_var_guard",
                            hard_required=True,
                            hard_in_core=is_core,
                            entrypoint_read=is_entrypoint,
                            primary=primary,
                            from_ast=True,
                        )
                elif cond_txt in var_to_env:
                    alt = node.child_by_field_name("alternative")
                    if not (
                        alt is not None
                        and (
                            "throw " in _ts_text(alt, src)
                            or "process.exit" in _ts_text(alt, src)
                        )
                    ):
                        ek, _ = var_to_env[cond_txt]
                        collector.record(
                            ek,
                            f"{rel}:{node.start_point[0] + 1}:ts_var_optional_if",
                            optional_explicit=True,
                            code_optional=True,
                            has_optional_if=True,
                            primary=primary,
                            from_ast=True,
                        )

        stack.extend(reversed(node.named_children))


def _extract_env_template(
    path: Path, rel: str, primary: bool, collector: EnvCollector
) -> None:
    if not _is_safe_env_template(path):
        return
    content = _safe_read_text(path)
    if content is None:
        return

    parsed_map: dict[str, str | None] = {}
    if dotenv_values is not None:
        try:
            parsed_map = dict(dotenv_values(stream=StringIO(content)))
        except (ValueError, OSError):
            parsed_map = {}

    section_optional = False
    section_choice = False
    choice_group: set[str] = set()
    active_blank_keys: list[str] = []

    for lineno, raw_line in enumerate(content.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            if (
                primary
                and len(choice_group) >= 2
                and _is_valid_provider_group(choice_group)
            ):
                collector.add_pair(choice_group, primary=True)
            choice_group = set()
            section_optional = False
            section_choice = False
            continue
        if stripped.startswith("#"):
            comment_body = stripped.lstrip("#").strip()
            if OPTIONAL_COMMENT_RE.search(comment_body):
                section_optional = True
            if CHOICE_COMMENT_RE.search(comment_body):
                section_choice = True
            m_commented = re.match(
                r"^(?:export\s+)?([A-Z][A-Z0-9_]{1,80})\s*=", comment_body
            )
            if m_commented and primary:
                collector.record(
                    m_commented.group(1),
                    f"{rel}:{lineno}:env_template_commented",
                    optional_explicit=True,
                    template_optional=True,
                    template_commented=True,
                    primary=True,
                )
            continue

        m = re.match(r"^(?:export\s+)?([A-Z][A-Z0-9_]{1,80})\s*=\s*(.*)$", stripped)
        if not m:
            continue
        key = m.group(1)
        rest = m.group(2)
        inline_comment = ""
        if " #" in rest:
            val_part, inline_comment = rest.split(" #", 1)
        else:
            val_part = rest
        val_clean = val_part.strip().strip("\"'")
        if key in parsed_map and parsed_map[key] is not None and not val_clean:
            val_clean = str(parsed_map[key]).strip()

        if primary and key == "GOOGLE_GENAI_USE_VERTEXAI":
            low_v = val_clean.lower()
            if low_v in ("false", "0", "no"):
                collector.vertex_explicit_false = True
            elif low_v in ("true", "1", "yes"):
                collector.vertex_explicit_true = True

        if not primary:
            continue

        is_opt_comment = section_optional or bool(
            OPTIONAL_COMMENT_RE.search(inline_comment)
        )
        is_choice_comment = section_choice or bool(
            CHOICE_COMMENT_RE.search(inline_comment)
        )
        has_real_default = bool(val_clean) and not _is_placeholder_value(val_clean)

        if is_opt_comment or has_real_default:
            collector.record(
                key,
                f"{rel}:{lineno}:env_template_opt",
                optional_explicit=True,
                template_optional=True,
                primary=True,
            )
        else:
            active_blank_keys.append(key)
            if is_choice_comment:
                choice_group.add(key)
                collector.record(
                    key,
                    f"{rel}:{lineno}:env_template_choice",
                    conditional_required=True,
                    template_blank=True,
                    primary=True,
                )
            else:
                collector.record(
                    key,
                    f"{rel}:{lineno}:env_template_blank",
                    template_blank=True,
                    primary=True,
                )

    if primary and len(choice_group) >= 2 and _is_valid_provider_group(choice_group):
        collector.add_pair(choice_group, primary=True)
    if primary:
        collector.template_blank_count += len(active_blank_keys)


def _extract_compose_env(
    path: Path, rel: str, primary: bool, collector: EnvCollector
) -> None:
    content = _safe_read_text(path)
    if content is None:
        return
    literal_configured: set[str] = set()
    doc = None
    if yaml is not None:
        try:
            doc = yaml.safe_load(content)
        except yaml.YAMLError:
            doc = None
    if isinstance(doc, dict) and isinstance(doc.get("services"), dict):
        for svc in doc["services"].values():
            if not isinstance(svc, dict):
                continue
            env_block = svc.get("environment")
            if isinstance(env_block, dict):
                for k, v in env_block.items():
                    if isinstance(k, str):
                        if v is None:
                            collector.record(
                                k,
                                f"{rel}:compose_passthrough",
                                template_blank=True,
                                primary=primary,
                            )
                        elif (
                            isinstance(v, (str, int, float, bool))
                            and "$" not in str(v)
                            and str(v).strip()
                        ):
                            literal_configured.add(k.upper())
                            collector.record(
                                k,
                                f"{rel}:compose_literal",
                                optional_explicit=True,
                                compose_defaulted=True,
                                primary=primary,
                            )
            elif isinstance(env_block, list):
                for item in env_block:
                    if not isinstance(item, str):
                        continue
                    if "=" in item:
                        k, v = item.split("=", 1)
                        if "$" not in v and v.strip():
                            literal_configured.add(k.strip().upper())
                            collector.record(
                                k.strip(),
                                f"{rel}:compose_literal",
                                optional_explicit=True,
                                compose_defaulted=True,
                                primary=primary,
                            )
                    else:
                        collector.record(
                            item.strip(),
                            f"{rel}:compose_passthrough",
                            template_blank=True,
                            primary=primary,
                        )

    for lineno, line in enumerate(content.splitlines(), 1):
        for m in COMPOSE_VAR_RE.finditer(line):
            var, op, fallback = m.group(1), m.group(2), (m.group(3) or "").strip()
            if var in literal_configured:
                continue
            if op in ("?", ":?"):
                collector.record(
                    var,
                    f"{rel}:{lineno}:compose_required",
                    hard_required=True,
                    primary=primary,
                )
            elif (
                op in ("-", ":-", "+", ":+")
                and fallback
                and not _is_placeholder_value(fallback)
            ):
                collector.record(
                    var,
                    f"{rel}:{lineno}:compose_default",
                    optional_explicit=True,
                    compose_defaulted=True,
                    primary=primary,
                )
            else:
                collector.record(
                    var,
                    f"{rel}:{lineno}:compose_var",
                    template_blank=True,
                    primary=primary,
                )


def _extract_dockerfile_env(
    path: Path, rel: str, primary: bool, collector: EnvCollector
) -> None:
    content = _safe_read_text(path)
    if content is None:
        return
    if DockerfileParser is not None:
        try:
            dfp = DockerfileParser(fileobj=BytesIO())
            dfp.content = content
            for step in dfp.structure:
                inst = str(step.get("instruction") or "").upper()
                val = str(step.get("value") or "").strip()
                line = int(step.get("startline", 0)) + 1
                if inst == "ENV":
                    for m in re.finditer(r"([A-Z][A-Z0-9_]{1,80})(?:=([^\s]+))?", val):
                        k = m.group(1)
                        v = (m.group(2) or "").strip("\"'")
                        if v and not _is_placeholder_value(v):
                            collector.record(
                                k,
                                f"{rel}:{line}:dockerfile_env",
                                optional_explicit=True,
                                primary=primary,
                            )
                        else:
                            collector.record(
                                k,
                                f"{rel}:{line}:dockerfile_env_blank",
                                template_optional=True,
                                primary=primary,
                            )
                elif inst == "ARG":
                    k = val.split("=", 1)[0].strip()
                    if ENV_VAR_RE.match(k):
                        collector.record(
                            k,
                            f"{rel}:{line}:dockerfile_arg",
                            optional_explicit=True,
                            primary=primary,
                        )
            return
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    for lineno, line in enumerate(content.splitlines(), 1):
        m = re.match(r"^\s*(ENV|ARG)\s+([A-Z][A-Z0-9_]{1,80})(?:[=\s]+(.*))?$", line)
        if m:
            collector.record(
                m.group(2),
                f"{rel}:{lineno}:dockerfile",
                optional_explicit=True,
                primary=primary,
            )


def _extract_yaml_config_env(
    path: Path, rel: str, primary: bool, collector: EnvCollector
) -> None:
    low = path.name.lower()
    if low in (
        "pnpm-lock.yaml",
        "yarn.lock",
        "package-lock.json",
        "uv.lock",
        "poetry.lock",
    ):
        return
    content = _safe_read_text(path, max_bytes=262_144)
    if content is None:
        return
    for lineno, line in enumerate(content.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        for m in YAML_INTERP_RE.finditer(line):
            var = m.group(1) or m.group(4)
            op = m.group(2)
            fallback = (m.group(3) or "").strip()
            if not var:
                continue
            if op in ("-", ":-") or (fallback and not _is_placeholder_value(fallback)):
                collector.record(
                    var,
                    f"{rel}:{lineno}:yaml_default",
                    optional_explicit=True,
                    primary=primary,
                )
            else:
                collector.record(
                    var,
                    f"{rel}:{lineno}:yaml_interp",
                    soft_required=True,
                    primary=primary,
                )


def _extract_readme_env(path: Path, rel: str, collector: EnvCollector) -> None:
    content = _safe_read_text(path, max_bytes=262_144)
    if content is None:
        return
    for block in README_FENCE_RE.findall(content):
        for raw_line in block.splitlines():
            m = README_ENV_LINE_RE.match(raw_line)
            if not m:
                continue
            key = m.group(1)
            val = m.group(2).strip().strip("\"'")
            if _clean_env_name(key):
                collector.record(
                    key,
                    f"{rel}:readme_block",
                    readme_only=True,
                    optional_explicit=bool(val and not _is_placeholder_value(val)),
                    primary=True,
                )


def _merge_existing_env(existing_env: dict | None, collector: EnvCollector) -> None:
    if not isinstance(existing_env, dict):
        return
    for k in existing_env.get("required") or []:
        if isinstance(k, str):
            collector.record(
                k, "existing_env:hint", optional_explicit=True, primary=False
            )
    for k in existing_env.get("optional") or []:
        if isinstance(k, str):
            collector.record(
                k, "existing_env:optional", optional_explicit=True, primary=False
            )
    for grp in (
        existing_env.get("either_or_groups")
        or existing_env.get("required_env_choices")
        or []
    ):
        if isinstance(grp, (list, tuple, set)):
            cleaned = {c for x in grp if (c := _clean_env_name(str(x)))}
            if _is_valid_provider_group(cleaned):
                collector.add_pair(cleaned, primary=True)


def _reconcile_env_vars(
    collector: EnvCollector,
    framework: str,
    has_agent: bool,
) -> dict[str, Any]:
    if not has_agent:
        return {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "high",
        }

    required: set[str] = set()
    optional: set[str] = set()
    conditional_llm: set[str] = set()
    conditional_voice: set[str] = set()
    conditional_telephony: set[str] = set()
    conditional_other: set[str] = set()

    if collector.vertex_explicit_false:
        gcp = collector.records.get("GOOGLE_CLOUD_PROJECT")
        if gcp and not gcp.hard_required:
            gcp.sdk_implicit = False
            gcp.optional_explicit = True
    elif collector.vertex_explicit_true and not collector.explicit_google_named:
        for gk in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
            gev = collector.records.get(gk)
            if (
                gev
                and not gev.hard_required
                and not gev.soft_required
                and not gev.template_blank
            ):
                gev.sdk_implicit = False
                gev.sdk_conditional = False
                gev.optional_explicit = True

    if len(collector.explicit_google_named) == 1:
        sole_g = next(iter(collector.explicit_google_named))
        for alt_g in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
            if alt_g != sole_g and alt_g in collector.records:
                alt_ev = collector.records[alt_g]
                if (
                    alt_ev.sdk_conditional
                    and not alt_ev.hard_required
                    and not alt_ev.soft_required
                    and not alt_ev.template_blank
                ):
                    alt_ev.sdk_conditional = False
                    alt_ev.optional_explicit = True
        if sole_g in collector.records and collector.records[sole_g].sdk_conditional:
            collector.records[sole_g].sdk_implicit = True
            collector.records[sole_g].sdk_conditional = False
    elif (
        "GOOGLE_API_KEY" in collector.records
        and "GEMINI_API_KEY" in collector.records
        and collector.records["GOOGLE_API_KEY"].sdk_conditional
        and collector.records["GEMINI_API_KEY"].sdk_conditional
        and not collector.records["GOOGLE_API_KEY"].sdk_implicit
    ):
        if framework == "google_adk":
            collector.records["GOOGLE_API_KEY"].sdk_implicit = True
            collector.records["GOOGLE_API_KEY"].sdk_conditional = False
            collector.records["GEMINI_API_KEY"].sdk_conditional = False
            collector.records["GEMINI_API_KEY"].optional_explicit = True
        else:
            collector.add_pair({"GEMINI_API_KEY", "GOOGLE_API_KEY"}, primary=True)

    active_blank_non_obs = [
        k
        for k, ev in collector.records.items()
        if ev.template_blank
        and not _is_observability_var(k)
        and k not in PLATFORM_DEFAULT_OPTIONAL_VARS
    ]
    non_llm_blanks = [
        k
        for k in active_blank_non_obs
        if k not in LLM_PROVIDER_KEYS and k not in TELEPHONY_PROVIDER_KEYS
    ]
    concise_template = len(non_llm_blanks) <= 6

    explicit_ast_llm_keys = {
        k
        for k, ev in collector.records.items()
        if k in CORE_LLM_PROVIDER_KEYS
        and k in collector.ast_seen_names
        and ev.primary_seen
        and (ev.hard_required or ev.soft_required)
        and not ev.code_optional
    }

    for name, ev in collector.records.items():
        if not ev.primary_seen:
            optional.add(name)
            continue

        is_obs = _is_observability_var(name)
        is_knob = name in PLATFORM_DEFAULT_OPTIONAL_VARS
        is_compose_infra = (
            name in COMPOSE_INFRA_DEFAULT_VARS
            or name.endswith(("_POSTGRES_PASSWORD", "_DB_PASSWORD"))
        ) and not (ev.hard_required and ev.hard_in_core and not ev.code_optional)
        is_compose_defaulted = ev.compose_defaulted and not (
            ev.hard_required and ev.hard_in_core and not ev.code_optional
        )
        is_llm = name in LLM_PROVIDER_KEYS
        is_voice = name in VOICE_PROVIDER_KEYS
        is_tel = name in TELEPHONY_PROVIDER_KEYS
        is_secret = (
            bool(SECRET_LIKE_RE.search(name))
            or name.startswith(("DATABASE_", "POSTGRES_", "REDIS_", "NEXT_PUBLIC_"))
            or (name == "GOOGLE_CLOUD_PROJECT" and not collector.vertex_explicit_false)
        )

        if is_obs:
            if ev.hard_required and not ev.code_optional and not ev.has_optional_if:
                required.add(name)
            else:
                optional.add(name)
            continue

        if is_compose_infra or is_compose_defaulted:
            optional.add(name)
            continue

        if is_knob:
            if ev.hard_required and ev.hard_in_core and not ev.code_optional:
                required.add(name)
            else:
                optional.add(name)
            continue

        if ev.hard_required:
            if (
                (ev.has_optional_if or ev.code_optional)
                and not ev.hard_in_core
                and not ev.template_blank
            ):
                optional.add(name)
            else:
                required.add(name)
            continue

        if ev.empty_str_settings and name not in COMPOSE_INFRA_DEFAULT_VARS:
            if is_tel and ev.template_blank:
                conditional_telephony.add(name)
                continue
            if is_voice and (
                ev.template_blank
                or ev.sdk_implicit
                or ev.direct_call_arg
                or ev.entrypoint_read
            ):
                required.add(name)
                continue
            if is_llm and not ev.code_optional and not ev.has_optional_if:
                conditional_llm.add(name)
                continue
            if (
                is_secret
                and not ev.template_optional
                and (
                    ev.direct_call_arg
                    or (
                        ev.entrypoint_read and concise_template and not ev.code_optional
                    )
                )
            ):
                required.add(name)
                continue

        if ev.registry_optional:
            optional.add(name)
            continue

        only_template_opt = (
            ev.optional_explicit
            and ev.template_optional
            and not ev.code_optional
            and not ev.template_commented
            and name not in COMPOSE_INFRA_DEFAULT_VARS
        )
        if only_template_opt and (
            ev.direct_call_arg
            or (
                ev.soft_required
                and not ev.empty_str_settings
                and (
                    is_voice
                    or is_llm
                    or name
                    in (
                        "DATABASE_URL",
                        "POSTGRES_URL",
                        "AUTH_SECRET",
                        "JWT_SECRET",
                        "JWT_SECRET_KEY",
                        "GOOGLE_CLOUD_PROJECT",
                    )
                    or name.startswith(("LIVEKIT_", "AZURE_OPENAI_"))
                )
            )
        ):
            if is_llm and not ev.direct_call_arg:
                conditional_llm.add(name)
            else:
                required.add(name)
            continue

        sdk_import_only = (
            ev.sdk_implicit and ev.sdk_from_import and not ev.sdk_from_ctor
        )
        if sdk_import_only and not (
            framework == "livekit" and name.startswith("LIVEKIT_")
        ):
            if ev.template_commented or ev.has_optional_if:
                optional.add(name)
                continue
            if name not in collector.ast_seen_names and not ev.template_blank:
                vendor = name.split("_", 1)[0]
                if len(vendor) >= 3 and any(
                    other != name
                    and other.startswith(vendor + "_")
                    and other.endswith(("_KEY", "_TOKEN", "_SECRET"))
                    for other in collector.ast_seen_names
                ):
                    optional.add(name)
                    continue

        is_cond_only_sdk = ev.sdk_conditional and (
            not ev.sdk_implicit or (ev.sdk_from_import and not ev.sdk_from_ctor)
        )
        if ev.optional_explicit and not (
            (ev.sdk_implicit or (is_cond_only_sdk and not ev.template_commented))
            and (is_llm or is_voice or name.startswith("LIVEKIT_"))
        ):
            if (
                ev.soft_required
                and ev.direct_call_arg
                and (is_llm or is_secret)
                and not ev.code_optional
                and not ev.template_optional
                and not ev.has_optional_if
            ):
                if is_llm:
                    conditional_llm.add(name)
                else:
                    required.add(name)
            else:
                optional.add(name)
            continue

        if (ev.conditional_required or is_cond_only_sdk) and (
            not ev.sdk_implicit or is_cond_only_sdk
        ):
            if is_llm:
                if (
                    name == "OPENAI_API_KEY"
                    and explicit_ast_llm_keys
                    and "OPENAI_API_KEY" not in explicit_ast_llm_keys
                    and not ev.template_blank
                    and name not in collector.ast_seen_names
                ):
                    optional.add(name)
                else:
                    conditional_llm.add(name)
            elif is_voice:
                conditional_voice.add(name)
            elif is_tel:
                conditional_telephony.add(name)
            else:
                conditional_other.add(name)
            continue

        if ev.soft_required:
            if ev.direct_call_arg:
                required.add(name)
            else:
                optional.add(name)
            continue

        if ev.sdk_implicit:
            if name == "OPENAI_API_KEY" and (
                (collector.local_llm_only_signals and not collector.cloud_llm_signals)
                or (
                    collector.custom_openai_key_used
                    and "OPENAI_API_KEY" not in collector.ast_seen_names
                    and not ev.template_blank
                )
                or (
                    explicit_ast_llm_keys
                    and "OPENAI_API_KEY" not in explicit_ast_llm_keys
                    and not ev.template_blank
                    and name not in collector.ast_seen_names
                )
            ):
                optional.add(name)
            else:
                required.add(name)
            continue

        if ev.template_blank:
            if is_llm:
                llm_blanks = [
                    k for k in active_blank_non_obs if k in CORE_LLM_PROVIDER_KEYS
                ]
                if len(llm_blanks) == 1 and name in CORE_LLM_PROVIDER_KEYS:
                    required.add(name)
                else:
                    conditional_llm.add(name)
            else:
                optional.add(name)
            continue

        optional.add(name)

    if "AZURE_OPENAI_API_KEY" in required:
        for az_comp in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT_NAME"):
            if az_comp in collector.records and az_comp in collector.ast_seen_names:
                az_ev = collector.records[az_comp]
                if az_ev.primary_seen and not az_ev.template_commented:
                    required.add(az_comp)
                    optional.discard(az_comp)

    if framework == "livekit" and any(
        k in required for k in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL")
    ):
        for lk_k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
            if lk_k in collector.records:
                required.add(lk_k)
                optional.discard(lk_k)

    either_or_groups: list[set[str]] = []
    for pair in collector.either_pairs:
        filtered = {
            k
            for k in pair
            if not _is_observability_var(k) and k not in PLATFORM_DEFAULT_OPTIONAL_VARS
        }
        if (
            len(filtered) >= 2
            and _is_valid_provider_group(filtered)
            and not any(
                k in required and collector.records[k].hard_required for k in filtered
            )
        ):
            merged = False
            for existing in either_or_groups:
                if existing & filtered:
                    existing |= filtered
                    merged = True
                    break
            if not merged:
                either_or_groups.append(set(filtered))

    req_llm = {k for k in required if k in CORE_LLM_PROVIDER_KEYS}
    hard_req_llm = {
        k
        for k in req_llm
        if collector.records[k].hard_required and collector.records[k].hard_in_core
    }

    if not hard_req_llm:
        soft_req_llm = {
            k
            for k in req_llm
            if not (
                collector.records[k].hard_required and collector.records[k].hard_in_core
            )
        }
        if len(soft_req_llm) >= 2:
            all_soft_llm = soft_req_llm | {
                k for k in conditional_llm if k in CORE_LLM_PROVIDER_KEYS
            }
            if len(all_soft_llm) >= 2 and not (
                framework in ("livekit", "pipecat")
                and "OPENAI_API_KEY" in soft_req_llm
                and len(soft_req_llm) == 2
            ):
                required -= all_soft_llm
                either_or_groups.append(set(all_soft_llm))
        elif not req_llm and len(conditional_llm) >= 2:
            either_or_groups.append(set(conditional_llm))
        elif not req_llm and len(conditional_llm) == 1:
            sole = next(iter(conditional_llm))
            if not (
                collector.local_llm_only_signals and not collector.cloud_llm_signals
            ):
                required.add(sole)
        elif req_llm and conditional_llm:
            for k in conditional_llm:
                if k not in required:
                    optional.add(k)
    else:
        for k in conditional_llm:
            if k not in required:
                optional.add(k)

    soft_req_voice = {
        k
        for k in required
        if k in VOICE_PROVIDER_KEYS
        and not (
            collector.records[k].hard_required and collector.records[k].hard_in_core
        )
    }
    if len(soft_req_voice) >= 4:
        required -= soft_req_voice
        optional |= soft_req_voice

    if len(conditional_voice) >= 2 and not any(
        k in required for k in conditional_voice
    ):
        either_or_groups.append(set(conditional_voice))
    else:
        for k in conditional_voice:
            if k not in required:
                optional.add(k)

    if len(conditional_telephony) >= 2 and not any(
        k in required for k in conditional_telephony
    ):
        either_or_groups.append(set(conditional_telephony))
    else:
        for k in conditional_telephony:
            if k not in required:
                optional.add(k)

    for k in conditional_other:
        if k not in required and not any(k in g for g in either_or_groups):
            optional.add(k)

    has_llm_in_req_or_group = any(k in LLM_PROVIDER_KEYS for k in required) or any(
        any(k in LLM_PROVIDER_KEYS for k in g) for g in either_or_groups
    )
    if (
        not has_llm_in_req_or_group
        and not (collector.local_llm_only_signals and not collector.cloud_llm_signals)
        and not (collector.vertex_explicit_true and not collector.vertex_explicit_false)
    ):
        opt_llm = [
            k
            for k in sorted(optional)
            if k in CORE_LLM_PROVIDER_KEYS
            and not collector.records[k].readme_only
            and not (
                collector.records[k].template_commented
                and k not in collector.ast_seen_names
            )
            and not collector.records[k].registry_optional
        ]
        if not opt_llm:
            opt_llm = [
                k
                for k in sorted(optional)
                if k in CORE_LLM_PROVIDER_KEYS
                and not (
                    collector.records[k].template_commented
                    and k not in collector.ast_seen_names
                )
                and not collector.records[k].registry_optional
            ]
        if len(opt_llm) == 1:
            required.add(opt_llm[0])
            optional.discard(opt_llm[0])
        elif len(opt_llm) >= 2:
            grp = set(opt_llm)
            either_or_groups.append(grp)
            optional -= grp
        elif not collector.local_llm_only_signals:
            fw_default_map = {
                "openai_agents": "OPENAI_API_KEY",
                "anthropic_sdk": "ANTHROPIC_API_KEY",
                "google_adk": "GOOGLE_API_KEY",
                "crewai": "OPENAI_API_KEY",
            }
            if framework in fw_default_map:
                dk = fw_default_map[framework]
                required.add(dk)
                collector.records[dk].add_source(f"framework_default:{framework}")

    merged_groups: list[list[str]] = []
    for grp in either_or_groups:
        grp_clean = {k for k in grp if k not in required}
        if len(grp_clean) >= 2:
            already = False
            for idx, existing in enumerate(merged_groups):
                if set(existing) & grp_clean:
                    merged_groups[idx] = sorted(set(existing) | grp_clean)
                    already = True
                    break
            if not already:
                merged_groups.append(sorted(grp_clean))
    merged_groups.sort()

    group_union = {k for g in merged_groups for k in g}
    required -= group_union
    optional -= required
    optional -= group_union

    req_list = sorted(required)
    opt_list = sorted(optional)

    ordered_all: list[str] = []
    seen_all: set[str] = set()
    for bucket in (req_list, sorted(group_union), opt_list):
        for k in bucket:
            if k not in seen_all and len(ordered_all) < MAX_ENV_NAMES:
                seen_all.add(k)
                ordered_all.append(k)

    kept_set = set(ordered_all)
    req_list = [k for k in req_list if k in kept_set]
    opt_list = [k for k in opt_list if k in kept_set]
    merged_groups = [[k for k in g if k in kept_set] for g in merged_groups]
    merged_groups = [g for g in merged_groups if len(g) >= 2]

    evidence = {
        k: collector.records[k].sources for k in ordered_all if k in collector.records
    }

    unseen_template = sum(
        1
        for k, ev in collector.records.items()
        if (ev.template_blank or ev.readme_only)
        and k not in collector.ast_seen_names
        and not _is_observability_var(k)
        and k not in PLATFORM_DEFAULT_OPTIONAL_VARS
    )
    req_core_llm_count = sum(1 for k in req_list if k in CORE_LLM_PROVIDER_KEYS)
    ambiguous_opt_secrets = sum(
        1
        for k in opt_list
        if k in collector.ast_seen_names
        and SECRET_LIKE_RE.search(k)
        and not collector.records[k].code_optional
        and not collector.records[k].registry_optional
        and not _is_observability_var(k)
    )

    non_lk_req_count = sum(1 for k in req_list if not k.startswith("LIVEKIT_")) + (
        1 if any(k.startswith("LIVEKIT_") for k in req_list) else 0
    )
    if not req_list and not merged_groups:
        if (
            collector.local_llm_only_signals and not collector.cloud_llm_signals
        ) or collector.ui_key_input_signals:
            confidence = "high"
        elif collector.cloud_llm_signals or framework not in ("none", "other", ""):
            confidence = "low"
        else:
            confidence = "medium"
    elif (
        non_lk_req_count >= 5
        or len(req_list) >= 6
        or req_core_llm_count >= 2
        or unseen_template > 8
        or ambiguous_opt_secrets >= 4
    ):
        confidence = "low"
    elif any(
        collector.records[k].hard_required or collector.records[k].sdk_implicit
        for k in req_list
    ) or (
        merged_groups
        and any(
            collector.records[k].conditional_required
            or collector.records[k].sdk_conditional
            for k in group_union
        )
    ):
        confidence = "high"
    else:
        confidence = "medium"

    return {
        "required": req_list,
        "optional": opt_list,
        "either_or_groups": merged_groups,
        "all_names": ordered_all,
        "evidence": evidence,
        "confidence": confidence,
    }


def _read_futureagi_override(
    target_dir: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    cfg_path = target_dir / "futureagi.json"
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return None, None
    raw = _safe_read_text(cfg_path, max_bytes=131_072)
    if raw is None:
        return None, None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed, None
    except json.JSONDecodeError as exc:
        return None, {
            "code": "invalid_futureagi_json",
            "message": f"futureagi.json has invalid JSON ({exc.msg}); falling back to auto-detection.",
            "fix_suggestion": "Fix JSON syntax in futureagi.json or remove it to use automatic detection.",
            "evidence": ["futureagi.json"],
        }
    return None, None


def _detect_primary_language(
    target_dir: Path,
    entrypoints: list[str],
    files: list[tuple[Path, str, bool]],
) -> str:
    py_ep = sum(1 for ep in entrypoints if ep.lower().endswith(".py"))
    ts_ep = sum(1 for ep in entrypoints if ep.lower().endswith((".ts", ".tsx")))
    js_ep = sum(
        1 for ep in entrypoints if ep.lower().endswith((".js", ".jsx", ".mjs", ".cjs"))
    )
    if py_ep > 0 and py_ep >= ts_ep + js_ep:
        return "python"
    if ts_ep > 0 and ts_ep >= py_ep:
        return "typescript"
    if js_ep > 0 and js_ep >= py_ep:
        return "javascript"

    if (
        (target_dir / "pyproject.toml").is_file()
        or (target_dir / "requirements.txt").is_file()
    ) and not (target_dir / "package.json").is_file():
        return "python"
    if (target_dir / "package.json").is_file():
        if (target_dir / "tsconfig.json").is_file():
            return "typescript"
        if (
            not (target_dir / "pyproject.toml").is_file()
            and not (target_dir / "requirements.txt").is_file()
        ):
            return "javascript"

    ext_counts: dict[str, int] = defaultdict(int)
    for fpath, _, is_primary in files:
        if not is_primary:
            continue
        suf = fpath.suffix.lower()
        if suf == ".py":
            ext_counts["python"] += 1
        elif suf in (".ts", ".tsx"):
            ext_counts["typescript"] += 1
        elif suf in (".js", ".jsx", ".mjs", ".cjs"):
            ext_counts["javascript"] += 1
    if ext_counts:
        return max(ext_counts, key=lambda k: ext_counts[k])

    for marker, lang in (
        ("go.mod", "go"),
        ("Cargo.toml", "rust"),
        ("pom.xml", "java"),
        ("build.gradle", "java"),
        ("build.gradle.kts", "java"),
        ("Package.swift", "swift"),
        ("Gemfile", "ruby"),
        ("composer.json", "php"),
    ):
        if (target_dir / marker).is_file():
            return lang
    if any(target_dir.glob("*.tf")) or any(target_dir.glob("*/*.tf")):
        return "hcl"
    if any(target_dir.glob("*.ipynb")):
        return "python"
    return "unknown"


def _candidate_manifest_dirs(
    target_dir: Path,
    entrypoints: list[str],
    effective_root: Path,
    *,
    exclude_subfolders: Iterable[str] = (),
) -> tuple[list[Path], list[Path]]:
    target_res = target_dir.resolve()
    root_res = effective_root.resolve()
    excluded, excluded_prefixes = _normalize_excluded(exclude_subfolders)
    local_dirs: list[Path] = [target_res]
    seen: set[Path] = {target_res}

    for ep in entrypoints:
        clean_ep = _strip_dot_slash(ep)
        if not clean_ep or _is_excluded_rel(clean_ep, excluded, excluded_prefixes):
            continue
        raw_p = target_res / clean_ep
        if _has_symlink_under(raw_p, target_res) or not _is_within(raw_p, target_res):
            continue
        p = raw_p.resolve()
        cur = p.parent if p.suffix else p
        while _is_within(cur, target_res):
            rel_cur = _norm_rel(cur, target_res) if cur != target_res else ""
            if (
                cur not in seen
                and cur.is_dir()
                and not _is_excluded_rel(rel_cur, excluded, excluded_prefixes)
            ):
                seen.add(cur)
                local_dirs.append(cur)
            if cur == target_res:
                break
            cur = cur.parent

    for subname in (
        "backend",
        "server",
        "agent",
        "agents",
        "api",
        "app",
        "src",
        "python",
        "node",
        "web",
        "apps",
        "packages",
    ):
        if _is_excluded_rel(subname, excluded, excluded_prefixes):
            continue
        raw_cand = target_res / subname
        if not _is_confined_dir(raw_cand, target_res):
            continue
        cand = raw_cand.resolve()
        if cand not in seen:
            seen.add(cand)
            local_dirs.append(cand)

    try:
        for child in sorted(target_res.iterdir(), key=lambda p: p.name):
            if (
                not _is_excluded_rel(child.name, excluded, excluded_prefixes)
                and _is_confined_dir(child, target_res)
                and child.name.lower() not in SKIP_DIRS
                and child.resolve() not in seen
                and any(
                    _is_confined_file(child / m, target_res)
                    for m in (
                        "pyproject.toml",
                        "requirements.txt",
                        "package.json",
                        "uv.lock",
                        "poetry.lock",
                    )
                )
            ):
                seen.add(child.resolve())
                local_dirs.append(child.resolve())
    except OSError:
        pass

    ancestor_dirs: list[Path] = []
    if target_res != root_res:
        cur = target_res.parent
        while _is_within(cur, root_res):
            if cur not in seen and cur.is_dir():
                seen.add(cur)
                ancestor_dirs.append(cur)
            if cur == root_res:
                break
            cur = cur.parent

    return local_dirs, ancestor_dirs


def _read_pyproject(path: Path) -> dict[str, Any]:
    if tomllib is None:
        return {}
    raw = _safe_read_text(path, max_bytes=262_144)
    if not raw:
        return {}
    try:
        data = tomllib.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _read_package_json(path: Path) -> dict[str, Any]:
    raw = _safe_read_text(path, max_bytes=262_144)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def _detect_install(
    target_dir: Path,
    entrypoints: list[str],
    language: str,
    effective_root: Path,
    has_dockerfile: bool,
    has_compose: bool,
    warnings_list: list[dict[str, Any]],
    *,
    exclude_subfolders: Iterable[str] = (),
) -> tuple[str, str, Path | None, dict[str, Any], dict[str, Any]]:
    local_dirs, ancestor_dirs = _candidate_manifest_dirs(
        target_dir, entrypoints, effective_root, exclude_subfolders=exclude_subfolders
    )
    rel_sub = (
        _norm_rel(target_dir, effective_root)
        if target_dir.resolve() != effective_root.resolve()
        else ""
    )
    is_under_examples = (
        any(p.lower() in EXAMPLE_DIRS for p in Path(rel_sub).parts)
        if rel_sub
        else False
    )

    def _check_python_dir(
        d: Path, *, ancestor_only: bool = False
    ) -> tuple[str, str, dict[str, Any], bool] | None:
        pyproject_data = (
            _read_pyproject(d / "pyproject.toml")
            if (d / "pyproject.toml").is_file()
            else {}
        )
        tool_sec = (
            pyproject_data.get("tool")
            if isinstance(pyproject_data.get("tool"), dict)
            else {}
        )
        if (d / "uv.lock").is_file():
            return ("uv", "uv sync --frozen", pyproject_data, True)
        if (d / "poetry.lock").is_file():
            return ("poetry", "poetry install --no-interaction", pyproject_data, True)
        if (d / "Pipfile").is_file():
            return (
                "pipenv",
                "pipenv install",
                pyproject_data,
                (d / "Pipfile.lock").is_file(),
            )
        if ancestor_only:
            if (d / "pyproject.toml").is_file():
                if "uv" in tool_sec or "workspace" in str(tool_sec):
                    return ("uv", "uv sync", pyproject_data, False)
                if is_under_examples and (pyproject_data.get("project") or {}).get(
                    "dependencies"
                ):
                    return ("pip", "pip install -e .", pyproject_data, False)
            return None
        if (d / "pyproject.toml").is_file():
            if "uv" in tool_sec:
                return ("uv", "uv sync", pyproject_data, False)
            if "poetry" in tool_sec or "poetry" in str(
                pyproject_data.get("build-system", {}).get("build-backend", "")
            ):
                if (d / "requirements.txt").is_file() and not (
                    d / "poetry.lock"
                ).is_file():
                    rel_req = (
                        _norm_rel(d / "requirements.txt", target_dir)
                        if _is_within(d, target_dir)
                        else "requirements.txt"
                    )
                    return ("pip", f"pip install -r {rel_req}", pyproject_data, False)
                return (
                    "poetry",
                    "poetry install --no-interaction",
                    pyproject_data,
                    False,
                )
            for hint_dir in (d, target_dir):
                for hname in (
                    "Makefile",
                    "Taskfile.yml",
                    "Taskfile.yaml",
                    "Dockerfile",
                    "README.md",
                ):
                    hpath = hint_dir / hname
                    if hpath.is_file():
                        htxt = _safe_read_text(hpath, max_bytes=12_288) or ""
                        if re.search(r"\buv\s+(?:sync|run)\b", htxt):
                            return ("uv", "uv sync", pyproject_data, False)
            if (d / "requirements.txt").is_file():
                rel_req = (
                    _norm_rel(d / "requirements.txt", target_dir)
                    if _is_within(d, target_dir)
                    else "requirements.txt"
                )
                return ("pip", f"pip install -r {rel_req}", pyproject_data, False)
            return ("pip", "pip install -e .", pyproject_data, False)
        req_files = sorted(
            p
            for p in d.glob("requirements*.txt")
            if p.is_file()
            and "dev" not in p.name.lower()
            and "test" not in p.name.lower()
        )
        if not req_files:
            req_files = sorted(p for p in d.glob("requirements*.txt") if p.is_file())
        if req_files:
            rel_req = (
                _norm_rel(req_files[0], target_dir)
                if _is_within(d, target_dir)
                else req_files[0].name
            )
            return ("pip", f"pip install -r {rel_req}", {}, False)
        if (d / "setup.py").is_file() or (d / "setup.cfg").is_file():
            return ("pip", "pip install -e .", {}, False)
        return None

    def _check_js_dir(
        d: Path, *, ancestor_only: bool = False
    ) -> tuple[str, str, dict[str, Any], bool] | None:
        pkg_path = d / "package.json"
        pkg = _read_package_json(pkg_path) if pkg_path.is_file() else {}
        pm_field = str(pkg.get("packageManager") or "").lower()
        if (
            (d / "pnpm-lock.yaml").is_file()
            or (d / "pnpm-workspace.yaml").is_file()
            or pm_field.startswith("pnpm@")
        ):
            has_lock = (d / "pnpm-lock.yaml").is_file()
            return (
                "pnpm",
                "pnpm install --frozen-lockfile" if has_lock else "pnpm install",
                pkg,
                has_lock,
            )
        if (
            (d / "bun.lock").is_file()
            or (d / "bun.lockb").is_file()
            or pm_field.startswith("bun@")
        ):
            has_lock = (d / "bun.lock").is_file() or (d / "bun.lockb").is_file()
            return (
                "bun",
                "bun install --frozen-lockfile" if has_lock else "bun install",
                pkg,
                has_lock,
            )
        if (d / "yarn.lock").is_file() or pm_field.startswith("yarn@"):
            has_lock = (d / "yarn.lock").is_file()
            return (
                "yarn",
                "yarn install --frozen-lockfile" if has_lock else "yarn install",
                pkg,
                has_lock,
            )
        if (d / "package-lock.json").is_file():
            return ("npm", "npm ci", pkg, True)
        if ancestor_only and not pkg.get("workspaces"):
            return None
        if pkg_path.is_file():
            return ("npm", "npm install", pkg, False)
        return None

    is_js = language in ("typescript", "javascript")
    is_py = language == "python"

    def _search_in(
        dirs: list[Path],
        prefer_js: bool,
        *,
        ancestor_only: bool = False,
    ) -> tuple[str, str, Path, dict[str, Any], dict[str, Any], bool] | None:
        order = (
            (_check_js_dir, _check_python_dir)
            if prefer_js
            else (_check_python_dir, _check_js_dir)
        )
        for checker in order:
            if (is_py and checker is _check_js_dir) or (
                is_js and checker is _check_python_dir
            ):
                continue
            first_unlocked: (
                tuple[str, str, Path, dict[str, Any], dict[str, Any], bool] | None
            ) = None
            for d in dirs:
                res = checker(d, ancestor_only=ancestor_only)
                if res is not None:
                    fam, cmd, meta, has_lock = res
                    packed = (
                        (fam, cmd, d, meta, {}, has_lock)
                        if checker is _check_python_dir
                        else (fam, cmd, d, {}, meta, has_lock)
                    )
                    if has_lock:
                        return packed
                    if first_unlocked is None:
                        first_unlocked = packed
            if first_unlocked is not None:
                return first_unlocked
        for checker in order:
            first_unlocked = None
            for d in dirs:
                res = checker(d, ancestor_only=ancestor_only)
                if res is not None:
                    fam, cmd, meta, has_lock = res
                    packed = (
                        (fam, cmd, d, meta, {}, has_lock)
                        if checker is _check_python_dir
                        else (fam, cmd, d, {}, meta, has_lock)
                    )
                    if has_lock:
                        return packed
                    if first_unlocked is None:
                        first_unlocked = packed
            if first_unlocked is not None:
                return first_unlocked
        return None

    local_hit = _search_in(local_dirs, prefer_js=is_js)
    if local_hit is not None:
        fam, cmd, mdir, pyproject_meta, pkg_meta, has_lock = local_hit
        if not has_lock and ancestor_dirs:
            anc_hit = _search_in(
                ancestor_dirs,
                prefer_js=(fam in ("npm", "pnpm", "yarn", "bun")),
                ancestor_only=True,
            )
            if anc_hit is not None and anc_hit[5]:
                anc_fam, anc_cmd, anc_dir, _, _, _ = anc_hit
                if (
                    fam in ("npm", "pnpm", "yarn", "bun")
                    and anc_fam in ("npm", "pnpm", "yarn", "bun")
                ) or (
                    fam in ("pip", "uv", "poetry", "pipenv")
                    and anc_fam in ("pip", "uv", "poetry", "pipenv")
                ):
                    fam, cmd = anc_fam, anc_cmd
                    has_lock = True
                    warnings_list.append(
                        {
                            "code": "shared_parent_lockfile",
                            "message": f"Lockfile lives in parent workspace directory ({anc_dir.name}) outside target folder.",
                            "fix_suggestion": "Pin dependencies with a lockfile or point at the workspace root.",
                            "evidence": [str(anc_dir.name)],
                        }
                    )
        if not has_lock and fam in (
            "pip",
            "npm",
            "uv",
            "poetry",
            "pnpm",
            "yarn",
            "bun",
        ):
            warnings_list.append(
                {
                    "code": "missing_lockfile",
                    "message": f"No lockfile found alongside {fam} dependency manifest.",
                    "fix_suggestion": "Add a lockfile (uv.lock, poetry.lock, package-lock.json, or pnpm-lock.yaml) for reproducible builds.",
                    "evidence": [_norm_rel(mdir, target_dir) or "."],
                }
            )
        return fam, cmd, mdir, pyproject_meta, pkg_meta

    anc_hit = _search_in(ancestor_dirs, prefer_js=is_js, ancestor_only=True)
    if anc_hit is not None:
        fam, cmd, anc_dir, pyproject_meta, pkg_meta, _ = anc_hit
        warnings_list.append(
            {
                "code": "shared_parent_lockfile",
                "message": f"Dependency manifest lives in parent workspace directory ({anc_dir.name}) outside target folder.",
                "fix_suggestion": "Pin dependencies with a lockfile or point at the workspace root.",
                "evidence": [str(anc_dir.name)],
            }
        )
        return fam, cmd, anc_dir, pyproject_meta, pkg_meta

    if has_compose:
        return "docker", "docker compose build", target_dir, {}, {}
    if has_dockerfile:
        return "docker", "docker build .", target_dir, {}, {}

    warnings_list.append(
        {
            "code": "missing_manifest",
            "message": "No Python or Node dependency manifest (pyproject.toml, requirements.txt, package.json) or Dockerfile found.",
            "fix_suggestion": "Add requirements.txt, pyproject.toml, or package.json so dependencies install deterministically.",
            "evidence": [],
        }
    )
    return "none", "", None, {}, {}


def _detect_runtime_version(
    target_dir: Path,
    manifest_dir: Path | None,
    language: str,
    pyproject_meta: dict[str, Any],
    pkg_meta: dict[str, Any],
    dockerfile_info: dict[str, Any],
) -> str | None:
    search_dirs = [d for d in (target_dir, manifest_dir) if d is not None]
    if language == "python":
        for d in search_dirs:
            pv = d / ".python-version"
            if pv.is_file():
                txt = (_safe_read_text(pv, max_bytes=1024) or "").strip().splitlines()
                if txt:
                    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", txt[0])
                    if m:
                        return m.group(1)
            rt = d / "runtime.txt"
            if rt.is_file():
                txt = _safe_read_text(rt, max_bytes=1024) or ""
                m = re.search(r"python-(\d+\.\d+(?:\.\d+)?)", txt)
                if m:
                    return m.group(1)
        req_py = str((pyproject_meta.get("project") or {}).get("requires-python") or "")
        if not req_py:
            req_py = str(
                ((pyproject_meta.get("tool") or {}).get("poetry") or {})
                .get("dependencies", {})
                .get("python")
                or ""
            )
        if req_py:
            return req_py.strip()
        base_img = str(dockerfile_info.get("base_image") or "")
        m = re.search(r"python[:\-](\d+\.\d+(?:\.\d+)?)", base_img, re.IGNORECASE)
        if m:
            return m.group(1)
    elif language in ("typescript", "javascript"):
        for d in search_dirs:
            for fname in (".nvmrc", ".node-version"):
                nf = d / fname
                if nf.is_file():
                    txt = (_safe_read_text(nf, max_bytes=1024) or "").strip()
                    m = re.search(r"v?(\d+(?:\.\d+)?)", txt)
                    if m:
                        return m.group(1)
        eng = (
            pkg_meta.get("engines") if isinstance(pkg_meta.get("engines"), dict) else {}
        )
        if eng.get("node"):
            return str(eng["node"]).strip()
        base_img = str(dockerfile_info.get("base_image") or "")
        m = re.search(r"node[:\-](\d+(?:\.\d+)?)", base_img, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _parse_dockerfile_info(dockerfiles: list[Path]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "base_image": "",
        "cmd": "",
        "entrypoint": "",
        "ports": [],
        "has_root_apt": False,
        "has_gpu": False,
        "has_conda": False,
        "files": [],
    }
    if not dockerfiles:
        return info
    ranked = sorted(
        dockerfiles, key=lambda p: (len(p.parts), p.name != "Dockerfile", p.name)
    )
    for df in ranked:
        content = _safe_read_text(df, max_bytes=262_144)
        if not content:
            continue
        info["files"].append(df.name)
        low = content.lower()
        if "apt-get install" in low or "apk add" in low:
            info["has_root_apt"] = True
        if "nvidia/cuda" in low or (
            "cuda" in low and ("cudnn" in low or "nvidia" in low)
        ):
            info["has_gpu"] = True
        if "conda" in low and any(
            tok in low
            for tok in ("miniconda", "anaconda", "conda install", "conda env")
        ):
            info["has_conda"] = True

        if DockerfileParser is not None and not info["cmd"]:
            try:
                dfp = DockerfileParser(fileobj=BytesIO())
                dfp.content = content
                if dfp.baseimage and not info["base_image"]:
                    info["base_image"] = str(dfp.baseimage)
                cmd_val = ""
                ep_val = ""
                for step in dfp.structure:
                    inst = str(step.get("instruction") or "").upper()
                    val = str(step.get("value") or "").strip()
                    if inst == "EXPOSE":
                        for pm in re.findall(r"\b(\d{2,5})\b", val):
                            pnum = int(pm)
                            if pnum not in info["ports"]:
                                info["ports"].append(pnum)
                    elif inst == "CMD":
                        cmd_val = _normalize_docker_cmd(val)
                    elif inst == "ENTRYPOINT":
                        ep_val = _normalize_docker_cmd(val)
                if ep_val and cmd_val:
                    info["cmd"] = f"{ep_val} {cmd_val}".strip()
                elif cmd_val:
                    info["cmd"] = cmd_val
                elif ep_val:
                    info["cmd"] = ep_val
                info["entrypoint"] = ep_val
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
        if not info["base_image"]:
            m = re.search(r"(?im)^\s*FROM\s+([^\s]+)", content)
            if m:
                info["base_image"] = m.group(1)
        if not info["ports"]:
            for m in re.finditer(r"(?im)^\s*EXPOSE\s+(.+)$", content):
                for pm in re.findall(r"\b(\d{2,5})\b", m.group(1)):
                    pnum = int(pm)
                    if pnum not in info["ports"]:
                        info["ports"].append(pnum)
    return info


def _normalize_docker_cmd(raw: str) -> str:
    s = raw.strip()
    if s.startswith("["):
        try:
            parts = json.loads(s)
            if isinstance(parts, list):
                return shlex.join(str(x) for x in parts)
        except (json.JSONDecodeError, ValueError):
            pass
    return s


def _parse_compose_info(compose_files: list[Path], target_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "has_compose": bool(compose_files),
        "root_compose": False,
        "services": [],
        "build_services": [],
        "unsupported_services": [],
        "has_gpu": False,
        "ports": [],
        "files": [],
    }
    for cf in sorted(compose_files, key=lambda p: (len(p.parts), p.name)):
        content = _safe_read_text(cf, max_bytes=262_144)
        if not content:
            continue
        rel = _norm_rel(cf, target_dir)
        info["files"].append(rel)
        if cf.parent.resolve() == target_dir.resolve():
            info["root_compose"] = True
        if re.search(r"\b(?:nvidia|gpus|driver:\s*nvidia)\b", content, re.IGNORECASE):
            info["has_gpu"] = True
        if yaml is None:
            continue
        try:
            doc = yaml.safe_load(content)
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
            continue
        for sname, sdef in doc["services"].items():
            if not isinstance(sdef, dict):
                continue
            sname_str = str(sname)
            info["services"].append(sname_str)
            if sdef.get("build"):
                info["build_services"].append(sname_str)
            hay = f"{sname_str} {sdef.get('image') or ''}".lower()
            for bad in HOSTED_RUNTIME_CATALOG["unsupported_services"]:
                if (
                    re.search(rf"(?<![a-z0-9]){re.escape(bad)}(?![a-z0-9])", hay)
                    and bad not in info["unsupported_services"]
                ):
                    info["unsupported_services"].append(bad)
            for port_entry in sdef.get("ports") or []:
                pm = re.search(r"(\d{2,5})\s*:\s*(\d{2,5})", str(port_entry))
                if pm:
                    pnum = int(pm.group(2))
                    if pnum not in info["ports"]:
                        info["ports"].append(pnum)
    return info


def _parse_procfile(procfiles: list[Path]) -> dict[str, str]:
    entries: dict[str, str] = {}
    for pf in procfiles:
        raw = _safe_read_text(pf, max_bytes=65_536)
        if not raw:
            continue
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or ":" not in s:
                continue
            k, v = s.split(":", 1)
            entries[k.strip().lower()] = v.strip()
    return entries


def _inspect_python_entrypoint(path: Path, rel: str) -> dict[str, Any]:
    sig: dict[str, Any] = {
        "rel": rel,
        "has_main": False,
        "has_cli": False,
        "has_relative_import": False,
        "http_kind": None,
        "asgi_var": None,
        "port": None,
        "livekit_cli": False,
        "has_root_agent": False,
        "exported_symbol": None,
        "top_level_exec": False,
    }
    content = _safe_read_text(path)
    if not content:
        return sig
    tree = _safe_ast_parse(content)
    if tree is None:
        if "FastAPI(" in content or "uvicorn.run" in content:
            sig["http_kind"] = "fastapi"
        elif "streamlit" in content:
            sig["http_kind"] = "streamlit"
        elif "if __name__" in content:
            sig["has_main"] = True
        return sig

    imports: set[str] = set()
    for node in _safe_ast_walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imports.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                sig["has_relative_import"] = True
            if node.module:
                imports.add(node.module)
            for a in node.names:
                imports.add(f"{node.module}.{a.name}" if node.module else a.name)

    def _has_imp(prefix: str) -> bool:
        return any(i == prefix or i.startswith(prefix + ".") for i in imports)

    if _has_imp("streamlit"):
        sig["http_kind"] = "streamlit"
        sig["port"] = 8501
    elif _has_imp("chainlit"):
        sig["http_kind"] = "chainlit"
        sig["port"] = 8000
    elif _has_imp("gradio"):
        sig["http_kind"] = "gradio"
        sig["port"] = 7860
    elif _has_imp("dash"):
        sig["http_kind"] = "flask"
        sig["port"] = 8050

    for stmt in tree.body:
        if isinstance(stmt, ast.If):
            t = stmt.test
            if (
                isinstance(t, ast.Compare)
                and isinstance(t.left, ast.Name)
                and t.left.id == "__name__"
            ):
                sig["has_main"] = True
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id == "root_agent":
                        sig["has_root_agent"] = True
                        sig["exported_symbol"] = "root_agent"
                    elif sig["exported_symbol"] is None and tgt.id in (
                        "agent",
                        "graph",
                        "app",
                        "crew",
                        "workflow",
                        "chatbot",
                    ):
                        sig["exported_symbol"] = tgt.id
                    if isinstance(stmt.value, ast.Call):
                        cname = _dotted_name(stmt.value.func).split(".")[-1]
                        if cname in ("FastAPI", "Starlette", "AgentOS", "get_app"):
                            sig["http_kind"] = "fastapi"
                            sig["asgi_var"] = tgt.id
                            sig["port"] = sig["port"] or 8000
                        elif cname in ("Flask", "Quart", "Dash"):
                            sig["http_kind"] = "flask"
                            sig["asgi_var"] = tgt.id
                            sig["port"] = sig["port"] or 5000
                        elif cname == "Sanic":
                            sig["http_kind"] = "sanic"
                            sig["asgi_var"] = tgt.id
                            sig["port"] = sig["port"] or 8000
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if sig["exported_symbol"] is None and not stmt.name.startswith("_"):
                sig["exported_symbol"] = stmt.name
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            fn = _dotted_name(stmt.value.func)
            if fn in (
                "asyncio.run",
                "main",
                "run",
                "cli.run_app",
                "agents.cli.run_app",
            ) or fn.endswith((".launch", ".run", ".kickoff", ".serve")):
                sig["top_level_exec"] = True

    for node in _safe_ast_walk(tree):
        if isinstance(node, ast.Call):
            fn = _dotted_name(node.func)
            leaf = fn.split(".")[-1]
            if fn in ("uvicorn.run", "hypercorn.run") or (
                fn.endswith(".serve") and (_has_imp("agno") or _has_imp("fastapi"))
            ):
                sig["http_kind"] = sig["http_kind"] or "fastapi"
                for kw in node.keywords:
                    if (
                        kw.arg == "port"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, int)
                        and not isinstance(kw.value.value, bool)
                    ):
                        sig["port"] = kw.value.value
                    if (
                        kw.arg == "app"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and ":" in kw.value.value
                    ):
                        sig["asgi_var"] = kw.value.value
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and ":" in node.args[0].value
                ):
                    sig["asgi_var"] = node.args[0].value
            elif (
                leaf in ("FastAPI", "Starlette", "AgentOS") and sig["http_kind"] is None
            ):
                sig["http_kind"] = "fastapi"
                sig["port"] = sig["port"] or 8000
            elif leaf in ("Flask", "Quart", "Dash") and sig["http_kind"] is None:
                sig["http_kind"] = "flask"
                sig["port"] = sig["port"] or 5000
            elif leaf in (
                "HTTPServer",
                "ThreadingHTTPServer",
                "WSGIServer",
                "Application",
            ) and (
                _has_imp("http.server") or _has_imp("aiohttp") or _has_imp("tornado")
            ):
                sig["http_kind"] = sig["http_kind"] or "http"
                sig["port"] = sig["port"] or 8000
            elif fn.endswith(".launch") and _has_imp("gradio"):
                sig["http_kind"] = "gradio"
                sig["port"] = sig["port"] or 7860
            elif (fn.endswith("cli.run_app") or fn == "run_app") and _has_imp(
                "livekit"
            ):
                sig["livekit_cli"] = True
                sig["has_cli"] = True
            elif fn in (
                "argparse.ArgumentParser",
                "ArgumentParser",
                "typer.Typer",
                "typer.run",
                "fire.Fire",
                "click.command",
                "click.group",
                "input",
            ):
                sig["has_cli"] = True
            elif fn.endswith(".run"):
                for kw in node.keywords:
                    if kw.arg == "transport":
                        tv = _const_str(kw.value)
                        if tv and tv.lower() in ("sse", "streamable-http", "http"):
                            sig["http_kind"] = sig["http_kind"] or "mcp_http"
                            sig["port"] = sig["port"] or 8000

    if _has_imp("click") or _has_imp("typer") or _has_imp("argparse"):
        sig["has_cli"] = True
    return sig


def _inspect_js_entrypoint(path: Path, rel: str) -> dict[str, Any]:
    sig: dict[str, Any] = {
        "rel": rel,
        "http_kind": None,
        "port": None,
        "has_cli": False,
        "livekit_cli": False,
        "exported_symbol": None,
    }
    content = _safe_read_text(path)
    if not content:
        return sig
    if re.search(r"(?:^|/)app/(?:.*/)?route\.[jt]sx?$", rel) or re.search(
        r"(?:^|/)pages/api/.*\.[jt]sx?$", rel
    ):
        sig["http_kind"] = "next"
        sig["port"] = 3000
    if re.search(
        r"\b(?:express\s*\(|fastify\s*\(|new\s+Hono\s*\(|new\s+Koa\s*\(|http\.createServer|createServer\s*\(|Bun\.serve\s*\(|Deno\.serve\s*\(|\.\s*listen\s*\(|WebSocketServer|NestFactory\.create)\b",
        content,
    ):
        sig["http_kind"] = sig["http_kind"] or "http"
        pm = re.search(r"\.listen\s*\(\s*(\d{3,5})", content)
        if pm:
            sig["port"] = int(pm.group(1))
        else:
            pm2 = re.search(
                r"\bport\s*[:=]\s*(?:Number\([^)\n]{0,120}\)\s*\|\|\s*)?(\d{3,5})\b",
                content,
            )
            sig["port"] = int(pm2.group(1)) if pm2 else 3000
    if re.search(r"\b(?:cli\.runApp|defineAgent)\b", content) and "@livekit" in content:
        sig["livekit_cli"] = True
        sig["has_cli"] = True
    if re.search(
        r"\b(?:readline|commander|yargs|process\.argv|createInterface|@clack/prompts|inquirer|ink)\b",
        content,
    ):
        sig["has_cli"] = True
    m_exp = re.search(
        r"\bexport\s+(?:default\s+)?(?:async\s+)?(?:function|class|const)\s+([A-Za-z_][A-Za-z0-9_]*)",
        content,
    )
    if m_exp:
        sig["exported_symbol"] = m_exp.group(1)
    return sig


def _py_module_path(rel: str) -> str:
    p = _strip_dot_slash(rel).removesuffix(".py")
    if p.endswith(("/__init__", "/__main__")):
        p = p[:-9]
    return p.replace("/", ".")


def _rank_py_sigs(sigs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _score(s: dict[str, Any]) -> tuple[int, int, int, int, int, int, str]:
        rel = s["rel"]
        base = posixpath.basename(rel).lower()
        is_helper = 1 if _is_helper_or_aux_script(rel) else 0
        runnable_flag = bool(
            s["has_main"]
            or s["has_cli"]
            or s["top_level_exec"]
            or s["livekit_cli"]
            or s["http_kind"]
        )
        is_non_launcher = (
            1
            if (
                base in NON_LAUNCHER_AGENT_BASENAMES
                or (base.startswith("_") and base != "__main__.py")
                or (base == "agent.py" and not runnable_flag)
            )
            else 0
        )
        runnable = 0 if runnable_flag else 1
        ep_or_near = (
            0
            if (
                s.get("is_ep")
                and runnable_flag
                and not is_non_launcher
                and not is_helper
            )
            else (1 if (s.get("near_ep") or "/" not in rel) else 2)
        )
        pref_idx = (
            PREFERRED_PY_RUNNER_NAMES.index(base)
            if base in PREFERRED_PY_RUNNER_NAMES
            else 50
        )
        depth = rel.count("/") + 1
        return (is_helper, is_non_launcher, runnable, ep_or_near, pref_idx, depth, rel)

    return sorted(sigs, key=_score)


def _rank_js_sigs(sigs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _score(s: dict[str, Any]) -> tuple[int, int, int, int, int, int, str]:
        rel = s["rel"]
        base = posixpath.basename(rel).lower()
        is_helper = 1 if _is_helper_or_aux_script(rel) else 0
        is_non_launcher = 1 if base in NON_LAUNCHER_AGENT_BASENAMES else 0
        is_http = 0 if s.get("http_kind") else 1
        ep_prio = 0 if (s.get("is_ep") and not is_non_launcher and not is_helper) else 1
        depth = rel.count("/") + 1
        pref_idx = (
            PREFERRED_JS_RUNNER_NAMES.index(base)
            if base in PREFERRED_JS_RUNNER_NAMES
            else 50
        )
        return (is_helper, is_non_launcher, is_http, ep_prio, depth, pref_idx, rel)

    return sorted(sigs, key=_score)


def _python_cli_cmd(
    sig: dict[str, Any], target_dir: Path, effective_root: Path, install_family: str
) -> str:
    rel = sig["rel"]
    p = target_dir / rel
    has_pkg_init = p.parent != target_dir and (p.parent / "__init__.py").is_file()
    prefix = "uv run python" if install_family == "uv" else "python"
    if (
        target_dir.resolve() != effective_root.resolve()
        and (target_dir / "__init__.py").is_file()
        and (target_dir.parent / "__init__.py").is_file()
    ):
        full_rel = _norm_rel(p, effective_root)
        full_mod = _py_module_path(full_rel)
        if full_mod and all(part.isidentifier() for part in full_mod.split(".")):
            return f"{prefix} -m {full_mod}"
    mod_rel = (
        rel[4:] if rel.startswith("src/") and (target_dir / "src").is_dir() else rel
    )
    mod = _py_module_path(mod_rel)
    valid_mod = bool(mod) and all(part.isidentifier() for part in mod.split("."))
    if valid_mod and (
        rel.endswith("/__main__.py")
        or (sig.get("has_relative_import") and has_pkg_init)
    ):
        return f"{prefix} -m {mod}"
    return f"{prefix} {rel}"


_JS_RUNNER_BINS = frozenset({"tsx", "ts-node", "node", "bun", "nodemon"})
_JS_RUNNER_VALUE_FLAGS = frozenset(
    {"--import", "-r", "--require", "--loader", "--tsconfig", "--env-file"}
)
_JS_SCRIPT_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")


def _find_js_runner_target(body: str) -> tuple[str, str] | None:
    try:
        tokens = shlex.split(body)
    except ValueError:
        tokens = body.split()
    n = len(tokens)
    for i, tok in enumerate(tokens):
        if tok not in _JS_RUNNER_BINS:
            continue
        j = i + 1
        if j < n and tokens[j] == "run":
            j += 1
        if j < n and tokens[j] == "watch":
            j += 1
        while j < n:
            cur = tokens[j]
            if not cur or cur in ("&&", "||", "|", ";") or any(c in cur for c in "&|;"):
                break
            if cur in _JS_RUNNER_VALUE_FLAGS:
                j += 2
                continue
            if cur.startswith("-"):
                j += 1
                continue
            if cur.lower().endswith(_JS_SCRIPT_EXTS):
                return (tok, cur)
            break
    return None


def _ts_runner_for_deps(
    install_family: str, deps: dict[str, Any] | None = None
) -> str:
    if install_family == "bun":
        return "bun run"
    if deps and "tsx" not in deps and "ts-node" in deps:
        return "npx ts-node"
    return "npx tsx"


def _rewrite_node_ts_command(
    start_command: str, install_family: str, deps: dict[str, Any] | None = None
) -> str:
    stripped = start_command.strip()
    if not stripped:
        return start_command
    parts = stripped.split()
    if not parts or parts[0].lower() != "node":
        return start_command
    idx = 1
    while idx < len(parts) and parts[idx].startswith("--"):
        idx += 1
    if idx < len(parts) and parts[idx].lower().endswith((".ts", ".tsx")):
        ts_runner = _ts_runner_for_deps(install_family, deps)
        rest = " ".join(parts[idx:])
        return f"{ts_runner} {rest}"
    return start_command


def _extract_concrete_js_script(
    body: str,
    pm: str,
    deps: dict[str, Any],
    js_sigs: list[dict[str, Any]],
    framework: str,
    has_web_dep: bool,
    is_desktop_or_cli: bool,
) -> tuple[str, str, int | None] | None:
    low = body.lower()
    if "electron-vite" in low:
        return ("cli", f"{pm} exec electron-vite dev", None)
    if re.search(r"\bnext\s+(?:dev|start)\b", low):
        return (
            "http_server",
            "npx next dev" if "dev" in low else "npx next start",
            3000,
        )
    if re.search(r"\b(?:vite|nuxt|svelte-kit|remix)\b", low):
        m_run = re.search(r"\b(vite|nuxt|svelte-kit|remix)\b", low)
        runner = m_run.group(1) if m_run else "vite"
        return ("http_server", f"npx {runner}", 5173 if runner == "vite" else 3000)
    if re.search(r"\bnest\s+start\b", low):
        return ("http_server", "npx nest start", 3000)
    if "wrangler" in low:
        return ("http_server", "npx wrangler dev", 8787)
    if "mastra" in low and not is_desktop_or_cli:
        return ("http_server", "mastra dev" if "dev" in low else "mastra start", 4111)

    found_js = _find_js_runner_target(body)
    if found_js:
        runner_bin, target_file = found_js
        if ".erb/" not in target_file and "check-port" not in target_file:
            target_base = Path(target_file).name.lower()
            target_parts_low = [p.lower() for p in Path(target_file).parts]
            is_http = (
                any(s.get("http_kind") is not None for s in js_sigs)
                or target_base in ("server.ts", "server.js")
                or "server" in target_parts_low[:-1]
                or (
                    has_web_dep
                    and any(tok in target_file.lower() for tok in ("server", "api"))
                )
            )
            is_ts_target = target_file.lower().endswith((".ts", ".tsx"))
            if any(s.get("livekit_cli") for s in js_sigs) or framework == "livekit":
                if runner_bin == "bun" or (pm == "bun" and is_ts_target):
                    runner = "bun run"
                elif is_ts_target:
                    runner = (
                        "npx ts-node"
                        if runner_bin == "ts-node"
                        else (
                            "npx tsx"
                            if runner_bin == "tsx"
                            else _ts_runner_for_deps(pm, deps)
                        )
                    )
                else:
                    runner = "node" if runner_bin == "nodemon" else runner_bin
                return ("cli", f"{runner} {target_file}", None)
            if runner_bin == "bun" or (pm == "bun" and is_ts_target):
                cmd = f"bun run {target_file}"
            elif is_ts_target or runner_bin in ("tsx", "ts-node"):
                ts_runner = (
                    "npx ts-node"
                    if runner_bin == "ts-node"
                    else (
                        "npx tsx"
                        if runner_bin == "tsx"
                        else _ts_runner_for_deps(pm, deps)
                    )
                )
                cmd = f"{ts_runner} {target_file}"
            else:
                cmd = f"node {target_file}"
            port = next(
                (s["port"] for s in js_sigs if s.get("port")), 3000 if is_http else None
            )
            return ("http_server" if is_http else "cli", cmd, port)
    return None


def _js_script_to_start(
    scripts: dict[str, Any],
    install_family: str,
    deps: dict[str, Any],
    js_sigs: list[dict[str, Any]],
    framework: str,
    pkg_bin: Any,
    *,
    is_workspace_root: bool = False,
) -> tuple[str, str, int | None] | None:
    pm = install_family if install_family in ("pnpm", "bun", "yarn", "npm") else "npm"
    run_prefix = f"{pm} run" if pm != "yarn" else "yarn"
    ranked_js = _rank_js_sigs(js_sigs)

    all_script_str = " ".join(str(v) for v in scripts.values()).lower()
    is_desktop_or_cli = bool(pkg_bin) or any(
        d in deps for d in ("ink", "commander", "yargs", "electron", "electron-vite")
    )
    has_web_dep = any(
        d in deps
        for d in (
            "express",
            "fastify",
            "hono",
            "koa",
            "@nestjs/core",
            "ws",
            "socket.io",
            "vite",
            "nuxt",
            "astro",
        )
    )

    if "astro" in deps or "astro dev" in all_script_str:
        return ("http_server", "npx astro dev", 4321)

    if (
        framework == "mastra" or "mastra" in deps or "@mastra/core" in deps
    ) and not is_desktop_or_cli:
        for sname in ("dev", "start"):
            body = str(scripts.get(sname) or "")
            if "mastra" in body.lower():
                return (
                    "http_server",
                    "mastra dev" if "dev" in body.lower() else "mastra start",
                    4111,
                )
        if "mastra" in all_script_str:
            return ("http_server", "mastra dev", 4111)

    priority_names = (
        "dev:server",
        "server",
        "dev",
        "start",
        "serve",
        "start:dev",
        "start:prod",
    )
    for sname in priority_names:
        body = str(scripts.get(sname) or "").strip()
        if not body:
            continue
        direct = _extract_concrete_js_script(
            body, pm, deps, js_sigs, framework, has_web_dep, is_desktop_or_cli
        )
        if direct is not None:
            return direct
        for sub_m in re.finditer(r"\b(?:npm|pnpm|bun)\s+run\s+([A-Za-z0-9_:-]+)", body):
            sub_name = sub_m.group(1)
            sub_body = str(scripts.get(sub_name) or "").strip()
            if sub_body and sub_name != sname:
                expanded = _extract_concrete_js_script(
                    sub_body,
                    pm,
                    deps,
                    js_sigs,
                    framework,
                    has_web_dep,
                    is_desktop_or_cli,
                )
                if expanded is not None:
                    return expanded

    workspace_runner_re = re.compile(
        r"\b(?:turbo|concurrently|npm-run-all|lerna|nx)\b|--workspace|--filter|\bpnpm\s+-r\b|\bnpm\s+run\s+\S+\s+-w\b|\byarn\s+workspace\b",
        re.IGNORECASE,
    )
    for sname in ("dev", "start", "serve", "server", "start:dev", "start:prod"):
        body = str(scripts.get(sname) or "").strip()
        if not body:
            continue
        low = body.lower()
        if "check-port-in-use" in low or ".erb/scripts/" in low:
            return (
                "cli",
                f"{pm} start" if sname == "start" else f"{run_prefix} {sname}",
                None,
            )
        if "webpack" in low and not is_desktop_or_cli:
            return ("http_server", f"{pm} run {sname} webpack", 8080)
        if is_workspace_root or workspace_runner_re.search(body):
            if has_web_dep and not is_desktop_or_cli:
                return ("http_server", f"{run_prefix} {sname}", 3000)
            return ("cli", f"{run_prefix} {sname}", None)

        if ranked_js:
            top_js = ranked_js[0]
            top_base = Path(top_js["rel"]).name.lower()
            if top_js.get("http_kind") == "next":
                return ("http_server", "npx next dev", 3000)
            if top_js.get("http_kind") is not None or top_base in (
                "server.ts",
                "server.js",
            ):
                runner = _ts_runner_for_deps(pm, deps)
                cmd = (
                    f"{runner} {top_js['rel']}"
                    if top_js["rel"].endswith((".ts", ".tsx"))
                    else f"node {top_js['rel']}"
                )
                return ("http_server", cmd, top_js.get("port") or 3000)
            if top_base in (
                "index.ts",
                "index.tsx",
                "main.ts",
                "index.js",
                "main.js",
            ) and not any(d in deps for d in ("electron", "electron-vite")):
                if top_js["rel"].endswith((".ts", ".tsx")):
                    runner = _ts_runner_for_deps(pm, deps)
                    return ("cli", f"{runner} {top_js['rel']}", None)
                return ("cli", f"node {top_js['rel']}", None)

        if isinstance(pkg_bin, dict) and pkg_bin:
            return ("cli", next(iter(pkg_bin.keys())), None)

        if has_web_dep and not is_desktop_or_cli:
            return ("http_server", f"{run_prefix} {sname}", 3000)
        return ("cli", f"{run_prefix} {sname}", None)

    if "next" in deps:
        return ("http_server", "npx next dev", 3000)
    if "webpack" in deps and not is_desktop_or_cli:
        return ("http_server", "npx webpack", 8080)
    return None


def _analyze_runtime(
    target_dir: Path,
    entrypoints: list[str],
    framework: str,
    effective_root: Path,
    files: list[tuple[Path, str, bool]],
    special: dict[str, list[Path]],
    has_agent: bool,
    candidate_entrypoints: list[str] | None = None,
    *,
    exclude_subfolders: Iterable[str] = (),
    deadline: float | None = None,
) -> dict[str, Any]:
    warnings_list: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    excluded, excluded_prefixes = _normalize_excluded(exclude_subfolders)

    override, override_warn = _read_futureagi_override(target_dir)
    if override_warn:
        warnings_list.append(override_warn)

    dockerfile_info = _parse_dockerfile_info(special.get("dockerfiles") or [])
    compose_info = _parse_compose_info(special.get("compose") or [], target_dir)
    procfile = _parse_procfile(special.get("procfiles") or [])
    has_dockerfile = bool(special.get("dockerfiles"))
    has_compose = bool(compose_info["has_compose"])

    language = _detect_primary_language(target_dir, entrypoints, files)

    unsupported_langs = frozenset({"go", "rust", "java", "swift", "ruby", "php", "hcl"})
    runtime_supported = True
    if not has_agent:
        if language in unsupported_langs and not has_dockerfile:
            runtime_supported = False
            blocks.append(
                {
                    "code": "unsupported_runtime",
                    "message": f"Repository uses unsupported {language} runtime with no Python/JS agent or Dockerfile.",
                    "fix_suggestion": "Provide a Python or JS/TS agent repository or add a runnable Dockerfile.",
                    "evidence": [language],
                }
            )
        return {
            "mode": "none",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": language,
            "runtime_version": None,
            "port": None,
            "has_dockerfile": has_dockerfile,
            "has_compose": has_compose,
            "runtime_supported": runtime_supported,
            "runtime_warnings": warnings_list,
            "runtime_blocks": blocks,
            "confidence": "high",
        }

    install_family, install_command, manifest_dir, pyproject_meta, pkg_meta = (
        _detect_install(
            target_dir,
            entrypoints,
            language,
            effective_root,
            has_dockerfile,
            has_compose,
            warnings_list,
            exclude_subfolders=exclude_subfolders,
        )
    )
    runtime_version = _detect_runtime_version(
        target_dir, manifest_dir, language, pyproject_meta, pkg_meta, dockerfile_info
    )

    if dockerfile_info["has_root_apt"]:
        warnings_list.append(
            {
                "code": "root_apt_get",
                "message": "Dockerfile runs system package installation (apt-get/apk) requiring container build privileges.",
                "fix_suggestion": "Prefer pure Python/Node dependencies or verify system packages are available in the hosted base image.",
                "evidence": dockerfile_info["files"][:2],
            }
        )
    if dockerfile_info["has_gpu"] or compose_info["has_gpu"]:
        warnings_list.append(
            {
                "code": "gpu_cuda_required",
                "message": "Container configuration references NVIDIA/CUDA GPU runtime.",
                "fix_suggestion": "Hosted sandboxes run on CPU; configure a hosted LLM API provider instead of local GPU inference.",
                "evidence": (dockerfile_info["files"] + compose_info["files"])[:2],
            }
        )
    if (
        dockerfile_info["has_conda"]
        or (target_dir / "environment.yml").is_file()
        or (target_dir / "environment.yaml").is_file()
    ):
        warnings_list.append(
            {
                "code": "conda_environment",
                "message": "Repository uses Conda environment packaging.",
                "fix_suggestion": "Add a requirements.txt or pyproject.toml for faster, reliable hosted installs.",
                "evidence": ["environment.yml"],
            }
        )
    if compose_info["unsupported_services"]:
        svcs = ", ".join(sorted(compose_info["unsupported_services"]))
        warnings_list.append(
            {
                "code": "unsupported_compose_service",
                "message": f"docker-compose defines services outside the standard hosted catalog ({svcs}).",
                "fix_suggestion": "Supply external managed service URLs via environment variables or simplify compose services.",
                "evidence": compose_info["files"][:2],
            }
        )

    all_dep_text = (
        json.dumps(pyproject_meta, default=str).lower()
        + json.dumps(pkg_meta, default=str).lower()
    )
    for req_cand in (
        target_dir / "requirements.txt",
        (manifest_dir / "requirements.txt") if manifest_dir else None,
    ):
        if req_cand and _is_confined_file(req_cand, effective_root):
            all_dep_text += (
                "\n" + (_safe_read_text(req_cand, max_bytes=131_072) or "").lower()
            )
    gpu_hits = [
        gp
        for gp in HOSTED_RUNTIME_CATALOG["gpu_packages"]
        if re.search(rf"(?<![a-z0-9_-]){re.escape(gp)}(?![a-z0-9_-])", all_dep_text)
    ]
    if gpu_hits and not any(w["code"] == "gpu_cuda_required" for w in warnings_list):
        warnings_list.append(
            {
                "code": "gpu_cuda_required",
                "message": f"Dependencies include GPU/CUDA packages ({', '.join(sorted(gpu_hits)[:3])}).",
                "fix_suggestion": "Hosted sandboxes run on CPU; make GPU packages optional or use an API-backed model.",
                "evidence": sorted(gpu_hits)[:3],
            }
        )

    if runtime_version:
        if language == "python":
            m_py = re.search(r"(\d+)\.(\d+)", runtime_version)
            if m_py:
                maj, minor = int(m_py.group(1)), int(m_py.group(2))
                if (
                    maj == 3
                    and minor < 11
                    and "<" not in runtime_version
                    and ">=" not in runtime_version
                ) or (maj == 3 and minor >= 14):
                    warnings_list.append(
                        {
                            "code": "runtime_version_mismatch",
                            "message": f"Repository targets Python {runtime_version}; hosted catalog supports 3.11–3.13.",
                            "fix_suggestion": "Verify compatibility with Python 3.11–3.13.",
                            "evidence": [runtime_version],
                        }
                    )
        elif language in ("typescript", "javascript"):
            m_nd = re.search(r"(\d+)", runtime_version)
            if m_nd and int(m_nd.group(1)) < 18 and ">=" not in runtime_version:
                warnings_list.append(
                    {
                        "code": "runtime_version_mismatch",
                        "message": f"Repository targets Node {runtime_version}; hosted catalog supports Node 20/22.",
                        "fix_suggestion": "Verify compatibility with Node 20 or 22.",
                        "evidence": [runtime_version],
                    }
                )

    all_eps: list[str] = []
    seen_ep_norm: set[str] = set()
    for ep in list(entrypoints) + list(candidate_entrypoints or [])[:12]:
        clean_ep = _strip_dot_slash(str(ep or ""))
        if clean_ep and clean_ep not in seen_ep_norm:
            seen_ep_norm.add(clean_ep)
            all_eps.append(clean_ep)

    target_res = target_dir.resolve()
    root_res = effective_root.resolve()
    ep_paths: list[tuple[Path, str]] = []
    ep_parent_dirs: set[Path] = set()
    for clean_ep in all_eps:
        if _is_excluded_rel(clean_ep, excluded, excluded_prefixes):
            continue
        cand = target_res / clean_ep
        if _is_confined_file(cand, target_res):
            ep_paths.append((cand, clean_ep))
            ep_parent_dirs.add(cand.parent.resolve())
        else:
            alt = root_res / clean_ep
            if _is_confined_file(alt, root_res):
                ep_paths.append((alt, clean_ep))
                ep_parent_dirs.add(alt.parent.resolve())

    py_sigs: list[dict[str, Any]] = []
    js_sigs: list[dict[str, Any]] = []
    primary_ep_rels = {
        _strip_dot_slash(str(ep))
        for ep in entrypoints
        if ep and _strip_dot_slash(str(ep))
    }
    for fpath, rel in ep_paths:
        if deadline is not None and time.monotonic() > deadline:
            break
        if fpath.suffix.lower() == ".py":
            s = _inspect_python_entrypoint(fpath, rel)
            s["near_ep"] = True
            s["is_ep"] = rel in primary_ep_rels
            py_sigs.append(s)
        elif fpath.suffix.lower() in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            s = _inspect_js_entrypoint(fpath, rel)
            s["near_ep"] = True
            s["is_ep"] = rel in primary_ep_rels
            js_sigs.append(s)

    seen_py_rels = {s["rel"] for s in py_sigs}
    seen_js_rels = {s["rel"] for s in js_sigs}
    ep_parent_rels = {posixpath.dirname(rel) for _, rel in ep_paths}
    ep_grandparent_rels = {posixpath.dirname(d) for d in ep_parent_rels if d}
    has_runnable_primary_py = any(
        s.get("is_ep")
        and (
            s["has_main"]
            or s["has_cli"]
            or s["top_level_exec"]
            or s["livekit_cli"]
            or s["http_kind"]
        )
        and posixpath.basename(s["rel"]).lower() not in NON_LAUNCHER_AGENT_BASENAMES
        and not _is_helper_or_aux_script(s["rel"])
        for s in py_sigs
    )
    extra_py_inspected = 0
    extra_js_inspected = 0
    for fpath, rel, is_primary in files:
        if deadline is not None and time.monotonic() > deadline:
            break
        if not is_primary:
            continue
        suf = fpath.suffix.lower()
        parts = rel.split("/")
        parts_low = [p.lower() for p in parts[:-1]]
        if any(
            p
            in (
                "test_targets",
                "tools",
                "probes",
                "scripts",
                "reference",
                "www",
                "website",
                "landing",
            )
            for p in parts_low
        ):
            continue
        depth = len(parts)
        rel_dir = posixpath.dirname(rel)
        base = parts[-1].lower()
        same_dir_as_ep = rel_dir in ep_parent_rels
        near = (
            same_dir_as_ep
            or rel_dir in ep_grandparent_rels
            or posixpath.dirname(rel_dir) in ep_parent_rels
        )
        if suf == ".py" and rel not in seen_py_rels and extra_py_inspected < 45:
            is_named_launcher = base in LAUNCHER_PY_BASENAMES and depth <= 4
            is_root_py = (
                depth == 1
                and base not in ("setup.py", "conftest.py")
                and not has_runnable_primary_py
            )
            if is_named_launcher or is_root_py:
                extra_py_inspected += 1
                sig = _inspect_python_entrypoint(fpath, rel)
                if (
                    sig["http_kind"] is not None
                    or sig["has_main"]
                    or sig["has_cli"]
                    or sig["top_level_exec"]
                    or sig["livekit_cli"]
                    or (base == "main.py" and (depth == 1 or same_dir_as_ep))
                ):
                    sig["near_ep"] = (
                        same_dir_as_ep
                        or depth == 1
                        or (near and base in LAUNCHER_PY_BASENAMES)
                    )
                    sig["same_dir_as_ep"] = same_dir_as_ep
                    sig["is_ep"] = False
                    py_sigs.append(sig)
                    seen_py_rels.add(rel)
        elif (
            suf in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
            and rel not in seen_js_rels
            and extra_js_inspected < 35
        ):
            is_named_js = base in LAUNCHER_JS_BASENAMES and depth <= 4
            if is_named_js and (
                near
                or depth <= 2
                or any(
                    p in ("server", "apps", "backend", "api", "cli", "src")
                    for p in parts_low
                )
            ):
                extra_js_inspected += 1
                sig = _inspect_js_entrypoint(fpath, rel)
                if (
                    sig["http_kind"] is not None
                    or sig["has_cli"]
                    or base
                    in (
                        "server.ts",
                        "server.js",
                        "main.ts",
                        "main.js",
                        "index.ts",
                        "index.tsx",
                        "index.js",
                    )
                ):
                    sig["near_ep"] = near or depth <= 2
                    sig["same_dir_as_ep"] = same_dir_as_ep
                    sig["is_ep"] = False
                    js_sigs.append(sig)
                    seen_js_rels.add(rel)

    mode = ""
    start_command = ""
    port: int | None = None
    confidence = "high"
    compose_ambiguous = False

    has_root_next_cfg = any(
        (target_dir / f"next.config.{ext}").is_file()
        for ext in ("js", "mjs", "ts", "cjs")
    )
    if (
        compose_info["root_compose"]
        and len(compose_info["build_services"]) >= 2
        and not (
            (target_dir / "langgraph.json").is_file()
            or has_root_next_cfg
            or (
                (target_dir / "package.json").is_file()
                and any(s.get("http_kind") == "next" for s in js_sigs)
            )
        )
    ):
        has_root_manifest = any(
            (target_dir / m).is_file()
            for m in ("pyproject.toml", "requirements.txt", "package.json")
        )
        has_root_single_app = any(
            (target_dir / f).is_file()
            for f in (
                "app.py",
                "main.py",
                "run.py",
                "server.py",
                "src/main.py",
                "src/server.ts",
                "src/index.ts",
                "app/web/web_server.py",
            )
        )
        has_backend_frontend = (
            (
                (target_dir / "backend").is_dir()
                or (target_dir / "apps").is_dir()
                or (target_dir / "agents").is_dir()
            )
            and (target_dir / "frontend").is_dir()
            and not has_root_single_app
        )
        if install_family == "docker" or not has_root_manifest or has_backend_frontend:
            mode = "compose"
            start_command = "docker compose up"
            port = compose_info["ports"][0] if compose_info["ports"] else None
            if (
                any(s.get("http_kind") is not None for s in py_sigs)
                and has_root_manifest
            ):
                compose_ambiguous = True

    if (
        not mode
        and special.get("langgraph")
        and framework in ("langgraph", "langchain")
    ):
        root_lg = [
            p
            for p in special["langgraph"]
            if p.parent.resolve() == target_res
            or (manifest_dir and p.parent.resolve() == manifest_dir.resolve())
            or len(_norm_rel(p, target_dir).split("/")) <= 2
        ]
        has_explicit_py_server = any(
            s["http_kind"] is not None
            and (s.get("is_ep") or s.get("near_ep") or len(Path(s["rel"]).parts) <= 2)
            for s in py_sigs
        )
        if root_lg and not has_explicit_py_server:
            lg_raw = _safe_read_text(root_lg[0], max_bytes=65_536)
            if lg_raw and '"graphs"' in lg_raw:
                mode = "http_server"
                start_command = "langgraph dev"
                port = 2024

    pkg_deps: dict[str, Any] = {}
    if not mode and language in ("typescript", "javascript"):
        pkg_scripts: dict[str, Any] = {}
        pkg_bin: Any = None
        pkg_exports: Any = None
        cand_pkgs: list[Path] = []
        seen_pkgs: set[Path] = set()

        def _add_pkg(p: Path, *, confine_root: Path = target_res) -> None:
            if not _is_confined_file(p, confine_root):
                return
            rp = p.resolve()
            if confine_root == target_res:
                rel_p = _norm_rel(rp, target_res)
                if _is_excluded_rel(rel_p, excluded, excluded_prefixes):
                    return
            if rp not in seen_pkgs:
                seen_pkgs.add(rp)
                cand_pkgs.append(p)

        root_pkg_path = target_res / "package.json"
        root_pkg_meta = (
            _read_package_json(root_pkg_path)
            if _is_confined_file(root_pkg_path, target_res)
            else {}
        )
        if root_pkg_meta.get("workspaces") or (
            isinstance(root_pkg_meta.get("scripts"), dict)
            and any(k in root_pkg_meta["scripts"] for k in ("dev", "start"))
        ):
            _add_pkg(root_pkg_path)
        for ep_dir in sorted(ep_parent_dirs, key=lambda x: str(x)):
            cur = ep_dir
            while _is_within(cur, target_res):
                if _is_confined_file(cur / "package.json", target_res):
                    _add_pkg(cur / "package.json")
                    break
                if cur == target_res:
                    break
                cur = cur.parent
        _add_pkg(root_pkg_path)
        if manifest_dir:
            _add_pkg(manifest_dir / "package.json", confine_root=root_res)
        for sub_glob in (
            "apps/*/package.json",
            "server/package.json",
            "backend/package.json",
            "packages/*-cli/package.json",
            "packages/*/package.json",
        ):
            if deadline is not None and time.monotonic() > deadline:
                break
            for sp in sorted(target_res.glob(sub_glob))[:12]:
                if sp.parent.name.lower().startswith("create-"):
                    continue
                _add_pkg(sp)

        sub_pkg_metas: list[tuple[Path, dict[str, Any]]] = []
        for cp in cand_pkgs:
            meta = _read_package_json(cp)
            if not meta:
                continue
            sub_pkg_metas.append((cp, meta))
            if not pkg_scripts and isinstance(meta.get("scripts"), dict):
                pkg_scripts = meta["scripts"]
            for sec in ("dependencies", "devDependencies"):
                if isinstance(meta.get(sec), dict):
                    pkg_deps.update(meta[sec])
            if pkg_bin is None and meta.get("bin"):
                pkg_bin = meta["bin"]
            if pkg_exports is None and meta.get("exports"):
                pkg_exports = meta["exports"]

        ranked_js = _rank_js_sigs(js_sigs)
        is_bundle_lib = (
            bool(
                pkg_exports
                or (pkg_meta.get("main") and not pkg_scripts and not pkg_bin)
            )
            and not any(s.get("http_kind") or s.get("has_cli") for s in js_sigs)
            and not pkg_scripts
        )
        if is_bundle_lib and ranked_js:
            mode = "library"
            start_command = f"{ranked_js[0]['rel']}:{ranked_js[0].get('exported_symbol') or 'default'}"
            confidence = "medium"
        else:
            root_is_ws = (
                bool(root_pkg_meta.get("workspaces"))
                or (target_dir / "pnpm-workspace.yaml").is_file()
                or (target_dir / "turbo.json").is_file()
            )
            js_res = _js_script_to_start(
                pkg_scripts,
                install_family,
                pkg_deps,
                js_sigs,
                framework,
                pkg_bin,
                is_workspace_root=root_is_ws,
            )
            is_generic_js = js_res is not None and bool(
                re.fullmatch(
                    r"(?:npm|pnpm|bun|yarn)(?:\s+run)?\s+(?:dev|start|serve)", js_res[1]
                )
            )
            if js_res is None or is_generic_js:
                root_is_web = js_res is not None and js_res[0] == "http_server"
                root_has_dev_or_start = bool(
                    pkg_scripts.get("dev") or pkg_scripts.get("start")
                )
                ep_sub_pkg_metas: list[tuple[Path, dict[str, Any]]] = []
                for cp, meta in sub_pkg_metas:
                    if cp.parent.resolve() == target_res:
                        continue
                    cp_rel = _norm_rel(cp, target_dir).lower()
                    cp_parts = cp_rel.split("/")[:-1]
                    is_side_sub = any(
                        p
                        in (
                            "mcp",
                            "tools",
                            "eval",
                            "evals",
                            "example",
                            "examples",
                            "www",
                            "website",
                            "docs",
                        )
                        or "mcp" in p
                        for p in cp_parts
                    )
                    if is_side_sub:
                        cp_parent_res = cp.parent.resolve()
                        if any(_is_within(ed, cp_parent_res) for ed in ep_parent_dirs):
                            ep_sub_pkg_metas.append((cp, meta))
                        continue
                    s_scripts = (
                        meta.get("scripts")
                        if isinstance(meta.get("scripts"), dict)
                        else {}
                    )
                    s_deps: dict[str, Any] = {}
                    for sec in ("dependencies", "devDependencies"):
                        if isinstance(meta.get(sec), dict):
                            s_deps.update(meta[sec])
                    s_bin = (
                        None
                        if (root_is_web or root_has_dev_or_start)
                        else meta.get("bin")
                    )
                    sub_res = _js_script_to_start(
                        s_scripts, install_family, s_deps, js_sigs, framework, s_bin
                    )
                    if sub_res is not None and not re.fullmatch(
                        r"(?:npm|pnpm|bun|yarn)(?:\s+run)?\s+(?:dev|start|serve)",
                        sub_res[1],
                    ):
                        if root_is_web and sub_res[0] != "http_server":
                            continue
                        js_res = sub_res
                        break
                if (js_res is None or is_generic_js) and ep_sub_pkg_metas:
                    for cp, meta in ep_sub_pkg_metas:
                        s_scripts = (
                            meta.get("scripts")
                            if isinstance(meta.get("scripts"), dict)
                            else {}
                        )
                        s_deps = {}
                        for sec in ("dependencies", "devDependencies"):
                            if isinstance(meta.get(sec), dict):
                                s_deps.update(meta[sec])
                        s_bin = (
                            None
                            if (root_is_web or root_has_dev_or_start)
                            else meta.get("bin")
                        )
                        sub_res = _js_script_to_start(
                            s_scripts, install_family, s_deps, js_sigs, framework, s_bin
                        )
                        if sub_res is not None and not re.fullmatch(
                            r"(?:npm|pnpm|bun|yarn)(?:\s+run)?\s+(?:dev|start|serve)",
                            sub_res[1],
                        ):
                            if root_is_web and sub_res[0] != "http_server":
                                continue
                            js_res = sub_res
                            break
            if js_res is not None:
                mode, start_command, port = js_res
            elif any(s.get("http_kind") for s in ranked_js):
                first_http = next(s for s in ranked_js if s.get("http_kind"))
                mode = "http_server"
                port = first_http.get("port") or 3000
                if first_http["http_kind"] == "next":
                    start_command = "npx next dev"
                elif first_http["rel"].endswith((".ts", ".tsx")):
                    runner = _ts_runner_for_deps(install_family, pkg_deps)
                    start_command = f"{runner} {first_http['rel']}"
                else:
                    start_command = f"node {first_http['rel']}"
            elif ranked_js:
                first_js = ranked_js[0]
                if pkg_bin and isinstance(pkg_bin, dict):
                    mode = "cli"
                    start_command = next(iter(pkg_bin.keys()))
                else:
                    mode = "cli"
                    if first_js["rel"].endswith((".ts", ".tsx")):
                        runner = _ts_runner_for_deps(install_family, pkg_deps)
                        start_command = f"{runner} {first_js['rel']}"
                    else:
                        start_command = f"node {first_js['rel']}"
                    if first_js.get("livekit_cli"):
                        start_command += " dev"

    if not mode and language == "python":
        ranked_py = _rank_py_sigs(py_sigs)
        tool_sec_py = (
            pyproject_meta.get("tool")
            if isinstance(pyproject_meta.get("tool"), dict)
            else {}
        )
        proj_scripts_py = (
            (pyproject_meta.get("project") or {}).get("scripts")
            or (tool_sec_py.get("poetry") or {}).get("scripts")
            or {}
        )
        root_runnable_cli_py = [
            s
            for s in ranked_py
            if not _is_helper_or_aux_script(s["rel"])
            and "/" not in s["rel"]
            and (s["has_main"] or s["has_cli"] or s["top_level_exec"])
            and s["http_kind"] is None
            and posixpath.basename(s["rel"]).lower()
            in ("main.py", "run.py", "cli.py", "chat.py", "bot.py", "agent.py")
        ]
        ep_http_sigs = [
            s
            for s in ranked_py
            if s["http_kind"] is not None
            and not _is_helper_or_aux_script(s["rel"])
            and (
                s.get("is_ep")
                or (
                    s.get("same_dir_as_ep")
                    and (
                        framework != "livekit"
                        or posixpath.basename(s["rel"]).lower()
                        in ("server.py", "api.py", "app.py")
                    )
                )
                or (
                    framework == "pipecat"
                    and "/" not in s["rel"]
                    and posixpath.basename(s["rel"]).lower()
                    in ("server.py", "app.py", "api.py")
                )
            )
        ]
        any_http_sigs = [
            s
            for s in ranked_py
            if s["http_kind"] is not None
            and not _is_helper_or_aux_script(s["rel"])
            and not (
                s["rel"].startswith(("packages/", "cloud/"))
                and not s.get("is_ep")
                and (bool(proj_scripts_py) or bool(root_runnable_cli_py))
            )
            and (
                not has_runnable_primary_py
                or s.get("is_ep")
                or s.get("same_dir_as_ep")
                or posixpath.basename(s["rel"]).lower()
                in (
                    "server.py",
                    "api.py",
                    "main.py",
                    "backend_app.py",
                    "streamlit.py",
                    "streamlit_app.py",
                )
            )
        ]
        for starget in proj_scripts_py.values():
            mod_target = str(starget).split(":", 1)[0]
            for s in ranked_py:
                if (
                    _py_module_path(s["rel"]).removeprefix("src.").endswith(mod_target)
                    and s.get("http_kind") is not None
                ):
                    if s not in ep_http_sigs:
                        ep_http_sigs.append(s)
                    break

        if (
            framework == "livekit"
            and any(s.get("livekit_cli") for s in ranked_py)
            and not ep_http_sigs
        ):
            lk_cands = [s for s in ranked_py if s.get("livekit_cli")]
            non_helper_lk = [
                s for s in lk_cands if not _is_helper_or_aux_script(s["rel"])
            ]
            lk_sig = non_helper_lk[0] if non_helper_lk else lk_cands[0]
            mode = "cli"
            start_command = f"{_python_cli_cmd(lk_sig, target_dir, effective_root, install_family)} dev"
        elif ep_http_sigs or (
            any_http_sigs and framework not in ("livekit", "pipecat")
        ):
            hsig = ep_http_sigs[0] if ep_http_sigs else any_http_sigs[0]
            mode = "http_server"
            port = hsig.get("port") or 8000
            kind = hsig["http_kind"]
            if kind == "streamlit":
                start_command = f"streamlit run {hsig['rel']}"
            elif kind == "chainlit":
                start_command = f"chainlit run {hsig['rel']}"
            elif kind == "gradio":
                start_command = f"python {hsig['rel']}"
            elif kind == "fastapi":
                if hsig.get("asgi_var") and ":" in str(hsig["asgi_var"]):
                    start_command = (
                        f"uvicorn {hsig['asgi_var']} --host 0.0.0.0 --port {port}"
                    )
                elif hsig.get("asgi_var"):
                    mod = _py_module_path(hsig["rel"])
                    start_command = (
                        f"uvicorn {mod}:{hsig['asgi_var']} --host 0.0.0.0 --port {port}"
                    )
                else:
                    mod = _py_module_path(hsig["rel"])
                    start_command = f"uvicorn {mod}:app --host 0.0.0.0 --port {port}"
            elif kind == "flask":
                start_command = (
                    f"python {hsig['rel']}"
                    if hsig.get("has_main")
                    else f"flask --app {_py_module_path(hsig['rel'])} run"
                )
            else:
                start_command = f"python {hsig['rel']}"
        elif (target_dir / "manage.py").is_file():
            mode = "http_server"
            start_command = "python manage.py runserver 0.0.0.0:8000"
            port = 8000
        elif (
            framework == "google_adk"
            and any(s.get("has_root_agent") for s in ranked_py)
            and not any(s.get("has_main") and s.get("is_ep") for s in ranked_py)
        ):
            mode = "http_server"
            start_command = "adk web"
            port = 8000
        elif "web" in procfile:
            mode = "http_server"
            start_command = procfile["web"]
            port = 8000
        elif dockerfile_info.get("cmd") and any(
            r in str(dockerfile_info["cmd"]).lower()
            for r in (
                "uvicorn",
                "gunicorn",
                "fastapi",
                "streamlit",
                "chainlit",
                "langgraph",
                "flask",
            )
        ):
            mode = "http_server"
            start_command = str(dockerfile_info["cmd"])
            port = dockerfile_info["ports"][0] if dockerfile_info["ports"] else 8000
        elif framework == "crewai":
            tool_sec = (
                pyproject_meta.get("tool")
                if isinstance(pyproject_meta.get("tool"), dict)
                else {}
            )
            proj_scripts = (
                (pyproject_meta.get("project") or {}).get("scripts")
                or (tool_sec.get("poetry") or {}).get("scripts")
                or {}
            )
            main_sig = next(
                (
                    s
                    for s in ranked_py
                    if s.get("has_main") and Path(s["rel"]).name.lower() == "main.py"
                ),
                None,
            )
            if main_sig:
                mode = "cli"
                start_command = _python_cli_cmd(
                    main_sig, target_dir, effective_root, install_family
                )
            elif (
                "run_crew" in proj_scripts
                or "crewai" in tool_sec
                or any(str(v).endswith(":run") for v in proj_scripts.values())
            ):
                mode = "cli"
                start_command = "crewai run"
            elif any(Path(s["rel"]).name.lower() == "main.py" for s in ranked_py):
                m_any = next(
                    s for s in ranked_py if Path(s["rel"]).name.lower() == "main.py"
                )
                mode = "cli"
                start_command = _python_cli_cmd(
                    m_any, target_dir, effective_root, install_family
                )
            elif ranked_py:
                mode = "cli"
                start_command = _python_cli_cmd(
                    ranked_py[0], target_dir, effective_root, install_family
                )
        elif framework == "livekit" and ranked_py:
            mode = "cli"
            start_command = f"{_python_cli_cmd(ranked_py[0], target_dir, effective_root, install_family)} dev"

        if not mode and ranked_py:
            tool_sec = (
                pyproject_meta.get("tool")
                if isinstance(pyproject_meta.get("tool"), dict)
                else {}
            )
            proj_scripts = (
                (pyproject_meta.get("project") or {}).get("scripts")
                or (tool_sec.get("poetry") or {}).get("scripts")
                or {}
            )
            runnable = [
                s
                for s in ranked_py
                if s["has_main"]
                or s["has_cli"]
                or s["top_level_exec"]
                or s["livekit_cli"]
            ]
            non_helper_runnable = [
                s for s in runnable if not _is_helper_or_aux_script(s["rel"])
            ]
            only_helper_runnable = (
                bool(runnable)
                and not non_helper_runnable
                and any(
                    not _is_helper_or_aux_script(s["rel"])
                    and s.get("exported_symbol") is not None
                    for s in ranked_py
                )
            )
            root_runnable = [
                s
                for s in non_helper_runnable
                if "/" not in s["rel"]
                and posixpath.basename(s["rel"]).lower()
                in (
                    "main.py",
                    "app.py",
                    "run.py",
                    "cli.py",
                    "server.py",
                    "chat.py",
                    "bot.py",
                    "agent.py",
                )
            ]
            matched_script = None
            for sname, starget in proj_scripts.items():
                mod_target = str(starget).split(":", 1)[0]
                if any(
                    _py_module_path(s["rel"]).removeprefix("src.").endswith(mod_target)
                    for s in ranked_py
                ):
                    matched_script = sname
                    break
            if root_runnable:
                chosen = root_runnable[0]
                mode = "cli"
                start_command = _python_cli_cmd(
                    chosen, target_dir, effective_root, install_family
                )
                if chosen.get("livekit_cli"):
                    start_command += " dev"
            elif matched_script and (
                not non_helper_runnable
                or posixpath.basename(non_helper_runnable[0]["rel"]).lower() == "cli.py"
            ):
                mode = "cli"
                start_command = (
                    f"uv run {matched_script}"
                    if install_family == "uv"
                    else matched_script
                )
            elif non_helper_runnable:
                chosen = non_helper_runnable[0]
                mode = "cli"
                start_command = _python_cli_cmd(
                    chosen, target_dir, effective_root, install_family
                )
                if chosen.get("livekit_cli"):
                    start_command += " dev"
            elif proj_scripts:
                first_script = next(iter(proj_scripts.keys()))
                mode = "cli"
                start_command = (
                    f"uv run {first_script}" if install_family == "uv" else first_script
                )
            elif only_helper_runnable:
                first_lib = next(
                    s for s in ranked_py if not _is_helper_or_aux_script(s["rel"])
                )
                mode = "library"
                start_command = f"{_py_module_path(first_lib['rel'])}:{first_lib['exported_symbol'] or 'agent'}"
                confidence = "medium"
            elif runnable:
                chosen = runnable[0]
                mode = "cli"
                start_command = _python_cli_cmd(
                    chosen, target_dir, effective_root, install_family
                )
                if chosen.get("livekit_cli"):
                    start_command += " dev"
            else:
                first_py = ranked_py[0]
                is_lib_layout = (
                    (target_dir / "custom_components").is_dir()
                    or first_py["rel"].endswith("/__init__.py")
                    or (
                        not any(
                            s["has_main"] or s["has_cli"] or s["top_level_exec"]
                            for s in ranked_py
                        )
                        and first_py.get("exported_symbol") is not None
                        and not first_py["rel"].endswith(
                            ("main.py", "app.py", "run.py", "cli.py", "bot.py")
                        )
                        and install_family == "none"
                    )
                )
                if is_lib_layout:
                    mode = "library"
                    start_command = f"{_py_module_path(first_py['rel'])}:{first_py['exported_symbol'] or 'agent'}"
                    confidence = "medium"
                else:
                    mode = "cli"
                    start_command = _python_cli_cmd(
                        first_py, target_dir, effective_root, install_family
                    )
                    confidence = "medium"

    if not mode and "web" in procfile:
        mode = "http_server"
        start_command = procfile["web"]
        port = 8000
    elif not mode and "worker" in procfile:
        mode = "cli"
        start_command = procfile["worker"]

    if not mode and dockerfile_info.get("cmd"):
        dcmd = str(dockerfile_info["cmd"])
        dlow = dcmd.lower()
        if any(r in dlow for r in SPECIFIC_WEB_RUNNERS) or dockerfile_info.get("ports"):
            mode = "http_server"
            port = dockerfile_info["ports"][0] if dockerfile_info["ports"] else 8000
        else:
            mode = "cli"
        start_command = dcmd

    if not mode and has_compose:
        mode = "compose"
        start_command = "docker compose up"
        port = compose_info["ports"][0] if compose_info["ports"] else None

    if not mode:
        if entrypoints:
            ep0 = entrypoints[0]
            if ep0.endswith(".py"):
                mode = "cli"
                start_command = f"python {ep0}"
            elif ep0.endswith((".ts", ".tsx")):
                mode = "cli"
                start_command = f"{_ts_runner_for_deps(install_family, pkg_deps)} {ep0}"
            elif ep0.endswith((".js", ".mjs", ".cjs")):
                mode = "cli"
                start_command = f"node {ep0}"
            else:
                mode = "cli"
                start_command = ep0
            confidence = "low"
        else:
            mode = "library"
            start_command = ""
            confidence = "low"

    if mode == "library":
        warnings_list.append(
            {
                "code": "library_mode",
                "message": "Agent appears to be an exported library without a standalone HTTP server or CLI runner.",
                "fix_suggestion": "Confirm the exported callable or add a start command.",
                "evidence": [start_command] if start_command else [],
            }
        )

    cmd_tokens = start_command.split()
    cmd_target = cmd_tokens[-1] if cmd_tokens else ""
    cmd_target_base = Path(cmd_target).name.lower() if cmd_target else ""
    has_other_launcher = (
        any(Path(s["rel"]).name.lower() in LAUNCHER_PY_BASENAMES for s in py_sigs)
        or any(Path(s["rel"]).name.lower() in LAUNCHER_JS_BASENAMES for s in js_sigs)
        or (compose_info["root_compose"] and len(compose_info["build_services"]) >= 2)
    )
    http_kinds_present = {s["http_kind"] for s in py_sigs if s.get("http_kind")}
    has_competing_modes = (
        "streamlit" in http_kinds_present and "fastapi" in http_kinds_present
    ) or (
        mode == "http_server"
        and start_command == "adk web"
        and bool(http_kinds_present)
    )
    proj_scripts_any = bool(
        (pyproject_meta.get("project") or {}).get("scripts")
        or ((pyproject_meta.get("tool") or {}).get("poetry") or {}).get("scripts")
    )
    in_examples_with_root_scripts = (
        "examples/" in start_command or "example/" in start_command
    ) and (proj_scripts_any or bool(pkg_meta.get("bin")))
    if (
        compose_ambiguous
        or (cmd_target_base in NON_LAUNCHER_AGENT_BASENAMES and has_other_launcher)
        or bool(
            re.fullmatch(
                r"(?:npm|pnpm|bun|yarn)(?:\s+run)?\s+(?:dev|start|serve)", start_command
            )
        )
        or (
            mode != "compose"
            and compose_info["root_compose"]
            and len(compose_info["build_services"]) >= 2
            and not has_root_next_cfg
        )
        or has_competing_modes
        or in_examples_with_root_scripts
    ):
        confidence = "low"
    elif install_family == "none" and confidence == "high":
        confidence = "medium"

    if isinstance(override, dict):
        if isinstance(override.get("run_mode"), str) and override["run_mode"] in (
            "http_server",
            "cli",
            "library",
            "compose",
            "none",
        ):
            mode = override["run_mode"]
            confidence = "high"
        elif isinstance(override.get("mode"), str) and override["mode"] in (
            "http_server",
            "cli",
            "library",
            "compose",
            "none",
        ):
            mode = override["mode"]
            confidence = "high"
        if (
            isinstance(override.get("install_command"), str)
            and override["install_command"].strip()
        ):
            install_command = override["install_command"].strip()
        if (
            isinstance(override.get("install_family"), str)
            and override["install_family"].strip()
        ):
            install_family = override["install_family"].strip().lower()
        if (
            isinstance(override.get("start_command"), str)
            and override["start_command"].strip()
        ):
            start_command = override["start_command"].strip()
            confidence = "high"
        if isinstance(override.get("port"), int) and not isinstance(
            override.get("port"), bool
        ):
            port = override["port"]
        if isinstance(override.get("language"), str) and override["language"].strip():
            language = override["language"].strip().lower()
        if (
            isinstance(override.get("runtime_version"), str)
            and override["runtime_version"].strip()
        ):
            runtime_version = override["runtime_version"].strip()

    start_command = _rewrite_node_ts_command(start_command, install_family, pkg_deps)

    return {
        "mode": mode,
        "install_command": install_command,
        "install_family": install_family,
        "start_command": start_command,
        "language": language,
        "runtime_version": runtime_version,
        "port": port,
        "has_dockerfile": has_dockerfile,
        "has_compose": has_compose,
        "runtime_supported": runtime_supported,
        "runtime_warnings": warnings_list,
        "runtime_blocks": blocks,
        "confidence": confidence,
    }


def _apply_env_override(target: Path, env_vars: dict[str, Any]) -> None:
    override, _ = _read_futureagi_override(target)
    if isinstance(override, dict) and isinstance(override.get("env_vars"), dict):
        ov_env = override["env_vars"]
        if isinstance(ov_env.get("required"), list):
            env_vars["required"] = sorted(
                {c for x in ov_env["required"] if (c := _clean_env_name(str(x)))}
            )
        if isinstance(ov_env.get("optional"), list):
            env_vars["optional"] = sorted(
                {c for x in ov_env["optional"] if (c := _clean_env_name(str(x)))}
            )
        req_set = set(env_vars["required"])
        env_vars["optional"] = sorted(
            {k for k in env_vars["optional"] if k not in req_set}
        )
        if isinstance(ov_env.get("either_or_groups"), list):
            env_vars["either_or_groups"] = [
                sorted({c for x in g if (c := _clean_env_name(str(x)))})
                for g in ov_env["either_or_groups"]
                if isinstance(g, list)
            ]
        grp_union = {k for g in env_vars["either_or_groups"] for k in g}
        env_vars["all_names"] = sorted(
            set(env_vars["required"]) | grp_union | set(env_vars["optional"])
        )[:MAX_ENV_NAMES]
        env_vars["confidence"] = "high"


def _analyze_env_core(
    target: Path,
    effective_root: Path,
    entrypoints: list[str],
    norm_fw: str,
    *,
    existing_env: dict[str, Any] | None = None,
    exclude_subfolders: Iterable[str] = (),
    budget_seconds: float = SCAN_BUDGET_SECONDS,
) -> tuple[dict[str, Any], list[tuple[Path, str, bool]], dict[str, list[Path]]]:
    ep_rel_set = {
        _strip_dot_slash(ep)
        for ep in (entrypoints or [])
        if ep and _strip_dot_slash(ep)
    }
    budget = max(0.05, float(budget_seconds))
    deadline = time.monotonic() + budget
    files, special, sibling_roots = _collect_scan_files(
        target,
        entrypoints or [],
        effective_root,
        deadline=deadline,
        exclude_subfolders=exclude_subfolders,
    )
    sibling_prefixes = tuple(s + "/" for s in sibling_roots)

    collector = EnvCollector()
    ordered_files = sorted(
        files,
        key=lambda item: 0 if item[1] in ep_rel_set else (1 if item[2] else 2),
    )
    for fpath, rel, is_primary in ordered_files:
        is_ep = rel in ep_rel_set
        if not is_ep and time.monotonic() > deadline:
            break
        suf = fpath.suffix.lower()
        if suf == ".py":
            txt = _safe_read_text(fpath, max_bytes=MAX_FILE_BYTES if is_ep else 262_144)
            if txt is not None:
                _extract_python_env_ast(txt, rel, is_primary, is_ep, collector)
        elif suf in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            txt = _safe_read_text(fpath, max_bytes=MAX_FILE_BYTES if is_ep else 262_144)
            if txt is not None:
                _extract_ts_env_ast(txt, suf, rel, is_primary, is_ep, collector)
        elif suf in (".yml", ".yaml"):
            _extract_yaml_config_env(fpath, rel, is_primary, collector)

    target_str = str(target)
    target_pref = target_str.rstrip("/") + "/"
    root_str = str(effective_root)
    root_pref = root_str.rstrip("/") + "/"

    def _fast_rel(p: Path, base_s: str, base_p: str) -> str:
        ps = str(p)
        if ps.startswith(base_p):
            return ps[len(base_p) :].replace("\\", "/")
        return _norm_rel(p, target if base_s == target_str else effective_root)

    def _is_primary_special(rel_path: str) -> bool:
        rel_dir = posixpath.dirname(rel_path)
        if sibling_roots and (
            rel_dir in sibling_roots or rel_dir.startswith(sibling_prefixes)
        ):
            return False
        return not any(
            p.lower() in NON_PRIMARY_INFRA_DIRS for p in rel_path.split("/")[:-1]
        )

    for tmpl in special.get("env_templates") or []:
        rel_t = _fast_rel(tmpl, target_str, target_pref)
        _extract_env_template(tmpl, rel_t, _is_primary_special(rel_t), collector)
    for tmpl in special.get("ancestor_env_templates") or []:
        _extract_env_template(
            tmpl, _fast_rel(tmpl, root_str, root_pref), False, collector
        )
    for cf in special.get("compose") or []:
        rel_c = _fast_rel(cf, target_str, target_pref)
        _extract_compose_env(cf, rel_c, _is_primary_special(rel_c), collector)
    for df in special.get("dockerfiles") or []:
        _extract_dockerfile_env(
            df, _fast_rel(df, target_str, target_pref), True, collector
        )
    for rm in special.get("readmes") or []:
        _extract_readme_env(rm, _fast_rel(rm, target_str, target_pref), collector)
    _merge_existing_env(existing_env, collector)

    env_vars = _reconcile_env_vars(collector, norm_fw, True)
    _apply_env_override(target, env_vars)
    return env_vars, files, special


def analyze_env_vars(
    target_dir: Path,
    entrypoints: list[str],
    framework: str = "unknown",
    *,
    repo_root: Path | None = None,
    existing_env: dict[str, Any] | None = None,
    exclude_subfolders: Iterable[str] = (),
    budget_seconds: float = SCAN_BUDGET_SECONDS,
) -> dict[str, Any]:
    target = Path(target_dir).expanduser().resolve()
    effective_root = (
        Path(repo_root).expanduser().resolve() if repo_root is not None else target
    )
    if not _is_within(target, effective_root):
        effective_root = target

    norm_fw = (framework or "none").strip().lower()
    has_agent = bool(entrypoints) or (norm_fw not in ("", "none", "unknown"))
    if not has_agent:
        return _reconcile_env_vars(EnvCollector(), norm_fw, False)

    env_vars, _, _ = _analyze_env_core(
        target,
        effective_root,
        entrypoints or [],
        norm_fw,
        existing_env=existing_env,
        exclude_subfolders=exclude_subfolders,
        budget_seconds=budget_seconds,
    )
    return env_vars


def analyze_env_and_runtime(
    target_dir: Path,
    entrypoints: list[str],
    framework: str,
    *,
    repo_root: Path | None = None,
    existing_env: dict | None = None,
    candidate_entrypoints: list[str] | None = None,
    exclude_subfolders: Iterable[str] = (),
    budget_seconds: float = SCAN_BUDGET_SECONDS,
) -> dict:
    target = Path(target_dir).expanduser().resolve()
    effective_root = (
        Path(repo_root).expanduser().resolve() if repo_root is not None else target
    )
    if not _is_within(target, effective_root):
        effective_root = target

    norm_fw = (framework or "none").strip().lower()
    has_agent = bool(entrypoints) or (norm_fw not in ("", "none", "unknown"))

    if not has_agent:
        files, special = _collect_minimal_no_agent(target)
        env_vars = _reconcile_env_vars(EnvCollector(), norm_fw, False)
        run_mode = _analyze_runtime(
            target,
            [],
            norm_fw,
            effective_root,
            files,
            special,
            False,
            candidate_entrypoints=None,
            exclude_subfolders=exclude_subfolders,
            deadline=time.monotonic() + max(0.05, float(budget_seconds)),
        )
        return {
            "env_vars": env_vars,
            "run_mode": run_mode,
        }

    deadline = time.monotonic() + max(0.05, float(budget_seconds))
    env_vars, files, special = _analyze_env_core(
        target,
        effective_root,
        entrypoints or [],
        norm_fw,
        existing_env=existing_env,
        exclude_subfolders=exclude_subfolders,
        budget_seconds=budget_seconds,
    )
    run_mode = _analyze_runtime(
        target,
        entrypoints or [],
        norm_fw,
        effective_root,
        files,
        special,
        has_agent,
        candidate_entrypoints=candidate_entrypoints,
        exclude_subfolders=exclude_subfolders,
        deadline=deadline,
    )

    return {
        "env_vars": env_vars,
        "run_mode": run_mode,
    }


_RECONCILE_READ_STRENGTH: dict[str, int] = {
    "optional": 1,
    "unclear": 2,
    "required": 3,
}


def _clean_reconciled_names(raw: Iterable[Any]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or not ENV_VAR_RE.match(name) or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return tuple(out)


def reconcile_env_tiers(
    walk_env_reads: Iterable[tuple[str, str, str, int]],
    er_env_vars: dict[str, Any] | None,
    *,
    fallback_entry: str = "",
    existing_env_names: Iterable[str] = (),
    existing_choices: Iterable[tuple[str, ...]] = (),
) -> dict[str, Any]:
    raw_reads = tuple(walk_env_reads)
    reads_map: dict[str, tuple[str, str, str, int]] = {}
    for name, kind, src_p, line in raw_reads:
        prev = reads_map.get(name)
        if prev is None or (
            _RECONCILE_READ_STRENGTH.get(kind, 0),
            1 if line > 0 else 0,
        ) > (
            _RECONCILE_READ_STRENGTH.get(prev[1], 0),
            1 if prev[3] > 0 else 0,
        ):
            reads_map[name] = (name, kind, src_p, line)

    walk_required = {name for name, kind, _, _ in raw_reads if kind == "required"}
    walk_optional_code = {
        name
        for name, kind, _, line in raw_reads
        if kind == "optional" and line > 0 and name not in walk_required
    }

    er_req: tuple[str, ...] = ()
    er_opt: tuple[str, ...] = ()
    clean_groups: list[tuple[str, ...]] = []
    if isinstance(er_env_vars, dict):
        er_req = _clean_reconciled_names(er_env_vars.get("required") or ())
        er_opt = _clean_reconciled_names(er_env_vars.get("optional") or ())
        for grp in er_env_vars.get("either_or_groups") or ():
            cg = _clean_reconciled_names(grp)[:20]
            if len(cg) >= 2:
                clean_groups.append(cg)
    er_choice_names = tuple(dict.fromkeys(k for g in clean_groups for k in g))

    er_req_set = set(er_req)
    er_choice_set = set(er_choice_names)

    for name in list(reads_map):
        rec_name, kind, src_p, line = reads_map[name]
        if kind != "required":
            continue
        if name in er_choice_set and name not in er_req_set:
            reads_map[name] = (rec_name, "optional", src_p, line)
            continue
        if name not in er_req_set and (
            name in ENV_NOISE_VARS
            or any(name.startswith(pref) for pref in ENV_NOISE_PREFIXES)
            or _is_observability_var(name)
        ):
            reads_map[name] = (rec_name, "optional", src_p, line)

    for name in er_req:
        if name in walk_optional_code:
            continue
        prev = reads_map.get(name)
        if prev is not None:
            reads_map[name] = (
                name,
                "required",
                prev[2] or fallback_entry,
                prev[3] if prev[3] > 0 else 1,
            )
        else:
            reads_map[name] = (name, "required", fallback_entry, 1)

    for name in er_choice_names:
        if name not in reads_map:
            reads_map[name] = (name, "optional", fallback_entry, 1)

    for name in er_opt:
        if name not in reads_map:
            reads_map[name] = (name, "optional", fallback_entry, 0)

    merged_reads = tuple(reads_map.values())
    merged_env_names = tuple(
        dict.fromkeys(
            [*existing_env_names, *reads_map.keys(), *er_req, *er_choice_names, *er_opt]
        )
    )
    merged_choices = tuple(dict.fromkeys([*existing_choices, *clean_groups]))
    required = sorted(name for name, kind, _, _ in merged_reads if kind == "required")
    req_set = set(required)
    optional = sorted(
        {
            *(name for name, kind, _, _ in merged_reads if kind != "required"),
            *er_opt,
            *er_choice_names,
        }
        - req_set
    )
    all_names = sorted(set(required) | set(optional))
    evidence = (
        dict(er_env_vars.get("evidence") or {}) if isinstance(er_env_vars, dict) else {}
    )
    confidence = (
        str(er_env_vars.get("confidence") or "medium")
        if isinstance(er_env_vars, dict)
        else "medium"
    )
    return {
        "required": required,
        "optional": optional,
        "either_or_groups": [list(g) for g in merged_choices],
        "all_names": all_names,
        "evidence": evidence,
        "confidence": confidence,
        "env_reads": merged_reads,
        "env_names": merged_env_names,
        "choices": merged_choices,
    }


__all__ = [
    "HOSTED_RUNTIME_CATALOG",
    "MAX_ENV_NAMES",
    "analyze_env_and_runtime",
    "analyze_env_vars",
    "reconcile_env_tiers",
]
