"use strict";
/*
 * Startup hook that marks a Node process's own OTLP trace exports to our collector.
 *
 * The Node counterpart of `simulation_mark_bootstrap.py`, with the same contract. The sandbox
 * copies this file into the world directory and names it in NODE_OPTIONS (`--require`), so it
 * runs inside the CUSTOMER's Node process before their code. It uses Node's own modules only.
 *
 * Node has no SDK constructor every exporter goes through, so this hook works on the request
 * instead: it wraps `fetch` and `http.request`/`https.request`, and acts only on a POST to the
 * collector (the scheme, host and port of `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) on one of its two
 * trace routes: that endpoint's path (`<base>/v1/traces`), or `<base>/tracer/v1/traces`, where
 * traceAI's `register()` posts, since the platform sets `FI_BASE_URL` to the collector. The
 * collector's other routes are untouched. On such a request it
 *   - replaces only the Future AGI authentication headers with the agent's ingest key, and
 *   - when the body is OTLP JSON (gzip or not): merges our `OTEL_RESOURCE_ATTRIBUTES` pairs
 *     (`project_name` and `fi.simulation.*`) over every resource, and stamps
 *     `fi.simulator.call_execution_id` on every span that started while the sandbox's call
 *     file named that call.
 * A protobuf body is sent as it is, with our key: it is not decoded, so its spans carry no call.
 *
 * The call stamp follows the Python hook, which stamps a span when it starts. Spans here are
 * read when they are exported, which a batching exporter does after the call may have ended or
 * the next one begun, so the hook keeps the recent windows in which it saw the call file (see
 * `CallWindows`) and stamps a span with the call whose window holds its start time. A span that
 * started outside every window is never given a call: it keeps one the exporter named itself
 * only when that is a call the hook saw.
 *
 * Every other request is untouched. When `FI_SIMULATION_INSTRUMENT=traceai` and
 * `FI_SIMULATION_TRACES_ENDPOINT` are set, the hook runs in measurement mode instead: it
 * enables supported traceAI CommonJS SDK instrumentors on a private provider (leaving the
 * customer's own tracing and global OpenTelemetry provider untouched) and marks calls partial
 * on uncovered SDKs or uninstrumented model-host requests. Without `FI_SIMULATION_INSTRUMENT`,
 * nothing runs without the ingest key and collector endpoint. As in the Python hook, the ingest
 * key stays under its own names: the process's FI_* variables are never read, set or changed,
 * so an SDK that reads FI_API_KEY finds only the customer's own key, or none. A failure of this
 * hook never fails the request: the body goes out as the caller wrote it, except that a request
 * to our collector never carries the customer's key, and one fixed line goes to stderr.
 */

const { AsyncLocalStorage } = require("node:async_hooks");
const childProcess = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const nodeModule = require("node:module");
const nodeUrl = require("node:url");
const zlib = require("node:zlib");

const CALL_FILE = "FI_SIMULATION_CALL_FILE";
const CALL_KEY = "fi.simulator.call_execution_id";
const INGEST_API_KEY = "FI_SIMULATION_INGEST_API_KEY";
const INGEST_SECRET_KEY = "FI_SIMULATION_INGEST_SECRET_KEY";
const TRACES_ENDPOINT = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT";
const MEASURE = "FI_SIMULATION_INSTRUMENT";
const MEASURED_ENDPOINT = "FI_SIMULATION_TRACES_ENDPOINT";
const MODEL_HOSTS_ENV = "FI_SIMULATION_MODEL_HOSTS";
const STATE_KEY = "fi.simulation.instrumentation";
const PARTIAL = "partial";
const MEASURE_SCOPE = "alk_simulation_measure";
const AUTH_HEADERS = ["x-api-key", "x-secret-key"];
// An ingest key is printable ASCII.
const HEADER_VALUE = /^[\x20-\x7e]+$/;
const DEFAULT_PORTS = { "http:": 80, "https:": 443 };
const MARK_PREFIX = "fi.simulation.";
const ORIGIN_KEY = "fi.simulation.origin";
const PROJECT_KEY = "project_name";
const PATCHED = Symbol.for("alk.simulation_mark");
const MEASURE_PATCHED = Symbol.for("alk.simulation_measure");
// The call file is looked at this often, and on every export, so a window's edges are known to
// within this many milliseconds.
const POLL_MS = 100;
// A process runs one call at a time; this many recent windows outlast any export queue.
const WINDOWS_KEPT = 64;
const BATCH_DELAY_MS = 200;
const FLUSH_MS = 2000;
const WATCH_MS = 250;

const SDK_INSTRUMENTORS = {
  openai: ["@traceai/openai", ["OpenAIInstrumentation", "OpenAIInstrumentor"]],
  "@anthropic-ai/sdk": [
    "@traceai/anthropic",
    ["AnthropicInstrumentation", "AnthropicInstrumentor"],
  ],
};
const SDK_SCOPES = new Set([
  "@traceai/fi-instrumentation-openai",
  "@traceai/fi-instrumentation-anthropic",
  "@traceai/openai",
  "@traceai/anthropic",
]);
const UNSEEN_SDKS = new Set([
  "@google/generative-ai",
  "@google/genai",
  "@google-cloud/vertexai",
  "@aws-sdk/client-bedrock-runtime",
]);
const MODEL_HOSTS = new Set([
  "api.openai.com",
  "api.anthropic.com",
  "generativelanguage.googleapis.com",
  "api.mistral.ai",
  "api.cohere.ai",
  "api.cohere.com",
  "api.groq.com",
  "api.together.xyz",
  "api.fireworks.ai",
  "openrouter.ai",
  "api.deepseek.com",
  "api.x.ai",
  "api.perplexity.ai",
  "api.cerebras.ai",
  "api.replicate.com",
]);
const MODEL_HOST_SUFFIXES = [".openai.azure.com", "aiplatform.googleapis.com"];
const MEASURE_KEPT_KEYS = new Set([
  "llm.model_name",
  "llm.request.model",
  "gen_ai.request.model",
  "gen_ai.response.model",
  "gen_ai.provider.name",
  "gen_ai.system",
  "llm.system",
  "llm.vendor",
  "llm.provider",
  "fi.span.kind",
  "gen_ai.span.kind",
  "llm.request.type",
  "openinference.span.kind",
  "gen_ai.operation.name",
  "fi.normalization.profile",
  CALL_KEY,
  STATE_KEY,
]);
const MEASURE_KEPT_PREFIXES = [
  "gen_ai.usage.",
  "llm.token_count.",
  "llm.usage.",
  "gen_ai.cost.",
  "llm.cost.",
];
const HIDDEN_CONTENT = Object.freeze({
  hideInputs: true,
  hideOutputs: true,
  hideInputMessages: true,
  hideOutputMessages: true,
  hideInputImages: true,
  hideInputText: true,
  hideOutputText: true,
  hideEmbeddingVectors: true,
  hideErrorDetails: true,
});

