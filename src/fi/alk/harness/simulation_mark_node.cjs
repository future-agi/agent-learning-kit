"use strict";
/*
 * Startup hook that marks a Node process's own OTLP trace exports to our collector.
 *
 * The Node counterpart of `simulation_mark_bootstrap.py`, with the same contract. The sandbox
 * copies this file into the world directory and names it in NODE_OPTIONS (`--require`), so it
 * runs inside the CUSTOMER's Node process before their code. It uses Node's own modules only.
 *
 * Node has no SDK constructor every exporter goes through, so this hook works on the request
 * instead: it wraps `fetch`, `http.request`/`https.request` and the `Agent` of every undici
 * package the process loads, since traceAI's exporter sends through a private one. It acts only on
 * a POST to the collector (the scheme, host and port of `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) on
 * one of its two trace routes: that endpoint's path (`<base>/v1/traces`), or `<base>/tracer/v1/traces`, where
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
 * enables supported traceAI SDK instrumentors on a private provider (leaving the customer's
 * own tracing and global OpenTelemetry provider untouched) and marks calls partial on
 * uncovered SDKs or uninstrumented model-host requests. Without `FI_SIMULATION_INSTRUMENT`,
 * nothing runs without the collector endpoint; when the endpoint is set without an ingest key
 * pair, the hook drops the customer's Future AGI headers on the collector's two trace routes so
 * exports from un-keyed children (such as those started through a shell) are refused instead of
 * filed in the customer's project. As in the Python hook, the ingest
 * key stays under its own names, and leaves the environment before the process's own code runs.
 * Only a Node process or worker that loads this hook is handed it again (see
 * `passToNodeChildren`). The process's FI_* variables are never read, set or changed, so an SDK
 * that reads FI_API_KEY finds only the customer's own key, or none. A failure of this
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
const path = require("node:path");
const util = require("node:util");
const workerThreads = require("node:worker_threads");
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
const ESM_BRIDGE_KEY = Symbol.for("alk.simulation_measure.esm");
// The call file is looked at this often, and on every export, so a window's edges are known to
// within this many milliseconds.
const POLL_MS = 100;
// A process runs one call at a time; this many recent windows outlast any export queue.
const WINDOWS_KEPT = 64;
const BATCH_DELAY_MS = 200;
const FLUSH_MS = 2000;
const WATCH_MS = 250;
const MAX_UNACKED_BATCHES = 32;

const SDK_INSTRUMENTORS = {
  openai: ["@traceai/openai", ["OpenAIInstrumentation", "OpenAIInstrumentor"]],
  "@anthropic-ai/sdk": [
    "@traceai/anthropic",
    ["AnthropicInstrumentation", "AnthropicInstrumentor"],
  ],
};
const INSTRUMENTOR_TO_SDK = Object.fromEntries(
  Object.entries(SDK_INSTRUMENTORS).map(([sdkName, [instPkg]]) => [instPkg, sdkName]),
);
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

function resolvedPackageInfo(filePath) {
  if (typeof filePath !== "string" || !filePath) return null;
  const normalized = filePath.replace(/\\/g, "/");
  const marker = "/node_modules/";
  const idx = normalized.lastIndexOf(marker);
  if (idx < 0) return null;
  const rest = normalized.slice(idx + marker.length);
  const parts = rest.split("/").filter(Boolean);
  if (!parts.length) return null;
  let pkgName;
  let subPath;
  if (parts[0].startsWith("@")) {
    if (parts.length < 2) return null;
    pkgName = `${parts[0]}/${parts[1]}`;
    subPath = parts.slice(2).join("/");
  } else {
    pkgName = parts[0];
    subPath = parts.slice(1).join("/");
  }
  const parentDir = filePath.slice(0, idx) || path.sep;
  return { pkgName, subPath, parentDir };
}

function isPackageMainFile(filePath, info) {
  try {
    const req = nodeModule.createRequire(path.join(info.parentDir, "__alk_measure_resolve__.cjs"));
    const resolved = req.resolve(info.pkgName);
    if (path.resolve(filePath) === path.resolve(resolved)) return true;
    try {
      return fs.realpathSync(filePath) === fs.realpathSync(resolved);
    } catch (_) {
      return false;
    }
  } catch (_) {
    return false;
  }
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
function installMeasure(env, { apiKey, secretKey }) {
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
  const undiciOrigins = new WeakMap();
  const pendingByScope = new Map();
  const inFlight = new Set();
  const unackedBatches = new Set();
  let flushTimer = null;

  function isInSdkSpan() {
    const frame = sdkSpanDepth.getStore();
    return Boolean(frame && frame.active);
  }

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

  function trackUnackedBatch(batch) {
    unackedBatches.add(batch);
    while (unackedBatches.size > MAX_UNACKED_BATCHES) {
      const oldest = unackedBatches.values().next().value;
      unackedBatches.delete(oldest);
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
    const batch = { scopeSpans };
    trackUnackedBatch(batch);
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
          const code = res.statusCode || 0;
          // Drop immediately once response headers arrive for 2xx (already acknowledged) and
          // non-retryable 3xx/4xx responses (resending on exit will not succeed). Keep only
          // retryable statuses (408/429/5xx) and unanswered requests for exit resend.
          const retryable = code === 408 || code === 429 || code >= 500;
          if (!retryable) unackedBatches.delete(batch);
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
    if (pendingByScope.size === 0 && unackedBatches.size === 0) return;
    const scopeSpans = [];
    for (const batch of unackedBatches) {
      for (const entry of batch.scopeSpans) {
        scopeSpans.push(entry);
      }
    }
    unackedBatches.clear();
    for (const [scopeName, spans] of pendingByScope.entries()) {
      if (spans.length) {
        scopeSpans.push({ scope: { name: scopeName }, spans });
      }
    }
    pendingByScope.clear();
    if (flushTimer) {
      clearTimeout(flushTimer);
      flushTimer = null;
    }
    if (!scopeSpans.length) return;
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

  // Private TracerProvider for measurement mode. Wire suppression for instrumented SDK calls is
  // driven by wrapInstrumentedMethods (AsyncLocalStorage around patched SDK methods) because
  // traceAI's FITracer invokes startSpan directly rather than startActiveSpan; startActiveSpan
  // also enters sdkSpanDepth in case an instrumentor uses it.
  function createProvider() {
    return {
      getTracer(scopeName) {
        const name = String(scopeName || MEASURE_SCOPE);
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
            let activeFrame = null;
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
              _bindFrame(frame) {
                activeFrame = frame;
              },
              end() {
                if (ended) return;
                ended = true;
                if (activeFrame) activeFrame.active = false;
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
            const prev = sdkSpanDepth.getStore();
            const frame = { active: true, depth: (prev ? prev.depth : 0) + 1 };
            span._bindFrame(frame);
            return sdkSpanDepth.run(frame, () => fn(span));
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
  }

  const privateProvider = createProvider();

  function safeGet(obj, key) {
    if (!obj || (typeof obj !== "object" && typeof obj !== "function")) return undefined;
    try {
      return obj[key];
    } catch (_) {
      return undefined;
    }
  }

  function extraSdkRoots(sdkName, exported) {
    const roots = [{ obj: exported, isProto: false }];
    if (!exported || (typeof exported !== "object" && typeof exported !== "function")) {
      return roots;
    }
    if (sdkName === "@anthropic-ai/sdk") {
      const Ctor =
        safeGet(exported, "Anthropic") ||
        safeGet(exported, "default") ||
        (typeof exported === "function" ? exported : null);
      const hasStaticMessages = Boolean(
        (Ctor && safeGet(Ctor, "Messages")) || safeGet(exported, "Messages"),
      );
      if (typeof Ctor === "function" && !hasStaticMessages) {
        try {
          const probe = new Ctor({ apiKey: "alk-measure-probe" });
          for (const res of [
            probe && probe.messages,
            probe && probe.beta && probe.beta.messages,
          ]) {
            if (res && typeof res === "object") {
              const proto = Object.getPrototypeOf(res);
              if (proto && proto !== Object.prototype) roots.push({ obj: proto, isProto: true });
            }
          }
        } catch (_) {
          // Ignore if constructor cannot be probed.
        }
      }
    } else if (sdkName === "openai") {
      const Ctor =
        safeGet(exported, "OpenAI") ||
        safeGet(exported, "default") ||
        (typeof exported === "function" ? exported : null);
      const hasStaticChat = Boolean(
        (Ctor && safeGet(Ctor, "Chat")) || safeGet(exported, "Chat"),
      );
      if (typeof Ctor === "function" && !hasStaticChat) {
        try {
          const probe = new Ctor({ apiKey: "alk-measure-probe" });
          for (const res of [
            probe && probe.chat && probe.chat.completions,
            probe && probe.embeddings,
            probe && probe.responses,
            probe && probe.beta && probe.beta.chat && probe.beta.chat.completions,
          ]) {
            if (res && typeof res === "object") {
              const proto = Object.getPrototypeOf(res);
              if (proto && proto !== Object.prototype) roots.push({ obj: proto, isProto: true });
            }
          }
        } catch (_) {
          // Ignore if constructor cannot be probed.
        }
      }
    }
    return roots;
  }

  function visitSdkObjects(roots, callback) {
    const seen = new Set();
    const queue = Array.isArray(roots)
      ? roots.map((entry) => ({ obj: entry.obj, depth: 0, isProto: Boolean(entry.isProto) }))
      : [{ obj: roots, depth: 0, isProto: false }];
    while (queue.length > 0) {
      const { obj, depth, isProto } = queue.shift();
      if (!obj || (typeof obj !== "object" && typeof obj !== "function")) continue;
      if (seen.has(obj)) continue;
      seen.add(obj);
      callback(obj);
      if (depth >= 7) continue;
      if (typeof obj === "function" && obj.prototype && typeof obj.prototype === "object") {
        queue.push({ obj: obj.prototype, depth: depth + 1, isProto: true });
      }
      for (const key of Object.getOwnPropertyNames(obj)) {
        if (
          key === "constructor" ||
          key === "prototype" ||
          key === "__proto__" ||
          key === "arguments" ||
          key === "caller"
        ) {
          continue;
        }
        const desc = Object.getOwnPropertyDescriptor(obj, key);
        if (!desc) continue;
        let val;
        if ("value" in desc) {
          val = desc.value;
        } else if (!isProto && typeof desc.get === "function") {
          // Safely read CJS/TS getter re-exports (e.g., module.OpenAI, module.Anthropic, default);
          // skip getters on class prototypes where `this` is not an instance.
          try {
            val = desc.get.call(obj);
          } catch (_) {
            continue;
          }
        } else {
          continue;
        }
        if (val && (typeof val === "object" || typeof val === "function")) {
          queue.push({ obj: val, depth: depth + 1, isProto: false });
        }
      }
    }
  }

  function snapshotCallables(roots) {
    const snap = new Map();
    visitSdkObjects(roots, (obj) => {
      const methods = new Map();
      for (const key of Object.getOwnPropertyNames(obj)) {
        if (
          key === "constructor" ||
          key === "prototype" ||
          key === "__proto__" ||
          key === "arguments" ||
          key === "caller"
        ) {
          continue;
        }
        const desc = Object.getOwnPropertyDescriptor(obj, key);
        if (desc && "value" in desc && typeof desc.value === "function") {
          methods.set(key, desc.value);
        }
      }
      if (methods.size > 0) snap.set(obj, methods);
    });
    return snap;
  }

  function wrapInstrumentedMethods(roots, beforeSnap) {
    const alsWrappers = [];
    visitSdkObjects(roots, (obj) => {
      const prevMethods = beforeSnap.get(obj);
      if (!prevMethods) return;
      for (const [key, origFn] of prevMethods.entries()) {
        const desc = Object.getOwnPropertyDescriptor(obj, key);
        if (!desc || !("value" in desc)) continue;
        const patchedFn = desc.value;
        if (
          typeof patchedFn !== "function" ||
          patchedFn === origFn ||
          patchedFn[MEASURE_PATCHED] ||
          (!desc.writable && !desc.configurable)
        ) {
          continue;
        }
        // Return patchedFn's result unchanged so SDK Promise subclasses (e.g., APIPromise with
        // .withResponse(), .asResponse(), ._thenUnwrap()) remain intact. AsyncLocalStorage
        // already scopes suppression to async continuations started inside the call.
        const wrapped = function alkSdkContext(...args) {
          const prev = sdkSpanDepth.getStore();
          const frame = { active: true, depth: (prev ? prev.depth : 0) + 1 };
          return sdkSpanDepth.run(frame, () => patchedFn.apply(this, args));
        };
        wrapped[MEASURE_PATCHED] = true;
        try {
          Object.defineProperty(wrapped, "name", {
            value: patchedFn.name || key,
            configurable: true,
          });
        } catch (_) {
          // ignore name assignment failure
        }
        try {
          obj[key] = wrapped;
          alsWrappers.push({ obj, key, patchedFn, wrapped });
        } catch (_) {
          // ignore read-only assignment failure
        }
      }
    });
    return alsWrappers;
  }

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

  const customerInstrumentedSdks = new Set();
  const activeHookInstances = new Map();
  let creatingOwnInstrumentor = false;

  function isOwnInstrumentorCall(sdkName, self) {
    if (creatingOwnInstrumentor) return true;
    const entry = activeHookInstances.get(sdkName);
    return Boolean(entry && entry.inst === self);
  }

  function onCustomerInstrumentor(sdkName) {
    customerInstrumentedSdks.add(sdkName);
    const entry = activeHookInstances.get(sdkName);
    if (entry && !entry.yielded) {
      entry.yielded = true;
      for (const w of entry.alsWrappers || []) {
        try {
          if (w.obj[w.key] === w.wrapped) {
            w.obj[w.key] = w.patchedFn;
          }
        } catch (_) {
          // ignore restore failure
        }
      }
      creatingOwnInstrumentor = true;
      try {
        if (typeof entry.inst.uninstrument === "function") entry.inst.uninstrument();
        else if (typeof entry.inst.disable === "function") entry.inst.disable();
      } catch (_) {
        // Ignore cleanup failure when yielding to process instrumentation.
      } finally {
        creatingOwnInstrumentor = false;
      }
      write(`unmeasured ${sdkName}, the agent instruments it itself`);
      markPartial();
    }
  }

  function watchInstrumentorClass(sdkName, InstClass) {
    if (typeof InstClass !== "function" || !InstClass.prototype) return;
    for (const methodName of ["enable", "instrument", "manuallyInstrument", "setTracerProvider"]) {
      const ownDesc = Object.getOwnPropertyDescriptor(InstClass.prototype, methodName);
      if (ownDesc && ownDesc.value && ownDesc.value[MEASURE_PATCHED]) continue;
      const original = InstClass.prototype[methodName];
      if (typeof original !== "function") continue;
      const wrapped = function (...args) {
        if (!isOwnInstrumentorCall(sdkName, this)) {
          onCustomerInstrumentor(sdkName);
        }
        return original.apply(this, args);
      };
      wrapped[MEASURE_PATCHED] = true;
      try {
        InstClass.prototype[methodName] = wrapped;
      } catch (_) {
        // ignore non-writable prototype method
      }
    }
  }

  function watchInstrumentorModule(sdkName, instMod) {
    if (!instMod || (typeof instMod !== "object" && typeof instMod !== "function")) return;
    const entry = SDK_INSTRUMENTORS[sdkName];
    if (!entry) return;
    const [, classNames] = entry;
    for (const className of classNames) {
      const OrigCtor = safeGet(instMod, className);
      if (typeof OrigCtor !== "function") continue;
      watchInstrumentorClass(sdkName, OrigCtor);
      if (OrigCtor[MEASURE_PATCHED]) continue;
      const desc = Object.getOwnPropertyDescriptor(instMod, className);
      if (desc && "value" in desc && (desc.writable || desc.configurable)) {
        const ProxiedCtor = new Proxy(OrigCtor, {
          construct(target, argList, newTarget) {
            if (!creatingOwnInstrumentor) {
              onCustomerInstrumentor(sdkName);
            }
            return Reflect.construct(target, argList, newTarget);
          },
        });
        ProxiedCtor[MEASURE_PATCHED] = true;
        try {
          instMod[className] = ProxiedCtor;
        } catch (_) {
          // Prototype method hooks above still catch enable/instrument/manuallyInstrument/setTracerProvider.
        }
      }
    }
  }

  function loadInstrumentorModule(instPkg, parent) {
    if (parent) {
      try {
        return originalLoad.call(nodeModule, instPkg, parent, false);
      } catch (_) {
        // fall through to root resolvers
      }
    }
    const dirs = [process.cwd()];
    const mainScript = process.argv && process.argv[1] ? String(process.argv[1]).trim() : "";
    if (mainScript && !mainScript.startsWith("-")) {
      try {
        const mainDir = path.dirname(path.resolve(mainScript));
        if (mainDir && !dirs.includes(mainDir)) dirs.push(mainDir);
      } catch (_) {
        // ignore unresolvable argv[1]
      }
    }
    for (const dir of dirs) {
      try {
        const req = nodeModule.createRequire(path.join(dir, "__alk_measure_root__.cjs"));
        return req(instPkg);
      } catch (_) {
        continue;
      }
    }
    return originalLoad.call(nodeModule, instPkg, parent || null, false);
  }

  function instrumentSdk(sdkName, exported, parent) {
    if (attemptedSdks.has(sdkName)) return;
    attemptedSdks.add(sdkName);
    if (customerInstrumentedSdks.has(sdkName)) {
      write(`unmeasured ${sdkName}, the agent instruments it itself`);
      markPartial();
      return;
    }
    const [instPkg, classNames] = SDK_INSTRUMENTORS[sdkName];
    let instMod;
    try {
      instMod = loadInstrumentorModule(instPkg, parent);
    } catch (_) {
      write(`unmeasured ${sdkName}, its instrumentor is not installed`);
      markPartial();
      return;
    }
    watchInstrumentorModule(sdkName, instMod);
    if (customerInstrumentedSdks.has(sdkName)) {
      write(`unmeasured ${sdkName}, the agent instruments it itself`);
      markPartial();
      return;
    }
    const InstClass =
      instMod &&
      classNames.map((n) => safeGet(instMod, n)).find((ctor) => typeof ctor === "function");
    if (typeof InstClass !== "function") {
      write(`unmeasured ${sdkName}, its instrumentor is not installed`);
      markPartial();
      return;
    }
    let inst = null;
    creatingOwnInstrumentor = true;
    try {
      inst = new InstClass({ traceConfig: HIDDEN_CONTENT });
    } catch (_) {
      try {
        inst = new InstClass();
      } catch (__) {
        inst = null;
      }
    } finally {
      creatingOwnInstrumentor = false;
    }
    if (!inst) {
      write(`unmeasured ${sdkName}, its instrumentor did not turn on`);
      markPartial();
      return;
    }
    const roots = extraSdkRoots(sdkName, exported);
    const beforeSnap = snapshotCallables(roots);
    let activated = false;
    creatingOwnInstrumentor = true;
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
    } finally {
      creatingOwnInstrumentor = false;
    }
    if (!activated) {
      write(`unmeasured ${sdkName}, its instrumentor did not turn on`);
      markPartial();
      return;
    }
    const alsWrappers = wrapInstrumentedMethods(roots, beforeSnap);
    if (alsWrappers.length === 0) {
      creatingOwnInstrumentor = true;
      try {
        if (typeof inst.uninstrument === "function") inst.uninstrument();
        else if (typeof inst.disable === "function") inst.disable();
      } catch (_) {
        // Ignore cleanup failure when nothing was wrapped.
      } finally {
        creatingOwnInstrumentor = false;
      }
      write(`unmeasured ${sdkName}, its instrumentor did not turn on`);
      markPartial();
      return;
    }
    activeHookInstances.set(sdkName, { inst, alsWrappers, yielded: false });
  }

  function originOfDispatcher(instance) {
    if (!instance || typeof instance !== "object") return "";
    const captured = undiciOrigins.get(instance);
    if (captured) return captured;
    if (instance.origin) return String(instance.origin);
    const symOrigin = instance[Symbol.for("undici.client.origin")];
    if (symOrigin) return String(symOrigin);
    try {
      for (const sym of Object.getOwnPropertySymbols(instance)) {
        if (sym.description === "url" || sym.description === "origin") {
          const val = instance[sym];
          if (val instanceof URL) return val.origin;
          if (typeof val === "string" && /^https?:\/\//i.test(val)) return val;
        }
      }
    } catch (_) {
      // ignore symbol inspection errors
    }
    return "";
  }

  function extractUndiciTarget(input, opts, fallbackOrigin) {
    if (typeof input === "string" || input instanceof URL) {
      try {
        const u = new URL(String(input));
        return { host: u.hostname, path: u.pathname };
      } catch (_) {
        // relative path with origin in opts or fallbackOrigin
      }
    }
    if (input && typeof input === "object" && input.url) {
      try {
        const u = new URL(String(input.url));
        return { host: u.hostname, path: u.pathname };
      } catch (_) {
        // fall through
      }
    }
    const candidateOpts =
      input && typeof input === "object" && !(input instanceof URL) ? input : opts || {};
    const origin =
      (candidateOpts && candidateOpts.origin) ||
      (opts && opts.origin) ||
      fallbackOrigin ||
      "";
    const reqPath =
      (candidateOpts && candidateOpts.path) ||
      (opts && opts.path) ||
      (typeof input === "string" ? input : "/");
    if (origin) {
      try {
        const u = new URL(String(origin));
        return { host: u.hostname, path: String(reqPath || u.pathname || "/") };
      } catch (_) {
        // ignore malformed origin
      }
    }
    return null;
  }

  function patchDispatcherProto(proto) {
    if (!proto || typeof proto !== "object") return;
    for (const methodName of ["request", "stream", "pipeline", "dispatch"]) {
      const orig = proto[methodName];
      if (typeof orig !== "function" || orig[MEASURE_PATCHED]) continue;
      const wrapped = function undiciDispatcherCall(opts, ...rest) {
        try {
          const target = extractUndiciTarget(opts, rest[0], originOfDispatcher(this));
          if (target) checkWireTarget(target.host, target.path);
        } catch (_) {
          // Leave caller's request untouched.
        }
        return orig.call(this, opts, ...rest);
      };
      wrapped[MEASURE_PATCHED] = true;
      try {
        proto[methodName] = wrapped;
      } catch (_) {
        // ignore non-writable prototype method
      }
    }
  }

  function patchUndici(exported) {
    if (!exported || typeof exported !== "object") return;
    for (const fnName of ["request", "fetch", "stream", "pipeline"]) {
      const orig = exported[fnName];
      if (typeof orig !== "function" || orig[MEASURE_PATCHED]) continue;
      const wrapped = function undiciTopLevel(input, ...rest) {
        try {
          const target = extractUndiciTarget(input, rest[0], "");
          if (target) checkWireTarget(target.host, target.path);
        } catch (_) {
          // Malformed or relative URL is handled by undici itself.
        }
        return orig.call(this, input, ...rest);
      };
      wrapped[MEASURE_PATCHED] = true;
      try {
        exported[fnName] = wrapped;
      } catch (_) {
        // ignore frozen ESM namespace
      }
    }
    if (exported.Dispatcher && exported.Dispatcher.prototype) {
      patchDispatcherProto(exported.Dispatcher.prototype);
    }
    for (const clsName of ["Client", "Pool", "Agent", "BalancedPool"]) {
      const OrigCtor = exported[clsName];
      if (typeof OrigCtor !== "function") continue;
      if (OrigCtor.prototype) {
        patchDispatcherProto(OrigCtor.prototype);
      }
      if ((clsName === "Client" || clsName === "Pool") && !OrigCtor[MEASURE_PATCHED]) {
        const wrappedCtor = new Proxy(OrigCtor, {
          construct(target, argList, newTarget) {
            const instance = Reflect.construct(target, argList, newTarget);
            if (argList && argList.length > 0 && argList[0] != null) {
              undiciOrigins.set(instance, String(argList[0]));
            }
            return instance;
          },
        });
        wrappedCtor[MEASURE_PATCHED] = true;
        try {
          exported[clsName] = wrappedCtor;
        } catch (_) {
          // ignore frozen ESM namespace
        }
      }
    }
  }

  // --- ESM loader bridge & Module._load hook for SDK instrumentors and unseen SDKs --------

  globalThis[ESM_BRIDGE_KEY] = {
    onSdk(sdkName, nsObj) {
      try {
        if (Object.prototype.hasOwnProperty.call(SDK_INSTRUMENTORS, sdkName)) {
          instrumentSdk(sdkName, nsObj, null);
        }
      } catch (_) {
        write("failed");
      }
    },
    onInstrumentor(instPkg, nsObj) {
      try {
        if (Object.prototype.hasOwnProperty.call(INSTRUMENTOR_TO_SDK, instPkg)) {
          watchInstrumentorModule(INSTRUMENTOR_TO_SDK[instPkg], nsObj);
        }
      } catch (_) {
        write("failed");
      }
    },
    onUndici(nsObj) {
      try {
        patchUndici(nsObj);
      } catch (_) {
        write("failed");
      }
    },
    onUnseen(pkgName) {
      try {
        if (pkgName && UNSEEN_SDKS.has(pkgName) && !flaggedUnseenSdks.has(pkgName)) {
          flaggedUnseenSdks.add(pkgName);
          write(`unmeasured ${pkgName}, no instrumentor covers it`);
          markPartial();
        }
      } catch (_) {
        write("failed");
      }
    },
  };

  if (typeof nodeModule.register === "function") {
    const sdkNamesJson = JSON.stringify(Object.keys(SDK_INSTRUMENTORS));
    const instNamesJson = JSON.stringify(Object.keys(INSTRUMENTOR_TO_SDK));
    const unseenNamesJson = JSON.stringify([...UNSEEN_SDKS]);
    const esmLoaderSource = [
      `const SDK_NAMES = new Set(${sdkNamesJson});`,
      `const INST_NAMES = new Set(${instNamesJson});`,
      `const UNSEEN_NAMES = new Set(${unseenNamesJson});`,
      "function pkgOf(spec) {",
      "  if (typeof spec !== 'string' || !spec || spec.startsWith('.') || spec.startsWith('/') || spec.startsWith('node:') || spec.startsWith('file:')) return null;",
      "  const parts = spec.split('/');",
      "  return spec.startsWith('@') ? (parts.length >= 2 ? parts[0] + '/' + parts[1] : null) : parts[0];",
      "}",
      "export async function resolve(specifier, context, nextResolve) {",
      "  if (typeof specifier === 'string' && specifier.includes('__alk_esm_raw__=1')) {",
      "    return nextResolve(specifier, context);",
      "  }",
      "  const resolved = await nextResolve(specifier, context);",
      "  if (!resolved || !resolved.url || !resolved.url.startsWith('file:')) return resolved;",
      "  if (resolved.format === 'commonjs') return resolved;",
      "  if (SDK_NAMES.has(specifier)) {",
      "    const sep = resolved.url.includes('?') ? '&' : '?';",
      "    return { ...resolved, url: resolved.url + sep + '__alk_esm_sdk__=' + encodeURIComponent(specifier), shortCircuit: true };",
      "  }",
      "  const pkg = pkgOf(specifier);",
      "  if (pkg && INST_NAMES.has(pkg)) {",
      "    const sep = resolved.url.includes('?') ? '&' : '?';",
      "    return { ...resolved, url: resolved.url + sep + '__alk_esm_inst__=' + encodeURIComponent(pkg), shortCircuit: true };",
      "  }",
      "  if (pkg === 'undici' && specifier === 'undici') {",
      "    const sep = resolved.url.includes('?') ? '&' : '?';",
      "    return { ...resolved, url: resolved.url + sep + '__alk_esm_undici__=1', shortCircuit: true };",
      "  }",
      "  if (pkg && UNSEEN_NAMES.has(pkg)) {",
      "    const sep = resolved.url.includes('?') ? '&' : '?';",
      "    return { ...resolved, url: resolved.url + sep + '__alk_esm_unseen__=' + encodeURIComponent(pkg), shortCircuit: true };",
      "  }",
      "  return resolved;",
      "}",
      "export async function load(url, context, nextLoad) {",
      "  if (typeof url !== 'string' || !url.includes('__alk_esm_')) {",
      "    return nextLoad(url, context);",
      "  }",
      "  const parsed = new URL(url);",
      "  if (parsed.searchParams.has('__alk_esm_raw__')) {",
      "    parsed.searchParams.delete('__alk_esm_raw__');",
      "    return nextLoad(parsed.href, context);",
      "  }",
      "  const sdkName = parsed.searchParams.get('__alk_esm_sdk__');",
      "  const instPkg = parsed.searchParams.get('__alk_esm_inst__');",
      "  const unseenPkg = parsed.searchParams.get('__alk_esm_unseen__');",
      "  const isUndici = parsed.searchParams.has('__alk_esm_undici__');",
      "  if (!sdkName && !instPkg && !unseenPkg && !isUndici) {",
      "    return nextLoad(url, context);",
      "  }",
      "  parsed.searchParams.delete('__alk_esm_sdk__');",
      "  parsed.searchParams.delete('__alk_esm_inst__');",
      "  parsed.searchParams.delete('__alk_esm_unseen__');",
      "  parsed.searchParams.delete('__alk_esm_undici__');",
      "  const cleanUrl = parsed.href;",
      "  const loaded = await nextLoad(cleanUrl, context);",
      "  if (!loaded || loaded.format !== 'module') {",
      "    return loaded;",
      "  }",
      "  const rawText = typeof loaded.source === 'string' ? loaded.source : Buffer.from(loaded.source || '').toString('utf8');",
      "  if (unseenPkg) {",
      "    const prefix = 'globalThis[Symbol.for(\"alk.simulation_measure.esm\")]?.onUnseen(' + JSON.stringify(unseenPkg) + ');\\n';",
      "    return { format: 'module', source: prefix + rawText, shortCircuit: true };",
      "  }",
      "  const rawUrl = cleanUrl + (cleanUrl.includes('?') ? '&' : '?') + '__alk_esm_raw__=1';",
      "  const hasDefault = /\\bexport\\s+default\\b|\\bexport\\s*\\{[^}]*\\b(?:as\\s+)?default\\b/.test(rawText);",
      "  let hookCall;",
      "  if (sdkName) {",
      "    hookCall = 'globalThis[Symbol.for(\"alk.simulation_measure.esm\")]?.onSdk(' + JSON.stringify(sdkName) + ', Object.assign({}, __alk_ns));';",
      "  } else if (instPkg) {",
      "    hookCall = 'globalThis[Symbol.for(\"alk.simulation_measure.esm\")]?.onInstrumentor(' + JSON.stringify(instPkg) + ', __alk_ns);';",
      "  } else {",
      "    hookCall = 'globalThis[Symbol.for(\"alk.simulation_measure.esm\")]?.onUndici(__alk_ns);';",
      "  }",
      "  const lines = [",
      "    'import * as __alk_ns from ' + JSON.stringify(rawUrl) + ';',",
      "    hookCall,",
      "    'export * from ' + JSON.stringify(rawUrl) + ';',",
      "  ];",
      "  if (hasDefault) lines.push('export default __alk_ns.default;');",
      "  return { format: 'module', source: lines.join('\\n') + '\\n', shortCircuit: true };",
      "}",
    ].join("\n");
    try {
      nodeModule.register(
        `data:text/javascript;base64,${Buffer.from(esmLoaderSource, "utf8").toString("base64")}`,
        nodeUrl.pathToFileURL(__filename),
      );
    } catch (_) {
      // Older Node versions without ESM register() stay on CommonJS hooking.
    }
  }

  const originalLoad = nodeModule._load;
  if (typeof originalLoad === "function" && !originalLoad[MEASURE_PATCHED]) {
    const wrappedLoad = function _load(request, parent, isMain) {
      const exported = originalLoad.call(this, request, parent, isMain);
      try {
        if (typeof request === "string") {
          if (Object.prototype.hasOwnProperty.call(SDK_INSTRUMENTORS, request)) {
            instrumentSdk(request, exported, parent);
          } else if (Object.prototype.hasOwnProperty.call(INSTRUMENTOR_TO_SDK, request)) {
            watchInstrumentorModule(INSTRUMENTOR_TO_SDK[request], exported);
          } else {
            const pkg = packageNameOf(request);
            if (pkg === "undici") {
              patchUndici(exported);
            } else if (pkg && Object.prototype.hasOwnProperty.call(INSTRUMENTOR_TO_SDK, pkg)) {
              watchInstrumentorModule(INSTRUMENTOR_TO_SDK[pkg], exported);
            } else if (pkg && UNSEEN_SDKS.has(pkg) && !flaggedUnseenSdks.has(pkg)) {
              flaggedUnseenSdks.add(pkg);
              write(`unmeasured ${pkg}, no instrumentor covers it`);
              markPartial();
            } else if (path.isAbsolute(request)) {
              // Node's ESM commonjs translator invokes Module._load with the resolved absolute
              // filename (e.g., for CJS-only `undici`, CJS SDKs, or CJS instrumentors).
              const info = resolvedPackageInfo(request);
              if (info) {
                if (info.pkgName === "undici") {
                  patchUndici(exported);
                } else if (
                  Object.prototype.hasOwnProperty.call(INSTRUMENTOR_TO_SDK, info.pkgName)
                ) {
                  watchInstrumentorModule(INSTRUMENTOR_TO_SDK[info.pkgName], exported);
                } else if (
                  UNSEEN_SDKS.has(info.pkgName) &&
                  !flaggedUnseenSdks.has(info.pkgName)
                ) {
                  flaggedUnseenSdks.add(info.pkgName);
                  write(`unmeasured ${info.pkgName}, no instrumentor covers it`);
                  markPartial();
                } else if (
                  Object.prototype.hasOwnProperty.call(SDK_INSTRUMENTORS, info.pkgName) &&
                  isPackageMainFile(request, info)
                ) {
                  instrumentSdk(info.pkgName, exported, parent);
                }
              }
            } else if (parent && typeof parent.filename === "string") {
              const parentInfo = resolvedPackageInfo(parent.filename);
              if (
                parentInfo &&
                Object.prototype.hasOwnProperty.call(INSTRUMENTOR_TO_SDK, parentInfo.pkgName)
              ) {
                watchInstrumentorModule(INSTRUMENTOR_TO_SDK[parentInfo.pkgName], exported);
              }
            }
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
        !isInSdkSpan()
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
    if (pendingByScope.size > 0 || unackedBatches.size > 0) {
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

/** The ingest pair, taken out of the environment before any of the process's own code runs. */
function takeIngestPair(env) {
  const pair = { apiKey: env[INGEST_API_KEY], secretKey: env[INGEST_SECRET_KEY] };
  delete env[INGEST_API_KEY];
  delete env[INGEST_SECRET_KEY];
  return pair;
}

