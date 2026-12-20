"""In-process world door preload and helpers for JavaScript/Node.js agents.

Implements a CommonJS Node.js preload script speaking the language-neutral HTTP
protocol (``POST /begin`` and ``POST /end`` on ``in_process_door.py``) using
Node.js built-in modules only, injected via ``NODE_OPTIONS=--require="..."``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

JS_DOOR_PRELOAD_FILENAME = "alk_world_door_preload.cjs"
JS_DOOR_BINDINGS_ENV = "ALK_WORLD_DOOR_JS_BINDINGS"


def _node_require_option(path: Path) -> str:
    """The NODE_OPTIONS entry that preloads ``path`` (matches process_runtime.py)."""
    quoted = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'--require="{quoted}"'


_JS_PRELOAD_SOURCE = r'''"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const Module = require("node:module");
const path = require("node:path");

const URL_BASE = String(process.env.ALK_WORLD_DOOR_URL || "").replace(/\/+$/, "");
const MARK_PATH = String(process.env.ALK_WORLD_DOOR_MARK || "").trim();
const ROUTE_MODE = Boolean(String(process.env.ALK_WORLD_DOOR_ROUTE || "").trim());
const TIMEOUT_MS = 35_000;
const CALL_EXECUTION_ID_HEADER = "X-ALK-Call-Execution-Id";
const MAX_JSON_DEPTH = 4;
const MAX_JSON_ITEMS = 32;
const MAX_JSON_STRING = 1024;
const MAX_JSON_BYTES = 16_384;
const UNRECORDED = Object.create(null);
const UNREACHED = new Set();

class ToolTimedOut extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolTimedOut";
  }
}

class ToolUnavailable extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolUnavailable";
  }
}

class ToolFailed extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolFailed";
  }
}

class ToolRefused extends Error {
  constructor(message) {
    super(message);
    this.name = "ToolRefused";
  }
}

function currentCallExecutionId() {
  const candidates = [
    String(process.env.FI_SIMULATION_CALL_FILE || "").trim(),
    String(process.env.ALK_CALL_EXECUTION_FILE || "").trim(),
  ];
  const tracePath = String(process.env.HARNESS_TOOL_TRACE || "").trim();
  if (tracePath) {
    candidates.push(
      path.join(path.dirname(path.dirname(tracePath)), "simulation_call_execution_id")
    );
  }
  for (const candidate of candidates) {
    if (!candidate) continue;
    try {
      const firstLine = fs.readFileSync(candidate, "utf8").split(/\r?\n/, 1)[0].trim();
      if (firstLine) return firstLine;
    } catch (_err) {
      continue;
    }
  }
  return null;
}

function isPlainObject(value) {
  if (value === null || typeof value !== "object") return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function boundJsonValue(value, depth, seen) {
  if (value === undefined || value === null) return null;
  const t = typeof value;
  if (t === "boolean") return value;
  if (t === "number") return Number.isFinite(value) ? value : String(value);
  if (t === "bigint") return String(value);
  if (t === "string") {
    return value.length > MAX_JSON_STRING
      ? value.slice(0, MAX_JSON_STRING) + "...[truncated]"
      : value;
  }
  if (t === "function") return `[Function ${value.name || "anonymous"}]`;
  if (t === "symbol") return String(value);
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? "[Invalid Date]" : value.toISOString();
  }
  if (value instanceof Error) {
    return formatError(value);
  }
  if (Buffer.isBuffer(value)) {
    return `[Buffer length=${value.length}]`;
  }
  if (seen.has(value)) return "[Circular]";
  if (depth >= MAX_JSON_DEPTH) {
    return Array.isArray(value) ? `[Array(${value.length})]` : "[Object]";
  }
  if (Array.isArray(value)) {
    seen.add(value);
    const out = [];
    const limit = Math.min(value.length, MAX_JSON_ITEMS);
    for (let i = 0; i < limit; i += 1) {
      out.push(boundJsonValue(value[i], depth + 1, seen));
    }
    if (value.length > limit) {
      out.push(`...(${value.length - limit} more)`);
    }
    seen.delete(value);
    return out;
  }
  if (!isPlainObject(value)) {
    const tag = value.constructor && value.constructor.name ? value.constructor.name : "Object";
    return `[Object ${tag}]`;
  }
  seen.add(value);
  const out = {};
  const keys = Object.keys(value);
  const limit = Math.min(keys.length, MAX_JSON_ITEMS);
  for (let i = 0; i < limit; i += 1) {
    const k = keys[i];
    out[k] = boundJsonValue(value[k], depth + 1, seen);
  }
  if (keys.length > limit) {
    out._truncated_keys = keys.length - limit;
  }
  seen.delete(value);
  return out;
}

function safeJsonValue(value) {
  try {
    const bounded = boundJsonValue(value, 0, new Set());
    const encoded = JSON.stringify(bounded);
    if (encoded && encoded.length > MAX_JSON_BYTES) {
      return { _truncated: true, bytes: encoded.length };
    }
    return bounded;
  } catch (_err) {
    return "[Unserializable]";
  }
}

function serializeArguments(args) {
  if (args.length === 1 && isPlainObject(args[0])) {
    const val = safeJsonValue(args[0]);
    return isPlainObject(val) ? val : { arg0: val };
  }
  const named = {};
  const limit = Math.min(args.length, MAX_JSON_ITEMS);
  for (let i = 0; i < limit; i += 1) {
    named[`arg${i}`] = safeJsonValue(args[i]);
  }
  if (args.length > limit) {
    named._truncated_args = args.length - limit;
  }
  return named;
}

function formatError(err) {
  if (err && typeof err === "object") {
    const name = err.name || "Error";
    const msg = err.message || String(err);
    return `${name}: ${msg}`.slice(0, 2000);
  }
  return String(err).slice(0, 2000);
}

function delayMs(answer) {
  const raw = Number((answer && answer.delay_seconds) || 0);
  if (!Number.isFinite(raw) || raw <= 0) return 0;
  return Math.min(raw, 30) * 1000;
}

function sleepAsync(ms) {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function sleepSync(ms) {
  if (ms <= 0) return;
  try {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, Math.ceil(ms));
  } catch (_err) {
    const end = Date.now() + ms;
    while (Date.now() < end) {
      // fallback busy wait
    }
  }
}

function heldError(decision) {
  const mode = String((decision && decision.mode) || "");
  const detail = String((decision && decision.detail) || "");
  if (mode.startsWith("timeout")) {
    return new ToolTimedOut("the request timed out");
  }
  if (decision && decision.outcome === "refused") {
    return new ToolRefused(`refused (${decision.status}): ${detail}`);
  }
  if (mode === "unavailable") {
    return new ToolUnavailable("the service is unavailable (503)");
  }
  return new ToolFailed(`error ${decision ? decision.status : ""}: ${detail}`);
}

function postJsonAsync(endpoint, body) {
  if (!URL_BASE) return Promise.resolve(null);
  return new Promise((resolve) => {
    try {
      const target = new URL(URL_BASE + endpoint);
      const payload = Buffer.from(JSON.stringify(body), "utf8");
      const headers = {
        "content-type": "application/json",
        "content-length": String(payload.length),
      };
      if (typeof body.call_execution_id === "string" && body.call_execution_id.trim()) {
        headers[CALL_EXECUTION_ID_HEADER] = body.call_execution_id.trim();
      }
      const transport = target.protocol === "https:" ? https : http;
      const req = transport.request(
        target,
        { method: "POST", headers, timeout: TIMEOUT_MS },
        (res) => {
          const chunks = [];
          res.on("data", (c) => chunks.push(c));
          res.on("end", () => {
            if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
              resolve(null);
              return;
            }
            try {
              const raw = Buffer.concat(chunks).toString("utf8") || "{}";
              const parsed = JSON.parse(raw);
              resolve(parsed && typeof parsed === "object" ? parsed : null);
            } catch (_err) {
              resolve(null);
            }
          });
        }
      );
      req.on("timeout", () => {
        req.destroy();
        resolve(null);
      });
      req.on("error", () => resolve(null));
      req.write(payload);
      req.end();
    } catch (_err) {
      resolve(null);
    }
  });
}

const SYNC_WORKER_SCRIPT = [
  "const fs=require('node:fs'),http=require('node:http'),https=require('node:https');",
  "const cfg=JSON.parse(fs.readFileSync(0,'utf8'));",
  "const target=new URL(cfg.url);",
  "const data=Buffer.from(cfg.body,'utf8');",
  "const transport=target.protocol==='https:'?https:http;",
  "const req=transport.request(target,{method:'POST',headers:cfg.headers,timeout:cfg.timeout},(res)=>{",
  "const c=[];res.on('data',(d)=>c.push(d));",
  "res.on('end',()=>{if(!res.statusCode||res.statusCode<200||res.statusCode>=300){process.exit(1);}process.stdout.write(Buffer.concat(c).toString('utf8')||'{}');});",
  "});",
  "req.on('timeout',()=>{req.destroy();process.exit(1);});",
  "req.on('error',()=>{process.exit(1);});",
  "req.write(data);req.end();",
].join("");

function postJsonSync(endpoint, body) {
  if (!URL_BASE) return null;
  try {
    const serialized = JSON.stringify(body);
    const headers = {
      "content-type": "application/json",
      "content-length": String(Buffer.byteLength(serialized, "utf8")),
    };
    if (typeof body.call_execution_id === "string" && body.call_execution_id.trim()) {
      headers[CALL_EXECUTION_ID_HEADER] = body.call_execution_id.trim();
    }
    const res = childProcess.spawnSync(
      process.execPath,
      ["-e", SYNC_WORKER_SCRIPT],
      {
        input: JSON.stringify({
          url: URL_BASE + endpoint,
          body: serialized,
          headers,
          timeout: TIMEOUT_MS,
        }),
        encoding: "utf8",
        timeout: TIMEOUT_MS + 2000,
        env: { ...process.env, NODE_OPTIONS: "" },
      }
    );
    if (res.status !== 0 || !res.stdout) return null;
    const parsed = JSON.parse(res.stdout);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (_err) {
    return null;
  }
}

function buildBeginBody(toolName, args) {
  const missed = UNRECORDED[toolName] || 0;
  delete UNRECORDED[toolName];
  const body = { name: toolName, arguments: serializeArguments(args) };
  if (missed > 0) body.unrecorded = missed;
  const callId = currentCallExecutionId();
  if (callId) body.call_execution_id = callId;
  return { body, missed };
}

function recordMissed(toolName, missed) {
  UNRECORDED[toolName] = (UNRECORDED[toolName] || 0) + missed + 1;
}

function isGeneratorFunction(fn) {
  const ctorName = fn && fn.constructor ? fn.constructor.name : "";
  return ctorName === "GeneratorFunction" || ctorName === "AsyncGeneratorFunction";
}

function isClassFunction(fn) {
  if (typeof fn !== "function") return false;
  try {
    return /^\s*class\b/.test(Function.prototype.toString.call(fn));
  } catch (_err) {
    return false;
  }
}

function copyFunctionMetadata(wrapped, fn, fallbackName) {
  try {
    Object.defineProperty(wrapped, "name", {
      value: fn.name || fallbackName,
      configurable: true,
    });
  } catch (_err) {
    // ignore metadata copy errors
  }
  try {
    Object.defineProperty(wrapped, "length", {
      value: fn.length,
      configurable: true,
    });
  } catch (_err) {
    // ignore metadata copy errors
  }
}

function runAsyncThroughDoor(toolName, fn, thisArg, args) {
  return (async () => {
    const { body, missed } = buildBeginBody(toolName, args);
    const decision = await postJsonAsync("/begin", body);
    if (decision === null) {
      recordMissed(toolName, missed);
    } else if (decision.run === false) {
      if (decision.mode === "timeout_before_commit") {
        await sleepAsync(delayMs(decision));
      }
      throw heldError(decision);
    }
    const callId = String((decision && decision.id) || "");
    let result;
    try {
      result = await fn.apply(thisArg, args);
    } catch (err) {
      if (callId) {
        await postJsonAsync("/end", { id: callId, ok: false, error: formatError(err) });
      }
      throw err;
    }
    if (callId) {
      const answer = await postJsonAsync("/end", {
        id: callId,
        ok: true,
        result: safeJsonValue(result),
      });
      if (answer && answer.lost) {
        await sleepAsync(delayMs(answer));
        throw new ToolTimedOut("the request timed out");
      }
    }
    return result;
  })();
}

function door(toolName, fn) {
  if (
    typeof fn !== "function" ||
    fn.__alk_world_door__ ||
    isGeneratorFunction(fn) ||
    isClassFunction(fn)
  ) {
    return fn;
  }
  const isAsyncFn = fn.constructor && fn.constructor.name === "AsyncFunction";
  if (isAsyncFn) {
    const wrappedAsync = function alkDoorAsync(...args) {
      return runAsyncThroughDoor(toolName, fn, this, args);
    };
    copyFunctionMetadata(wrappedAsync, fn, toolName);
    wrappedAsync.__alk_world_door__ = true;
    return wrappedAsync;
  }

  let seenThenable = false;
  const wrapped = function alkDoor(...args) {
    if (seenThenable) {
      return runAsyncThroughDoor(toolName, fn, this, args);
    }
    const { body, missed } = buildBeginBody(toolName, args);
    const decision = postJsonSync("/begin", body);
    if (decision === null) {
      recordMissed(toolName, missed);
    } else if (decision.run === false) {
      if (decision.mode === "timeout_before_commit") {
        sleepSync(delayMs(decision));
      }
      throw heldError(decision);
    }
    const callId = String((decision && decision.id) || "");
    let result;
    try {
      result = fn.apply(this, args);
    } catch (err) {
      if (callId) {
        postJsonSync("/end", { id: callId, ok: false, error: formatError(err) });
      }
      throw err;
    }
    if (result && typeof result.then === "function") {
      seenThenable = true;
      return result.then(
        async (resolved) => {
          if (callId) {
            const answer = await postJsonAsync("/end", {
              id: callId,
              ok: true,
              result: safeJsonValue(resolved),
            });
            if (answer && answer.lost) {
              await sleepAsync(delayMs(answer));
              throw new ToolTimedOut("the request timed out");
            }
          }
          return resolved;
        },
        async (err) => {
          if (callId) {
            await postJsonAsync("/end", {
              id: callId,
              ok: false,
              error: formatError(err),
            });
          }
          throw err;
        }
      );
    }
    if (callId) {
      const answer = postJsonSync("/end", {
        id: callId,
        ok: true,
        result: safeJsonValue(result),
      });
      if (answer && answer.lost) {
        sleepSync(delayMs(answer));
        throw new ToolTimedOut("the request timed out");
      }
    }
    return result;
  };
  copyFunctionMetadata(wrapped, fn, toolName);
  wrapped.__alk_world_door__ = true;
  return wrapped;
}

function loadBindings() {
  const raw = String(process.env.ALK_WORLD_DOOR_JS_BINDINGS || "").trim();
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch (_err) {
    return [];
  }
}

function writeMarkOnce() {
  if (!MARK_PATH || writeMarkOnce.done) return;
  try {
    fs.writeFileSync(MARK_PATH, "ok\n", "utf8");
    writeMarkOnce.done = true;
  } catch (_err) {
    // ignore mark write failures
  }
}
writeMarkOnce.done = false;

function matchesBindingModule(request, normResolved, modSpec) {
  if (!modSpec) return false;
  const isBarePackage =
    !modSpec.startsWith(".") &&
    !path.isAbsolute(modSpec) &&
    !modSpec.includes("/") &&
    !modSpec.includes("\\");
  if (isBarePackage) {
    return request === modSpec;
  }
  const normMod = path.isAbsolute(modSpec)
    ? path.resolve(modSpec)
    : path.resolve(process.cwd(), modSpec);
  if (normResolved === normMod) return true;
  if (!path.extname(normMod)) {
    for (const ext of [".js", ".cjs", ".mjs"]) {
      if (normResolved === normMod + ext) return true;
    }
  }
  return false;
}

function patchExport(exportsObj, exportPath, toolName, resolvedFilename) {
  try {
    if (!exportPath) {
      if (
        typeof exportsObj !== "function" ||
        isGeneratorFunction(exportsObj) ||
        isClassFunction(exportsObj)
      ) {
        return { value: exportsObj, wrapped: false };
      }
      const wrappedFn = door(toolName, exportsObj);
      if (resolvedFilename && Module._cache && Module._cache[resolvedFilename]) {
        const mod = Module._cache[resolvedFilename];
        if (mod && mod.exports === exportsObj) {
          try {
            mod.exports = wrappedFn;
          } catch (_err) {
            // ignore non-writable cache entry
          }
        }
      }
      return { value: wrappedFn, wrapped: Boolean(wrappedFn.__alk_world_door__) };
    }
    if (!exportsObj || (typeof exportsObj !== "object" && typeof exportsObj !== "function")) {
      return { value: exportsObj, wrapped: false };
    }
    const parts = String(exportPath).split(".").filter(Boolean);
    if (parts.length === 0) return { value: exportsObj, wrapped: false };
    let owner = exportsObj;
    for (let i = 0; i < parts.length - 1; i += 1) {
      owner = owner && owner[parts[i]];
      if (!owner || (typeof owner !== "object" && typeof owner !== "function")) {
        return { value: exportsObj, wrapped: false };
      }
    }
    const leaf = parts[parts.length - 1];
    const current = owner[leaf];
    if (
      typeof current !== "function" ||
      isGeneratorFunction(current) ||
      isClassFunction(current)
    ) {
      return { value: exportsObj, wrapped: false };
    }
    const wrappedFn = door(toolName, current);
    const desc = Object.getOwnPropertyDescriptor(owner, leaf);
    if (desc) {
      if (desc.writable) {
        owner[leaf] = wrappedFn;
        return { value: exportsObj, wrapped: true };
      }
      if (desc.configurable) {
        Object.defineProperty(owner, leaf, {
          value: wrappedFn,
          enumerable: Boolean(desc.enumerable),
          configurable: true,
          writable: true,
        });
        return { value: exportsObj, wrapped: true };
      }
      UNREACHED.add(toolName);
      return { value: exportsObj, wrapped: false };
    }
    owner[leaf] = wrappedFn;
    return { value: exportsObj, wrapped: true };
  } catch (_err) {
    UNREACHED.add(toolName);
    return { value: exportsObj, wrapped: false };
  }
}

function installHook() {
  globalThis.__alk_world_door__ = door;
  globalThis.__alk_world_door_unreached__ = UNREACHED;
  globalThis.__alk_world_door_errors__ = {
    ToolTimedOut,
    ToolUnavailable,
    ToolFailed,
    ToolRefused,
  };
  const bindings = loadBindings();
  if (bindings.length > 0 && !Module._alkWorldDoorPatched) {
    const originalLoad = Module._load;
    Module._load = function alkWorldDoorLoad(request, parent, isMain) {
      let loaded = originalLoad.apply(this, arguments);
      let resolved = "";
      try {
        resolved = Module._resolveFilename(request, parent, isMain);
      } catch (_err) {
        resolved = String(request || "");
      }
      const normResolved = resolved ? path.resolve(resolved) : "";
      for (const binding of bindings) {
        if (!binding || typeof binding !== "object") continue;
        const modSpec = String(binding.module || "").trim();
        const toolName = String(binding.tool || "").trim();
        if (!modSpec || !toolName) continue;
        if (!matchesBindingModule(request, normResolved, modSpec)) continue;
        const outcome = patchExport(loaded, binding.export || "", toolName, resolved);
        loaded = outcome.value;
        if (outcome.wrapped) {
          writeMarkOnce();
        } else if (ROUTE_MODE && UNREACHED.has(toolName)) {
          throw new ToolUnavailable(
            `world door could not wrap bound tool "${toolName}"`
          );
        }
      }
      return loaded;
    };
    Module._alkWorldDoorPatched = true;
  } else if (bindings.length === 0) {
    writeMarkOnce();
  }
}

installHook();
module.exports = {
  door,
  ToolTimedOut,
  ToolUnavailable,
  ToolFailed,
  ToolRefused,
};
'''


def render_js_door_preload() -> str:
    """Return the self-contained CommonJS Node.js world-door preload source."""
    return _JS_PRELOAD_SOURCE


def write_js_door_preload(
    directory: Path,
    bindings: Sequence[Mapping[str, str]],
    *,
    door_url: str,
    mark_path: Path | None = None,
    route_mode: bool = False,
    existing_node_options: str | None = None,
) -> dict[str, str]:
    """Write ``alk_world_door_preload.cjs`` and return Node env vars to activate it."""
    directory.mkdir(parents=True, exist_ok=True)
    preload_path = (directory / JS_DOOR_PRELOAD_FILENAME).resolve()
    preload_path.write_text(render_js_door_preload(), encoding="utf-8")
    require_flag = _node_require_option(preload_path)
    base_options = (
        os.environ.get("NODE_OPTIONS", "")
        if existing_node_options is None
        else existing_node_options
    ).strip()
    node_options = f"{base_options} {require_flag}".strip() if base_options else require_flag
    env = {
        "NODE_OPTIONS": node_options,
        "ALK_WORLD_DOOR_URL": door_url.rstrip("/"),
        JS_DOOR_BINDINGS_ENV: json.dumps(
            [
                {
                    "module": str(item.get("module") or ""),
                    "export": str(item.get("export") or ""),
                    "tool": str(item.get("tool") or ""),
                }
                for item in bindings
            ],
            separators=(",", ":"),
        ),
    }
    if mark_path is not None:
        env["ALK_WORLD_DOOR_MARK"] = str(mark_path)
    if route_mode:
        env["ALK_WORLD_DOOR_ROUTE"] = "1"
    return env