let failedWritten = false;

function write(outcome) {
  try {
    if (outcome === "failed") {
      if (failedWritten) return;
      failedWritten = true;
    }
    process.stderr.write(`simulation mark hook: ${outcome}\n`);
  } catch (_) {
    // Nothing to report to.
  }
}

function unquote(value) {
  try {
    return decodeURIComponent(value);
  } catch (_) {
    return value;
  }
}

/** Our pairs of OTEL_RESOURCE_ATTRIBUTES, read as the Python hook reads them; none without the origin mark. */
function readPairs(raw) {
  if (!raw) return null;
  const pairs = new Map();
  for (const item of raw.split(",")) {
    const at = item.indexOf("=");
    if (at < 0) continue;
    const key = item.slice(0, at).trim();
    if (key === PROJECT_KEY || key.startsWith(MARK_PREFIX)) {
      pairs.set(key, unquote(item.slice(at + 1).trim()));
    }
  }
  return pairs.has(ORIGIN_KEY) ? pairs : null;
}

/** A path as the collector compares it: without its query or trailing slashes. */
function routeOf(path) {
  return String(path || "/").split("?")[0].replace(/\/+$/, "") || "/";
}

const OTLP_ROUTE = "/v1/traces";
const TRACEAI_ROUTE = "/tracer/v1/traces";

/**
 * The collector's two trace destinations, as `scheme//host:port/path`: the traces endpoint the
 * platform writes (`<base>/v1/traces`) and traceAI's route beside it (`<base>/tracer/v1/traces`).
 */
function destinations(endpoint) {
  if (!endpoint) return null;
  let url;
  try {
    url = new URL(endpoint);
  } catch (_) {
    return null;
  }
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, "");
  if (!host || !(url.protocol in DEFAULT_PORTS)) return null;
  const port = url.port ? Number(url.port) : DEFAULT_PORTS[url.protocol];
  const route = routeOf(url.pathname);
  const origin = `${url.protocol}//${host}:${port}`;
  const routes = [route];
  if (route.endsWith(OTLP_ROUTE)) routes.push(route.slice(0, -OTLP_ROUTE.length) + TRACEAI_ROUTE);
  return new Set(routes.map((one) => origin + one));
}

/**
 * The windows in which the hook saw the call file name each recent call. A window runs from the
 * file's write time (never before the last look that saw another state) to the last look that
 * saw the file. Between two looks the file may have changed any number of times, so a span that
 * started there is left unstamped rather than given a call it may not have started in.
 */
class CallWindows {
  constructor(path) {
    this.path = path;
    this.seen = null;
    // Just after the latest look: a file seen for the first time was put in place after it.
    this.changedAfter = 0n;
    this.windows = [];
  }

  observe() {
    const before = BigInt(Date.now()) * 1000000n;
    // One open file: its identity and its call are read from the same descriptor, so a call file
    // replaced between the two can never pair one call's identity with the next call's id.
    let fd = null;
    try {
      fd = fs.openSync(this.path, "r");
    } catch (_) {
      // Removed: the current call has ended.
    }
    try {
      this.look(fd, before);
    } finally {
      if (fd !== null) fs.closeSync(fd);
    }
  }

  look(fd, before) {
    let stat = null;
    if (fd !== null) {
      try {
        stat = fs.fstatSync(fd, { bigint: true });
      } catch (_) {
        return; // Look again on the next poll.
      }
    }
    const after = BigInt(Date.now() + 1) * 1000000n;
    const seen = stat === null ? null : `${stat.ino}:${stat.mtimeNs}`;
    const open = this.windows[this.windows.length - 1];
    const previousLook = this.changedAfter;
    if (seen === this.seen) {
      if (seen !== null && open && open.open) open.end = before;
      this.changedAfter = after;
      return;
    }
    let call = null;
    if (stat !== null) {
      try {
        call = (fs.readFileSync(fd, "utf8").split(/\r?\n/, 1)[0] || "").trim() || null;
      } catch (_) {
        return; // Read again on the next look.
      }
    }
    this.seen = seen;
    this.changedAfter = after;
    if (open) open.open = false;
    if (call === null) return;
    // The file was put in place after the previous look, which saw another state.
    const start = stat.mtimeNs > previousLook ? stat.mtimeNs : previousLook;
    this.windows.push({ call, start, end: before, open: true });
    if (this.windows.length > WINDOWS_KEPT) this.windows.shift();
  }

  at(startNs) {
    for (let i = this.windows.length - 1; i >= 0; i--) {
      const window = this.windows[i];
      if (window.start <= startNs && startNs <= window.end) return window.call;
    }
    return null;
  }

  /** Whether the hook saw the call file name this call. */
  saw(call) {
    return this.windows.some((window) => window.call === call);
  }
}

function stringAttribute(key, value) {
  return { key, value: { stringValue: value } };
}