// The program lists of `tool_trace_node.cjs`, which hands on its own token by the same rules. A
// test keeps them equal. bun is left out: it does not load this hook, so it would keep the key.
const NODE_PROGRAMS = new Set(["node", "nodejs", "tsx", "ts-node"]);
const PACKAGE_MANAGER_PROGRAMS = new Set(["npm", "npx", "pnpm", "yarn"]);
const PACKAGE_MANAGER_FILES = new Set([
  "pnpm",
  "pnpm.cjs",
  "pnpm.js",
  "npm",
  "npm-cli.js",
  "yarn",
  "yarn.js",
  "yarn.cjs",
  "npx",
  "npx-cli.js",
  "corepack",
  "corepack.js",
]);
// Enough of a script to hold its first line and the whole of pnpm's shell form.
const SCRIPT_START_BYTES = 16384;
const SYSTEM_SHELLS = new Set([
  "/bin/sh",
  "/usr/bin/sh",
  "/bin/bash",
  "/usr/bin/bash",
  "/bin/dash",
  "/usr/bin/dash",
]);

/**
 * Hand the ingest pair to the Node processes and workers this one starts, whose own copy of the
 * hook takes it out of their environment in turn. The child must name this file in NODE_OPTIONS
 * and run a Node program from outside the project, or a script that such a program runs, as
 * `node_modules/.bin/tsx` is. A shell or a package manager gets it only from a package manager,
 * which is how `npm start` reaches the agent. Any other child is started as the caller asked,
 * without the pair.
 */