/** Replace or add attributes by key, keeping the caller's others. */
function putAttributes(holder, entries) {
  const attributes = Array.isArray(holder.attributes) ? holder.attributes : [];
  const keys = new Set(entries.map(([key]) => key));
  holder.attributes = [
    ...attributes.filter((one) => !(one && keys.has(one.key))),
    ...entries.map(([key, value]) => stringAttribute(key, value)),
  ];
}

function callOf(attribute) {
  const value = attribute.value;
  return value && typeof value === "object" && typeof value.stringValue === "string" ? value.stringValue : null;
}

function nanos(value) {
  if (typeof value === "string" && /^\d+$/.test(value)) return BigInt(value);
  if (typeof value === "number" && Number.isFinite(value)) return BigInt(Math.trunc(value));
  return null;
}

/** OTLP JSON uses lowerCamelCase; the collector also reads the proto names. */
function field(object, camel, snake) {
  if (!object || typeof object !== "object") return [];
  const value = object[camel] ?? object[snake];
  return Array.isArray(value) ? value : [];
}

/** The body with our marks, or null to send it as it is. */
function markedJson(text, pairs, calls) {
  const request = JSON.parse(text);
  const resourceSpans = field(request, "resourceSpans", "resource_spans");
  if (!resourceSpans.length) return null;
  if (calls) calls.observe();
  for (const resourceSpan of resourceSpans) {
    if (!resourceSpan || typeof resourceSpan !== "object") continue;
    if (pairs) {
      if (!resourceSpan.resource || typeof resourceSpan.resource !== "object") {
        resourceSpan.resource = {};
      }
      putAttributes(resourceSpan.resource, [...pairs]);
    }
    for (const scopeSpan of field(resourceSpan, "scopeSpans", "scope_spans")) {
      for (const span of field(scopeSpan, "spans", "spans")) {
        if (!span || typeof span !== "object") continue;
        const start = nanos(span.startTimeUnixNano ?? span.start_time_unix_nano);
        const call = start === null || !calls ? null : calls.at(start);
        if (call) {
          putAttributes(span, [[CALL_KEY, call]]);
        } else if (Array.isArray(span.attributes)) {
          // A span no window holds keeps a call the exporter named itself only when the hook saw
          // that call: the tail of a call after the last look, never a call this process never ran.
          span.attributes = span.attributes.filter(
            (one) => !(one && one.key === CALL_KEY && !(calls && calls.saw(callOf(one)))),
          );
        }
      }
    }
  }
  return JSON.stringify(request);
}

function markedBody(body, contentType, contentEncoding, pairs, calls) {
  if (!/json/i.test(String(contentType || ""))) return null;
  const encoding = String(contentEncoding || "").trim().toLowerCase();
  if (encoding && encoding !== "identity" && encoding !== "gzip") return null;
  const raw = encoding === "gzip" ? zlib.gunzipSync(body) : body;
  const marked = markedJson(raw.toString("utf8"), pairs, calls);
  if (marked === null) return null;
  const out = Buffer.from(marked, "utf8");
  return encoding === "gzip" ? zlib.gzipSync(out) : out;
}

function normalHost(host) {
  return String(host || "").trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, "");
}

function isModelHost(host, extraHosts) {
  const name = normalHost(host);
  if (!name) return false;
  if (MODEL_HOSTS.has(name) || extraHosts.has(name)) return true;
  if (MODEL_HOST_SUFFIXES.some((suffix) => name.endsWith(suffix))) return true;
  return name.startsWith("bedrock-runtime.") && name.endsWith(".amazonaws.com");
}

function packageNameOf(request) {
  if (typeof request !== "string" || !request || request.startsWith(".") || request.startsWith("/")) {
    return null;
  }
  if (request.startsWith("node:")) return null;
  const parts = request.split("/");
  if (request.startsWith("@")) {
    return parts.length >= 2 ? `${parts[0]}/${parts[1]}` : null;
  }
  return parts[0] || null;
}

function readCurrentCall(path) {
  if (!path) return null;
  try {
    return (fs.readFileSync(path, "utf8").split(/\r?\n/, 1)[0] || "").trim() || null;
  } catch (_) {
    return null;
  }
}

function otlpAnyValue(value) {
  if (typeof value === "string") return { stringValue: value };
  if (typeof value === "boolean") return { boolValue: value };
  if (typeof value === "number" && Number.isFinite(value)) {
    return Number.isInteger(value) ? { intValue: String(value) } : { doubleValue: value };
  }
  return null;
}

function isKeptMeasureKey(key) {
  if (MEASURE_KEPT_KEYS.has(key)) return true;
  return MEASURE_KEPT_PREFIXES.some((prefix) => key.startsWith(prefix));
}

function sanitizeMeasureAttributes(attrs) {
  const out = [];
  if (!attrs || typeof attrs !== "object") return out;
  for (const [key, value] of Object.entries(attrs)) {
    if (!isKeptMeasureKey(key)) continue;
    const encoded = otlpAnyValue(value);
    if (encoded !== null) out.push({ key, value: encoded });
  }
  return out;
}

function nowUnixNanoString() {
  return String(BigInt(Date.now()) * 1000000n);
}

/**
 * Measure an untraced Node/TypeScript agent's model calls on a private TracerProvider:
 * turns on traceAI's JS instrumentors for supported SDKs, exports only model/tokens/timing/call_id
 * to FI_SIMULATION_TRACES_ENDPOINT, marks calls partial on unseen SDKs or raw model-host requests,
 * and leaves the process's own tracing untouched.
 */
function installMeasure(env) {
  const apiKey = env[INGEST_API_KEY];
  const secretKey = env[INGEST_SECRET_KEY];
  const pairs = readPairs(env.OTEL_RESOURCE_ATTRIBUTES);
  let endpointUrl;
  try {
    endpointUrl = new URL(env[MEASURED_ENDPOINT]);
  } catch (_) {
    write("failed");
    return;
  }
  if (
    !apiKey ||
    !secretKey ||
    !pairs ||
    !HEADER_VALUE.test(apiKey) ||
    !HEADER_VALUE.test(secretKey) ||
    !(endpointUrl.protocol in DEFAULT_PORTS) ||
    !endpointUrl.hostname
  ) {
    write("failed");
    return;
  }

  const callFile = env[CALL_FILE] || "";
  const extraModelHosts = new Set(
    String(env[MODEL_HOSTS_ENV] || "")
      .split(",")
      .map(normalHost)
      .filter(Boolean),
  );
  const exportHost = normalHost(endpointUrl.hostname);
  const exportPath = routeOf(endpointUrl.pathname);
  const resourceAttributes = [...pairs].map(([key, value]) => stringAttribute(key, value));

  // Capture raw http/https request functions before our wire check wraps them.
  const rawHttpRequest = http.request;
  const rawHttpsRequest = https.request;

  const state = {
    partial: false,
    watching: false,
  };
  const flaggedCalls = new Set();
  const attemptedSdks = new Set();
  const flaggedUnseenSdks = new Set();
  const sdkSpanDepth = new AsyncLocalStorage();
  const pendingByScope = new Map();
  const inFlight = new Set();
  let flushTimer = null;

  function enqueueSpan(scopeName, spanRecord) {
    let bucket = pendingByScope.get(scopeName);
    if (!bucket) {
      bucket = [];
      pendingByScope.set(scopeName, bucket);
    }
    bucket.push(spanRecord);
    if (!flushTimer) {
      flushTimer = setTimeout(() => {
        flushTimer = null;
        flush();
      }, BATCH_DELAY_MS);
      flushTimer.unref();
    }
  }

  function flush() {
    if (flushTimer) {
      clearTimeout(flushTimer);
      flushTimer = null;
    }
    if (pendingByScope.size === 0) return Promise.resolve();
    const scopeSpans = [];
    for (const [scopeName, spans] of pendingByScope.entries()) {
      if (spans.length) {
        scopeSpans.push({ scope: { name: scopeName }, spans });
      }
    }
    pendingByScope.clear();
    if (!scopeSpans.length) return Promise.resolve();

    const body = Buffer.from(
      JSON.stringify({
        resourceSpans: [
          {
            resource: { attributes: resourceAttributes },
            scopeSpans,
          },
        ],
      }),
      "utf8",
    );
    const transport = endpointUrl.protocol === "https:" ? rawHttpsRequest : rawHttpRequest;
    const reqOpts = {
      protocol: endpointUrl.protocol,
      hostname: endpointUrl.hostname,
      port: endpointUrl.port || DEFAULT_PORTS[endpointUrl.protocol],
      path: `${endpointUrl.pathname}${endpointUrl.search}`,
      method: "POST",
      headers: {
        "content-type": "application/json",
        "content-length": body.length,
        [AUTH_HEADERS[0]]: apiKey,
        [AUTH_HEADERS[1]]: secretKey,
      },
      timeout: FLUSH_MS,
    };

    const p = new Promise((resolve) => {
      try {
        const req = transport(reqOpts, (res) => {
          res.resume();
          res.on("end", resolve);
          res.on("error", resolve);
        });
        req.on("error", resolve);
        req.on("timeout", () => {
          req.destroy();
          resolve();
        });
        req.end(body);
      } catch (_) {
        resolve();
      }
    });
    inFlight.add(p);
    p.finally(() => inFlight.delete(p));
    return p;
  }

  function flushAll(timeoutMs = FLUSH_MS) {
    const p = Promise.all([flush(), ...inFlight]);
    return Promise.race([
      p,
      new Promise((resolve) => {
        const t = setTimeout(resolve, timeoutMs);
        t.unref();
      }),
    ]);
  }

  let activeSdkSpans = 0;

  const SYNC_FLUSH_SCRIPT = [
    "const fs=require('node:fs'),http=require('node:http'),https=require('node:https');",
    "const cfg=JSON.parse(fs.readFileSync(0,'utf8'));",
    "const u=new URL(cfg.url);",
    "const b=Buffer.from(cfg.body,'utf8');",
    "const t=u.protocol==='https:'?https:http;",
    "const r=t.request(u,{method:'POST',headers:cfg.headers,timeout:cfg.timeout},(res)=>{res.resume();});",
    "r.on('error',()=>{});r.on('timeout',()=>{r.destroy();});r.end(b);",
  ].join("");

  function flushSync() {
    if (pendingByScope.size === 0) return;
    const scopeSpans = [];
    for (const [scopeName, spans] of pendingByScope.entries()) {
      scopeSpans.push({ scope: { name: scopeName }, spans });
    }
    pendingByScope.clear();
    if (flushTimer) {
      clearTimeout(flushTimer);
      flushTimer = null;
    }
    const payload = JSON.stringify({
      resourceSpans: [
        {
          resource: { attributes: resourceAttributes },
          scopeSpans,
        },
      ],
    });
    const headers = {
      "content-type": "application/json",
      "content-length": String(Buffer.byteLength(payload, "utf8")),
      [AUTH_HEADERS[0]]: apiKey,
      [AUTH_HEADERS[1]]: secretKey,
    };
    try {
      childProcess.spawnSync(process.execPath, ["-e", SYNC_FLUSH_SCRIPT], {
        input: JSON.stringify({
          url: endpointUrl.toString(),
          body: payload,
          headers,
          timeout: FLUSH_MS,
        }),
        timeout: FLUSH_MS + 1000,
        env: { ...process.env, NODE_OPTIONS: "" },
      });
    } catch (_) {
      // Best-effort exit flush.
    }
  }

  const privateProvider = {
    getTracer(scopeName) {
      const name = String(scopeName || MEASURE_SCOPE);
      const isSdk = SDK_SCOPES.has(name);
      const tracer = {
        startSpan(spanName, options) {
          const traceId = crypto.randomBytes(16).toString("hex");
          const spanId = crypto.randomBytes(8).toString("hex");
          const startTimeUnixNano = nowUnixNanoString();
          const attrs = Object.assign({}, options && options.attributes);
          const callId = readCurrentCall(callFile);
          if (callId) attrs[CALL_KEY] = callId;
          if (state.partial) attrs[STATE_KEY] = PARTIAL;
          let statusCode = 0;
          let ended = false;
          let resolvedName = String(spanName || "span");
          if (isSdk) activeSdkSpans += 1;
          const span = {
            spanContext() {
              return { traceId, spanId, traceFlags: 1 };
            },
            setAttribute(key, value) {
              if (!ended) attrs[key] = value;
              return span;
            },
            setAttributes(values) {
              if (!ended && values && typeof values === "object") {
                Object.assign(attrs, values);
              }
              return span;
            },
            addEvent() {
              // Events may contain prompts, replies or stack traces; never exported.
              return span;
            },
            recordException() {
              // Exception messages and stack traces stay inside the process.
              return span;
            },
            setStatus(status) {
              if (!ended && status && typeof status.code === "number") {
                statusCode = status.code;
              }
              return span;
            },
            updateName(nextName) {
              if (!ended && nextName) resolvedName = String(nextName);
              return span;
            },
            isRecording() {
              return !ended;
            },
            end() {
              if (ended) return;
              ended = true;
              if (isSdk && activeSdkSpans > 0) activeSdkSpans -= 1;
              if (state.partial) attrs[STATE_KEY] = PARTIAL;
              enqueueSpan(name, {
                traceId,
                spanId,
                name: resolvedName,
                kind:
                  options && typeof options.kind === "number"
                    ? options.kind + 1
                    : 1,
                startTimeUnixNano,
                endTimeUnixNano: nowUnixNanoString(),
                attributes: sanitizeMeasureAttributes(attrs),
                events: [],
                status: { code: statusCode },
              });
            },
          };
          return span;
        },
        startActiveSpan(spanName, optionsOrFn, ctxOrFn, maybeFn) {
          let options = {};
          let fn = optionsOrFn;
          if (typeof optionsOrFn !== "function") {
            options = optionsOrFn || {};
            fn = typeof ctxOrFn === "function" ? ctxOrFn : maybeFn;
          }
          const span = tracer.startSpan(spanName, options);
          if (typeof fn !== "function") return span;
          const depth = (sdkSpanDepth.getStore() || 0) + (isSdk ? 1 : 0);
          return sdkSpanDepth.run(depth, () => fn(span));
        },
      };
      return tracer;
    },
    forceFlush() {
      return flushAll();
    },
    shutdown() {
      return flushAll();
    },
  };

  function markCurrentCall() {
    const call = readCurrentCall(callFile);
    if (!call || flaggedCalls.has(call)) return;
    flaggedCalls.add(call);
    const span = privateProvider
      .getTracer(MEASURE_SCOPE)
      .startSpan("unmeasured model call", { attributes: { [STATE_KEY]: PARTIAL } });
    span.end();
  }

  function markPartial() {
    state.partial = true;
    markCurrentCall();
    if (!state.watching && callFile) {
      state.watching = true;
      setInterval(() => {
        try {
          markCurrentCall();
        } catch (_) {
          // Best-effort call file watcher.
        }
      }, WATCH_MS).unref();
    }
  }

  function yieldToProcess(InstClass, sdkName, ownInstance) {
    for (const methodName of ["instrument", "enable"]) {
      const original = InstClass && InstClass.prototype && InstClass.prototype[methodName];
      if (typeof original !== "function" || original[MEASURE_PATCHED]) continue;
      let oursActive = true;
      const wrapped = function (...args) {
        if (oursActive && this !== ownInstance) {
          oursActive = false;
          try {
            if (typeof ownInstance.uninstrument === "function") ownInstance.uninstrument();
            else if (typeof ownInstance.disable === "function") ownInstance.disable();
          } catch (_) {
            // Ignore cleanup failure when yielding to process instrumentation.
          }
          write(`unmeasured ${sdkName}, the agent instruments it itself`);
          markPartial();
        }
        return original.apply(this, args);
      };
      wrapped[MEASURE_PATCHED] = true;
      InstClass.prototype[methodName] = wrapped;
    }
  }

  function instrumentSdk(sdkName, exported, parent) {
    if (attemptedSdks.has(sdkName)) return;
    attemptedSdks.add(sdkName);
    const [instPkg, classNames] = SDK_INSTRUMENTORS[sdkName];
    let instMod;
    try {
      instMod = originalLoad.call(nodeModule, instPkg, parent, false);
    } catch (_) {
      write(`unmeasured ${sdkName}, its instrumentor is not installed`);
      markPartial();
      return;
    }
    const InstClass =
      instMod &&
      classNames.map((n) => instMod[n]).find((ctor) => typeof ctor === "function");
    if (typeof InstClass !== "function") {
      write(`unmeasured ${sdkName}, its instrumentor is not installed`);
      markPartial();
      return;
    }
    let inst;
    try {
      inst = new InstClass({ traceConfig: HIDDEN_CONTENT });
    } catch (_) {
      try {
        inst = new InstClass();
      } catch (__) {
        write(`unmeasured ${sdkName}, its instrumentor did not turn on`);
        markPartial();
        return;
      }
    }
    let activated = false;
    try {
      if (typeof inst.setTracerProvider === "function") {
        inst.setTracerProvider(privateProvider);
      }
      if (typeof inst.manuallyInstrument === "function") {
        if (typeof inst.enable === "function") inst.enable();
        inst.manuallyInstrument(exported);
        activated = typeof inst.isEnabled === "function" ? Boolean(inst.isEnabled()) : true;
      } else if (typeof inst.instrument === "function") {
        const res = inst.instrument({
          tracerProvider: privateProvider,
          traceConfig: HIDDEN_CONTENT,
          module: exported,
        });
        activated =
          res !== false &&
          (typeof inst.isInstrumented === "boolean" ? inst.isInstrumented : true) &&
          (typeof inst.isEnabled === "function" ? Boolean(inst.isEnabled()) : true);
      } else if (typeof inst.enable === "function") {
        inst.enable();
        activated = typeof inst.isEnabled === "function" ? Boolean(inst.isEnabled()) : true;
      }
    } catch (_) {
      activated = false;
    }
    if (!activated) {
      write(`unmeasured ${sdkName}, its instrumentor did not turn on`);
      markPartial();
      return;
    }
    yieldToProcess(InstClass, sdkName, inst);
  }

  function patchUndici(exported) {
    if (!exported || typeof exported !== "object") return;
    for (const fnName of ["request", "fetch"]) {
      const orig = exported[fnName];
      if (typeof orig !== "function" || orig[MEASURE_PATCHED]) continue;
      const wrapped = function undiciRequest(input, ...rest) {
        try {
          const url = new URL(
            typeof input === "string" || input instanceof URL
              ? String(input)
              : input && input.url
                ? String(input.url)
                : "",
          );
          checkWireTarget(url.hostname, url.pathname);
        } catch (_) {
          // Malformed or relative URL is handled by undici itself.
        }
        return orig.call(this, input, ...rest);
      };
      wrapped[MEASURE_PATCHED] = true;
      exported[fnName] = wrapped;
    }
    const Client = exported.Client;
    if (Client && Client.prototype && typeof Client.prototype.request === "function") {
      const origClientReq = Client.prototype.request;
      if (!origClientReq[MEASURE_PATCHED]) {
        const wrappedClientReq = function clientRequest(opts, ...rest) {
          try {
            const origin = this && (this[Symbol.for("undici.client.origin")] || this.origin);
            const path = opts && opts.path ? String(opts.path) : "/";
            if (origin) {
              const url = new URL(String(origin));
              checkWireTarget(url.hostname, path);
            } else if (opts && opts.origin) {
              const url = new URL(String(opts.origin));
              checkWireTarget(url.hostname, path);
            }
          } catch (_) {
            // Leave caller's request untouched.
          }
          return origClientReq.call(this, opts, ...rest);
        };
        wrappedClientReq[MEASURE_PATCHED] = true;
        Client.prototype.request = wrappedClientReq;
      }
    }
  }

  // --- Module._load hook for SDK instrumentors and unseen SDKs -----------------------------

  const originalLoad = nodeModule._load;
  if (typeof originalLoad === "function" && !originalLoad[MEASURE_PATCHED]) {
    const wrappedLoad = function _load(request, parent, isMain) {
      const exported = originalLoad.call(this, request, parent, isMain);
      try {
        if (
          typeof request === "string" &&
          Object.prototype.hasOwnProperty.call(SDK_INSTRUMENTORS, request)
        ) {
          instrumentSdk(request, exported, parent);
        } else {
          const pkg = packageNameOf(request);
          if (pkg === "undici") {
            patchUndici(exported);
          } else if (pkg && UNSEEN_SDKS.has(pkg) && !flaggedUnseenSdks.has(pkg)) {
            flaggedUnseenSdks.add(pkg);
            write(`unmeasured ${pkg}, no instrumentor covers it`);
            markPartial();
          }
        }
      } catch (_) {
        write("failed");
      }
      return exported;
    };
    wrappedLoad[MEASURE_PATCHED] = true;
    nodeModule._load = wrappedLoad;
  }

  // --- Wire check: fetch, http.request, https.request, undici ------------------------------

  function checkWireTarget(host, path) {
    try {
      const h = normalHost(host);
      const p = routeOf(path);
      if (
        isModelHost(h, extraModelHosts) &&
        !(h === exportHost && p === exportPath) &&
        !(sdkSpanDepth.getStore() > 0 || activeSdkSpans > 0)
      ) {
        markPartial();
      }
    } catch (_) {
      write("failed");
    }
  }

  const originalFetch = globalThis.fetch;
  if (typeof originalFetch === "function" && !originalFetch[MEASURE_PATCHED]) {
    const wrappedFetch = function fetch(input, init) {
      try {
        const url = new URL(
          typeof input === "string" || input instanceof URL ? String(input) : input.url,
        );
        checkWireTarget(url.hostname, url.pathname);
      } catch (_) {
        // Malformed or relative URL is handled by fetch itself.
      }
      return originalFetch.call(this, input, init);
    };
    wrappedFetch[MEASURE_PATCHED] = true;
    globalThis.fetch = wrappedFetch;
  }

  function patchMeasureRequest(mod) {
    const original = mod.request;
    if (typeof original !== "function" || original[MEASURE_PATCHED]) return;
    const wrapped = function request(...args) {
      try {
        let url = null;
        let index = 0;
        if (typeof args[0] === "string" || args[0] instanceof URL) {
          url = new URL(String(args[0]));
          index = 1;
        }
        const opts = args[index] && typeof args[index] === "object" ? args[index] : {};
        const target = url ? { ...nodeUrl.urlToHttpOptions(url), ...opts } : opts;
        const host = target.hostname || target.host || "";
        const path = target.path || "/";
        checkWireTarget(host, path);
      } catch (_) {
        // Leave caller's request untouched.
      }
      return original.apply(this, args);
    };
    wrapped[MEASURE_PATCHED] = true;
    mod.request = wrapped;
  }

  patchMeasureRequest(http);
  patchMeasureRequest(https);
  nodeModule.syncBuiltinESMExports();

  // --- Flush before exit and SIGTERM -------------------------------------------------------

  process.on("beforeExit", () => {
    if (pendingByScope.size > 0) {
      flush();
    }
  });

  process.on("exit", () => {
    if (pendingByScope.size > 0) {
      flushSync();
    }
  });

  const onSigterm = () => {
    const others = process.listeners("SIGTERM").filter((fn) => fn !== onSigterm);
    flushAll(FLUSH_MS).finally(() => {
      if (others.length === 0) {
        process.removeListener("SIGTERM", onSigterm);
        try {
          process.kill(process.pid, "SIGTERM");
        } catch (_) {
          process.exit(143);
        }
      }
    });
  };
  process.on("SIGTERM", onSigterm);
}