function passToNodeChildren({ apiKey, secretKey }) {
  const { accessSync, closeSync, existsSync, openSync, readSync, realpathSync } = fs;
  const pair = { [INGEST_API_KEY]: apiKey, [INGEST_SECRET_KEY]: secretKey };
  const real = (target) => {
    try {
      return realpathSync(target);
    } catch (_) {
      return null;
    }
  };
  const inside = (target, dir) => target === dir || target.startsWith(dir + path.sep);
  const hookFile = real(__filename);
  const nodeFile = real(process.execPath);
  const project = real(process.cwd());
  const mainFile = real(process.argv[1] || "");
  const ofPackageManager = (file) =>
    PACKAGE_MANAGER_FILES.has(path.basename(file).toLowerCase()) ||
    /[\\/](?:pnpm|npm|yarn|corepack)[\\/]/i.test(file);
  const isPackageManager = mainFile !== null && !inside(mainFile, project) && ofPackageManager(mainFile);

  function loadsThisHook(nodeOptions) {
    const words = String(nodeOptions || "").match(/(?:[^\s"]|"(?:\\.|[^"\\])*")+/g) || [];
    const plain = words.map((word) =>
      word.replace(/"((?:\\.|[^"\\])*)"/g, (_, quoted) => quoted.replace(/\\(.)/g, "$1")),
    );
    return plain.some((word, i) => {
      const [option, value] = word.split(/=(.*)/s);
      if (option === "--require" && value) return real(value) === hookFile;
      return ["--require", "-r"].includes(plain[i - 1]) && real(word) === hookFile;
    });
  }

  /** The file the child runs and whether it lies in the project, or null when it is missing. */
  function fileOf(file, options, env) {
    const cwd = path.resolve(options.cwd instanceof URL ? nodeUrl.fileURLToPath(options.cwd) : options.cwd || ".");
    const dirs = file.includes("/") ? ["."] : String(env.PATH || "").split(path.delimiter).filter(Boolean);
    for (const dir of dirs) {
      const named = path.resolve(cwd, dir, file);
      try {
        accessSync(named, fs.constants.X_OK);
      } catch (_) {
        continue;
      }
      const program = real(named);
      if (program === null) return null;
      const own = [project, cwd, real(cwd)].some(
        (one) => one !== null && (inside(named, one) || inside(program, one)),
      );
      return { program, own };
    }
    return null;
  }

  /** The program the child runs, or null when it is missing or lies in the project. */
  function programOf(file, options, env) {
    const found = fileOf(file, options, env);
    return found === null || found.own ? null : found.program;
  }

  const namesOf = (asked, program) => [asked, program].map((one) => path.basename(one).toLowerCase());
  const isNode = (asked, program) =>
    program === nodeFile || namesOf(asked, program).some((name) => NODE_PROGRAMS.has(name));

  /** The start of the file as text, or nothing when it cannot be read. */
  function startOf(file) {
    let opened;
    try {
      opened = openSync(file, "r");
      const start = Buffer.alloc(SCRIPT_START_BYTES);
      return start.toString("utf8", 0, readSync(opened, start, 0, start.length, 0));
    } catch (_) {
      return "";
    } finally {
      if (opened !== undefined) closeSync(opened);
    }
  }

  /**
   * Whether the file is a script that a Node program from outside the project runs, by its first
   * line. pnpm writes a package's command as a shell script that ends in `exec node`. A package
   * manager is such a script too, but it runs other programs, so it is never one here. The
   * Python hook's `_is_node_script` reads a script by the same rule.
   */
  function isNodeScript(file, options, env) {
    if (ofPackageManager(file)) return false;
    const text = startOf(file);
    const [, line = ""] = /^#!(.*)/.exec(text) || [];
    let [interpreter = "", ...rest] = line.trim().split(/\s+/);
    if (path.basename(interpreter) === "env") {
      interpreter = rest.find((word) => !word.startsWith("-") && !word.includes("=")) || "";
    } else if (SYSTEM_SHELLS.has(interpreter)) {
      const dir = path.dirname(file);
      const ofPnpm = path.basename(dir) === ".bin" && !existsSync(path.join(dir, "node"));
      interpreter = ofPnpm && /^\s*exec node\s/m.test(text) ? "node" : "";
    }
    if (!interpreter) return false;
    const program = programOf(interpreter, options, env);
    return program !== null && isNode(interpreter, program);
  }

  function mayHold(file, options, env, forked) {
    if (!loadsThisHook(env.NODE_OPTIONS)) return false;
    if (forked && !options.execPath) return true;
    if (options.shell && !forked) {
      if (!isPackageManager) return false;
      return options.shell === true || SYSTEM_SHELLS.has(programOf(String(options.shell), options, env));
    }
    const asked = String(forked ? options.execPath : file);
    const found = fileOf(asked, options, env);
    if (found === null) return false;
    const { program, own } = found;
    if (!own && isNode(asked, program)) return true;
    if (!own && isPackageManager) {
      const names = namesOf(asked, program);
      if (SYSTEM_SHELLS.has(program) || names.some((name) => PACKAGE_MANAGER_PROGRAMS.has(name))) return true;
    }
    return isNodeScript(program, options, env);
  }

  function withPair(env) {
    const copy = {};
    // Node itself passes on the values an env object inherits.
    for (const name in env) copy[name] = env[name];
    return Object.assign(copy, pair);
  }

  /** The caller's arguments, `(file[, args][, options][, callback])`, with the pair in `env`. */
  function handed(args, forked) {
    try {
      const second = args[1];
      const at = typeof second === "function" || (second && typeof second === "object" && !Array.isArray(second)) ? 1 : 2;
      const options = args[at] && typeof args[at] === "object" ? args[at] : {};
      const env = options.env || process.env;
      if (!mayHold(args[0], options, env, forked)) return args;
      const next = [...args];
      next.splice(at, typeof args[at] === "function" ? 0 : 1);
      while (next.length < at) next.push(undefined);
      next.splice(at, 0, { ...options, env: withPair(env) });
      return next;
    } catch (_) {
      write("failed");
      return args;
    }
  }

  for (const name of ["spawn", "spawnSync", "execFile", "execFileSync", "fork"]) {
    const original = childProcess[name];
    if (typeof original !== "function" || original[PATCHED]) continue;
    const passing = (run) =>
      function (...args) {
        return run.apply(this, handed(args, name === "fork"));
      };
    const own = Object.getOwnPropertyDescriptors(original);
    const promised = own[util.promisify.custom];
    if (promised) promised.value = passing(promised.value);
    childProcess[name] = Object.defineProperties(passing(original), { ...own, [PATCHED]: { value: true } });
  }

  const { SHARE_ENV, Worker: OriginalWorker } = workerThreads;
  workerThreads.Worker = class Worker extends OriginalWorker {
    constructor(file, options) {
      const own = options && options.env;
      const env = own || process.env;
      if (env === SHARE_ENV || !loadsThisHook(env.NODE_OPTIONS)) {
        super(file, options);
      } else if (own) {
        super(file, { ...options, env: withPair(env) });
      } else {
        // The worker copies this environment as it is made. Naming one in the options instead
        // would drop the process's own command-line options from the worker on Node 18.
        Object.assign(process.env, pair);
        try {
          super(file, options);
        } finally {
          for (const name of Object.keys(pair)) delete process.env[name];
        }
      }
    }
  };
  nodeModule.syncBuiltinESMExports();
}

function install(ingest) {
  const env = process.env;
  const { apiKey, secretKey } = ingest;
  if (env[MEASURE]) {
    if (env[MEASURE] === "traceai" && env[MEASURED_ENDPOINT]) {
      installMeasure(env, ingest);
      if (apiKey && secretKey) passToNodeChildren(ingest);
    }
    return;
  }
  const collector = destinations(env[TRACES_ENDPOINT]);
  if (collector === null) return;
  const hasPair = Boolean(apiKey && secretKey);
  if (hasPair && (!HEADER_VALUE.test(apiKey) || !HEADER_VALUE.test(secretKey))) {
    // Not a key: as a header it would fail the request or add one.
    write("failed");
    return;
  }
  const ours = hasPair
    ? [
        [AUTH_HEADERS[0], apiKey],
        [AUTH_HEADERS[1], secretKey],
      ]
    : AUTH_HEADERS.map((name) => [name, ""]);
  const pairs = hasPair ? readPairs(env.OTEL_RESOURCE_ATTRIBUTES) : null;
  const calls = hasPair && env[CALL_FILE] ? new CallWindows(env[CALL_FILE]) : null;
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
      if (!hasPair) {
        for (const name of AUTH_HEADERS) {
          request.headers.delete(name);
          request.headers.set(name, "");
        }
        return originalFetch.call(this, request);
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
    const originalSetHeader = req.setHeader;
    const originalGetHeaders = req.getHeaders;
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
    if (!hasPair) return;
    const originalWrite = req.write;
    const originalEnd = req.end;
    const chunks = [];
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

  // --- undici ------------------------------------------------------------------------------

  const UNDICI_AGENT_FILE = /[\\/]undici[\\/]lib[\\/](?:dispatcher[\\/])?agent\.js$/;
  const TRUST_OPTIONS = new Set(["rejectUnauthorized", "ca", "timeout"]);

  function privateField(object, description) {
    const key = Object.getOwnPropertySymbols(object).find((one) => one.description === description);
    return key === undefined ? undefined : object[key];
  }

  /**
   * Whether an undici Agent connects where the request says: the package's own class and pool
   * factory, and no connector, socket, DNS lookup or interceptor of the caller's. Like
   * `stockAgent`, any other may lead anywhere, so its request is never given the key.
   */
  function stockUndiciAgent(agent, Agent, stockFactory) {
    const options = privateField(agent, "options");
    if (agent.constructor !== Agent || !options || options.interceptors || options.socketPath) return false;
    if (typeof stockFactory !== "function" || privateField(agent, "factory") !== stockFactory) return false;
    return [options.connect, options.tls].every(
      (one) =>
        one === undefined ||
        one === null ||
        (typeof one === "object" && Object.keys(one).every((name) => TRUST_OPTIONS.has(name))),
    );
  }

  /** A streamed body, which is what undici's own `fetch` sends for any body: read whole, then marked. */
  async function* markedStream(body, markOf) {
    const chunks = [];
    for await (const chunk of body) chunks.push(Buffer.from(chunk));
    const bytes = Buffer.concat(chunks);
    yield markOf(bytes) ?? bytes;
  }

  /** The dispatch options with our key and marks. A request `fetch` already gave our key is kept. */
  function markedDispatch(opts) {
    const iterable = opts.headers && !Array.isArray(opts.headers) && opts.headers[Symbol.iterator];
    const headers = iterable ? Object.fromEntries(opts.headers) : opts.headers;
    if (!hasPair) return { ...opts, headers: withoutAuth(headers) };
    const valueOf = (name) =>
      headerEntries(headers).find(([one]) => String(one).toLowerCase() === name)?.[1];
    if (String(valueOf(AUTH_HEADERS[0])) === apiKey) return opts;
    const { body } = opts;
    try {
      const whole = typeof body === "string" || body instanceof Uint8Array;
      if (!whole && typeof body?.[Symbol.asyncIterator] !== "function") throw new TypeError("not a readable body");
      const swapped = withOurKey(headers);
      const markOf = (bytes) => mark(bytes, valueOf("content-type"), valueOf("content-encoding"));
      const marked = whole ? markOf(Buffer.from(body)) : markedStream(body, markOf);
      if (marked === null) return { ...opts, headers: swapped };
      const kept = Object.entries(swapped).filter(([name]) => name.toLowerCase() !== "content-length");
      return { ...opts, headers: Object.fromEntries(kept), body: marked };
    } catch (_) {
      write("failed");
      return { ...opts, headers: withoutAuth(headers) };
    }
  }

  function patchUndiciAgent(Agent) {
    const original = Agent.prototype.dispatch;
    if (typeof original !== "function" || original[PATCHED]) return;
    const stockFactory = privateField(new Agent(), "factory");
    const wrapped = function dispatch(opts, handler) {
      let sent = opts;
      try {
        const url = new URL(String(opts.origin));
        if (
          aimedAtUs(opts.method, url.protocol, url.hostname, url.port, opts.path) &&
          stockUndiciAgent(this, Agent, stockFactory)
        ) {
          sent = markedDispatch(opts);
          if (hasPair && (opts.maxRedirections || privateField(this, "maxRedirections"))) {
            sent = { ...sent, maxRedirections: 0 };
          }
        }
      } catch (_) {
        write("failed");
      }
      return original.call(this, sent, handler);
    };
    wrapped[PATCHED] = true;
    Agent.prototype.dispatch = wrapped;
  }

  const originalLoad = nodeModule._load;
  nodeModule._load = function _load(request, parent, isMain) {
    const loaded = originalLoad.apply(this, arguments);
    try {
      if (
        typeof loaded === "function" &&
        /(?:^|[\\/])agent(?:\.js)?$/.test(String(request)) &&
        UNDICI_AGENT_FILE.test(nodeModule._resolveFilename(request, parent, isMain))
      ) {
        patchUndiciAgent(loaded);
      }
    } catch (_) {
      write("failed");
    }
    return loaded;
  };

  patchRequest(http, "http:");
  patchRequest(https, "https:");
  // `import("http")` and `import { request } from "node:http"` read the ESM view of the module.
  nodeModule.syncBuiltinESMExports();
  if (hasPair) {
    write("applied");
    passToNodeChildren(ingest);
  }
}

const ingestPair = takeIngestPair(process.env);
try {
  install(ingestPair);
} catch (_) {
  write("failed");
}