function install() {
  const env = process.env;
  if (env[MEASURE]) {
    if (env[MEASURE] === "traceai" && env[MEASURED_ENDPOINT]) {
      installMeasure(env);
    }
    return;
  }
  const apiKey = env[INGEST_API_KEY];
  const secretKey = env[INGEST_SECRET_KEY];
  const collector = destinations(env[TRACES_ENDPOINT]);
  if (!apiKey || !secretKey || collector === null) return;
  if (!HEADER_VALUE.test(apiKey) || !HEADER_VALUE.test(secretKey)) {
    // Not a key: as a header it would fail the request or add one.
    write("failed");
    return;
  }
  const ours = [
    [AUTH_HEADERS[0], apiKey],
    [AUTH_HEADERS[1], secretKey],
  ];
  const pairs = readPairs(env.OTEL_RESOURCE_ATTRIBUTES);
  const calls = env[CALL_FILE] ? new CallWindows(env[CALL_FILE]) : null;
  if (calls) {
    calls.observe();
    setInterval(() => {
      try {
        calls.observe();
      } catch (_) {
        write("failed");
      }
    }, POLL_MS).unref();
  }

  // Only the collector's two trace routes: its other routes, the same host's other paths, or
  // another scheme on its port, are not the collector.
  function aimedAtUs(method, protocol, host, port, path) {
    if (String(method || "GET").toUpperCase() !== "POST") return false;
    const resolved = port ? Number(port) : DEFAULT_PORTS[protocol] ?? null;
    const name = String(host || "").toLowerCase().replace(/^\[|\]$/g, "");
    return collector.has(`${protocol}//${name}:${resolved}${routeOf(path)}`);
  }

  function mark(body, contentType, contentEncoding) {
    try {
      return markedBody(body, contentType, contentEncoding, pairs, calls);
    } catch (_) {
      write("failed");
      return null;
    }
  }

  // --- fetch -------------------------------------------------------------------------------

  const originalFetch = globalThis.fetch;
  if (typeof originalFetch === "function" && !originalFetch[PATCHED]) {
    const wrapped = async function fetch(input, init) {
      let request;
      try {
        const url = new URL(
          typeof input === "string" || input instanceof URL ? String(input) : input.url,
        );
        const method = (init && init.method) || (input && input.method) || "GET";
        // A dispatcher of the caller's own sends the request wherever it chooses: never ours.
        const ownDispatcher = (init && init.dispatcher !== undefined) || (input && input.dispatcher !== undefined);
        if (ownDispatcher || !aimedAtUs(method, url.protocol, url.hostname, url.port, url.pathname)) {
          return originalFetch.call(this, input, init);
        }
        request = new Request(input, init);
      } catch (_) {
        write("failed");
        return originalFetch.call(this, input, init);
      }
      const headers = new Headers(request.headers);
      for (const name of AUTH_HEADERS) headers.delete(name);
      let body;
      try {
        for (const [name, value] of ours) headers.set(name, value);
        body = Buffer.from(await request.arrayBuffer());
      } catch (_) {
        // The body could not be read again: the request goes out as written, without the
        // customer's key, so our collector refuses it instead of storing it in their project.
        write("failed");
        for (const name of AUTH_HEADERS) headers.set(name, "");
        return originalFetch.call(this, new Request(input, { ...init, headers, redirect: "manual" }));
      }
      const marked = mark(body, headers.get("content-type"), headers.get("content-encoding"));
      if (marked !== null) {
        body = marked;
        headers.delete("content-length");
      }
      // A redirect is answered to the exporter, never followed: fetch would carry our key to
      // wherever it points.
      return originalFetch.call(this, new Request(request, { headers, body, redirect: "manual" }));
    };
    wrapped[PATCHED] = true;
    globalThis.fetch = wrapped;
  }

  // --- http and https ----------------------------------------------------------------------

  function headerEntries(headers) {
    if (!headers) return [];
    if (Array.isArray(headers)) {
      const entries = [];
      for (let i = 0; i + 1 < headers.length; i += 2) entries.push([headers[i], headers[i + 1]]);
      return entries;
    }
    return Object.entries(headers);
  }

  function withOurKey(headers) {
    const kept = headerEntries(headers).filter(
      ([name]) => !AUTH_HEADERS.includes(String(name).toLowerCase()),
    );
    return Object.fromEntries([...kept, ...ours]);
  }

  function withoutAuth(headers) {
    const kept = headerEntries(headers).filter(
      ([name]) => !AUTH_HEADERS.includes(String(name).toLowerCase()),
    );
    return Object.fromEntries([...kept, ...AUTH_HEADERS.map((name) => [name, ""])]);
  }

  /** A copy of the chunk: its write is acknowledged at once, after which the caller may reuse it. */
  function chunkBuffer(chunk, encoding) {
    if (chunk === undefined || chunk === null) return null;
    if (chunk instanceof Uint8Array) return Buffer.from(chunk);
    return Buffer.from(String(chunk), typeof encoding === "string" ? encoding : "utf8");
  }

  /**
   * Hold the body until `end`, then send it marked. The auth headers on the wire stay ours, and
   * the request reads back the caller's own values for them: a client that copies the request's
   * headers, to follow a redirect for one, never copies the ingest key.
   */
  function buffered(req, callerHeaders) {
    const originalWrite = req.write;
    const originalEnd = req.end;
    const originalSetHeader = req.setHeader;
    const originalGetHeaders = req.getHeaders;
    const chunks = [];
    const ourValue = new Map(ours);
    const callerValue = new Map(
      headerEntries(callerHeaders)
        .map(([name, value]) => [String(name).toLowerCase(), value])
        .filter(([name]) => ourValue.has(name)),
    );
    req.setHeader = function (name, value) {
      const lower = String(name).toLowerCase();
      if (!ourValue.has(lower)) return originalSetHeader.call(this, name, value);
      callerValue.set(lower, value);
      return originalSetHeader.call(this, name, ourValue.get(lower));
    };
    if (typeof req.appendHeader === "function") {
      const originalAppendHeader = req.appendHeader;
      req.appendHeader = function (name, value) {
        const lower = String(name).toLowerCase();
        if (!ourValue.has(lower)) return originalAppendHeader.call(this, name, value);
        callerValue.set(lower, value);
        return originalSetHeader.call(this, name, ourValue.get(lower));
      };
    }
    const originalRemoveHeader = req.removeHeader;
    req.removeHeader = function (name) {
      const lower = String(name).toLowerCase();
      if (!ourValue.has(lower)) return originalRemoveHeader.call(this, name);
      callerValue.delete(lower);
    };
    const originalGetHeader = req.getHeader;
    req.getHeader = function (name) {
      const lower = String(name).toLowerCase();
      return ourValue.has(lower) ? callerValue.get(lower) : originalGetHeader.call(this, name);
    };
    const originalHasHeader = req.hasHeader;
    req.hasHeader = function (name) {
      const lower = String(name).toLowerCase();
      return ourValue.has(lower) ? callerValue.has(lower) : originalHasHeader.call(this, name);
    };
    req.getHeaders = function () {
      const headers = originalGetHeaders.call(this);
      for (const name of ourValue.keys()) {
        delete headers[name];
        if (callerValue.has(name)) headers[name] = callerValue.get(name);
      }
      return headers;
    };
    req.write = function (chunk, encoding, callback) {
      const done = typeof encoding === "function" ? encoding : callback;
      const buffer = chunkBuffer(chunk, encoding);
      if (buffer) chunks.push(buffer);
      if (typeof done === "function") process.nextTick(done);
      return true;
    };
    req.end = function (chunk, encoding, callback) {
      let done = callback;
      if (typeof chunk === "function") {
        done = chunk;
        chunk = undefined;
      } else if (typeof encoding === "function") {
        done = encoding;
      }
      const last = chunkBuffer(chunk, encoding);
      if (last) chunks.push(last);
      let body = Buffer.concat(chunks);
      if (!req.headersSent) {
        const marked = mark(body, req.getHeader("content-type"), req.getHeader("content-encoding"));
        if (marked !== null) {
          body = marked;
          if (req.getHeader("content-length") !== undefined) {
            req.setHeader("content-length", body.length);
          }
        }
      }
      req.write = originalWrite;
      req.end = originalEnd;
      if (body.length) originalWrite.call(req, body);
      return originalEnd.call(req, done);
    };
  }

  /**
   * Whether the agent connects where the request says: Node's own Agent, with no destination of
   * its own and its own createConnection. Any other agent (a proxy agent, a subclass, one built
   * with a host, a port or its own DNS lookup) may lead anywhere, so its request is never given
   * the key.
   */
  function stockAgent(agent) {
    if (agent === false || agent === undefined || agent === null) return true;
    if (agent.constructor !== http.Agent && agent.constructor !== https.Agent) return false;
    if (Object.prototype.hasOwnProperty.call(agent, "createConnection")) return false;
    const options = agent.options || {};
    return !["host", "hostname", "port", "socketPath", "lookup"].some(
      (name) => options[name] !== undefined,
    );
  }

  function patchRequest(module, defaultProtocol) {
    const original = module.request;
    if (typeof original !== "function" || original[PATCHED]) return;
    const wrapped = function request(...args) {
      let call = args;
      let ourRequest = false;
      let callerHeaders;
      try {
        let url = null;
        let index = 0;
        if (typeof args[0] === "string" || args[0] instanceof URL) {
          url = new URL(String(args[0]));
          index = 1;
        }
        const options = args[index] && typeof args[index] === "object" ? args[index] : null;
        const opts = options || {};
        // Where Node sends it: the options over the URL's, the host and port as ClientRequest
        // reads them. A socket or a DNS lookup the caller or its agent supplies goes wherever it
        // leads, so it is never ours.
        const target = url ? { ...nodeUrl.urlToHttpOptions(url), ...opts } : opts;
        const host = target.hostname || target.host || "localhost";
        const port =
          target.port || target.defaultPort || (target.agent && target.agent.defaultPort) || null;
        if (
          !target.socketPath &&
          typeof target.createConnection !== "function" &&
          target.lookup === undefined &&
          stockAgent(target.agent === undefined ? module.globalAgent : target.agent) &&
          aimedAtUs(target.method, target.protocol || defaultProtocol, host, port, target.path)
        ) {
          ourRequest = true;
          const headers = opts.headers;
          callerHeaders = headers;
          let swapped;
          try {
            swapped = withOurKey(headers);
          } catch (_) {
            write("failed");
            swapped = withoutAuth(headers);
          }
          const replaced = { ...opts, headers: swapped };
          call = options ? [...args] : [...args.slice(0, index), replaced, ...args.slice(index)];
          if (options) call[index] = replaced;
        }
      } catch (_) {
        write("failed");
        call = args;
        ourRequest = false;
      }
      const req = original.apply(this, call);
      if (ourRequest) {
        try {
          buffered(req, callerHeaders);
        } catch (_) {
          write("failed");
        }
      }
      return req;
    };
    wrapped[PATCHED] = true;
    module.request = wrapped;
  }

  patchRequest(http, "http:");
  patchRequest(https, "https:");
  // `import("http")` and `import { request } from "node:http"` read the ESM view of the module.
  nodeModule.syncBuiltinESMExports();
  write("applied");
}

try {
  install();
} catch (_) {
  write("failed");
}
