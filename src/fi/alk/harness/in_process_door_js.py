"""In-process world door preload and helpers for JavaScript/Node.js agents.

Implements a CommonJS Node.js preload script speaking the language-neutral HTTP
protocol (``POST /begin`` and ``POST /end`` on ``in_process_door.py``) using
Node.js built-in modules only, injected via ``NODE_OPTIONS=--require="..."``.

CommonJS ``Module._load`` wraps bound exports at module load time; functions
captured inside a module's own private closure before ``module.exports`` is
returned are not intercepted by this preload.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from .process_runtime import _node_require_option

JS_DOOR_PRELOAD_FILENAME = "alk_world_door_preload.cjs"
JS_DOOR_BINDINGS_ENV = "ALK_WORLD_DOOR_JS_BINDINGS"
JS_DOOR_FAIL_CLOSED_ENV = "ALK_WORLD_DOOR_JS_FAIL_CLOSED"
JS_DOOR_ROOT_ENV = "ALK_WORLD_DOOR_JS_ROOT"


_JS_PRELOAD_SOURCE = r'''"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const Module = require("node:module");
const path = require("node:path");

const URL_BASE = String(process.env.ALK_WORLD_DOOR_URL || "").replace(/\/+$/, "");
const MARK_PATH = String(process.env.ALK_WORLD_DOOR_MARK || "").trim();
const ROUTE_ENV = String(process.env.ALK_WORLD_DOOR_ROUTE || "").trim();
const FAIL_CLOSED = /^(1|true|yes)$/i.test(
  String(process.env.ALK_WORLD_DOOR_JS_FAIL_CLOSED || "").trim()
);
const AGENT_ROOT = String(process.env.ALK_WORLD_DOOR_JS_ROOT || "").trim()
  ? path.resolve(String(process.env.ALK_WORLD_DOOR_JS_ROOT).trim())
  : process.cwd();
const TIMEOUT_MS = 35_000;
const CALL_EXECUTION_ID_HEADER = "X-ALK-Call-Execution-Id";
const MAX_ARG_JSON_DEPTH = 4;
const MAX_ARG_JSON_ITEMS = 32;
const MAX_ARG_JSON_STRING = 1024;
const MAX_ARG_JSON_BYTES = 16_384;
const MAX_RESULT_BYTES = 1_048_576;
const UNRECORDED = Object.create(null);
const UNREACHED = new Set();
const BUILTINS = new Set(Module.builtinModules || []);
const PROXY_TARGET = new WeakMap();
const PROXY_RAW_FN = new WeakMap();
const TRANSPILED_ASYNC_CALL_RE =
  /^(?:\/\*[\s\S]*?\*\/\s*)*(?:(?:\(\s*0\s*,\s*)?(?:[A-Za-z_$][\w$]*\s*\.\s*)?(?:__awaiter|__async|_asyncToGenerator|_async_to_generator)\s*\)?)\s*\(/;
const SKIP_FUNCTION_META_KEYS = new Set([
  "name",
  "length",
  "prototype",
  "arguments",
  "caller",
  "__alk_world_door__",
]);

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

function boundArgValue(value, depth, seen) {
  if (value === undefined || value === null) return null;
  const t = typeof value;
  if (t === "boolean") return value;
  if (t === "number") return Number.isFinite(value) ? value : String(value);
  if (t === "bigint") return String(value);
  if (t === "string") {
    return value.length > MAX_ARG_JSON_STRING
      ? value.slice(0, MAX_ARG_JSON_STRING) + "...[truncated]"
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
  if (depth >= MAX_ARG_JSON_DEPTH) {
    return Array.isArray(value) ? `[Array(${value.length})]` : "[Object]";
  }
  if (Array.isArray(value)) {
    seen.add(value);
    const out = [];
    const limit = Math.min(value.length, MAX_ARG_JSON_ITEMS);
    for (let i = 0; i < limit; i += 1) {
      out.push(boundArgValue(value[i], depth + 1, seen));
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
  const limit = Math.min(keys.length, MAX_ARG_JSON_ITEMS);
  for (let i = 0; i < limit; i += 1) {
    const k = keys[i];
    out[k] = boundArgValue(value[k], depth + 1, seen);
  }
  if (keys.length > limit) {
    out._truncated_keys = keys.length - limit;
  }
  seen.delete(value);
  return out;
}

function safeArgJsonValue(value) {
  try {
    const bounded = boundArgValue(value, 0, new Set());
    const encoded = JSON.stringify(bounded);
    if (encoded && encoded.length > MAX_ARG_JSON_BYTES) {
      return { _truncated: true, bytes: encoded.length };
    }
    return bounded;
  } catch (_err) {
    return "[Unserializable]";
  }
}

function serializeResult(value) {
  if (value === undefined) return null;
  const ancestors = [];
  try {
    const encoded = JSON.stringify(value, function resultReplacer(_key, val) {
      if (typeof val === "bigint") return String(val);
      if (typeof val === "symbol") return String(val);
      if (typeof val === "function") return String(val);
      if (typeof val === "number" && !Number.isFinite(val)) return String(val);
      if (val instanceof Error) return formatError(val);
      if (val instanceof RegExp) return String(val);
      if (val !== null && typeof val === "object") {
        while (ancestors.length > 0 && ancestors[ancestors.length - 1] !== this) {
          ancestors.pop();
        }
        if (ancestors.includes(val)) {
          return "[Circular]";
        }
        ancestors.push(val);
      }
      return val;
    });
    if (encoded === undefined) return null;
    const byteLength = Buffer.byteLength(encoded, "utf8");
    if (byteLength > MAX_RESULT_BYTES) {
      return { _truncated: true, bytes: byteLength };
    }
    return JSON.parse(encoded);
  } catch (_err) {
    try {
      const fallback = String(value);
      return fallback.length > MAX_RESULT_BYTES
        ? fallback.slice(0, MAX_RESULT_BYTES) + "...[truncated]"
        : fallback;
    } catch (_strErr) {
      return "[Unserializable]";
    }
  }
}

function extractParameterNames(fn) {
  if (typeof fn !== "function") return [];
  let src;
  try {
    src = Function.prototype.toString.call(fn);
  } catch (_err) {
    return [];
  }
  if (!src || /\{\s*\[native code\]\s*\}$/.test(src)) return [];
  let i = 0;
  const len = src.length;
  const skipSpaceAndComments = () => {
    while (i < len) {
      if (/\s/.test(src[i])) {
        i += 1;
      } else if (src[i] === "/" && src[i + 1] === "/") {
        i += 2;
        while (i < len && src[i] !== "\n" && src[i] !== "\r") i += 1;
      } else if (src[i] === "/" && src[i + 1] === "*") {
        i += 2;
        while (i + 1 < len && !(src[i] === "*" && src[i + 1] === "/")) i += 1;
        i = Math.min(i + 2, len);
      } else {
        break;
      }
    }
  };
  skipSpaceAndComments();
  const rest = src.slice(i);
  const singleArrow = rest.match(/^(?:async\s+)?([A-Za-z_$][\w$]*)\s*=>/);
  if (singleArrow) {
    return [singleArrow[1]];
  }
  let openIdx = -1;
  while (i < len) {
    skipSpaceAndComments();
    if (i >= len) break;
    const ch = src[i];
    if (ch === "(") {
      openIdx = i;
      break;
    }
    if (ch === "{" || (ch === "=" && src[i + 1] === ">")) break;
    i += 1;
  }
  if (openIdx === -1) return [];
  const parts = [];
  let cur = "";
  let depth = 0;
  let quote = null;
  let escaped = false;
  let closed = false;
  for (i = openIdx + 1; i < len; i += 1) {
    const ch = src[i];
    const next = i + 1 < len ? src[i + 1] : "";
    if (quote) {
      cur += ch;
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === "/" && next === "/") {
      i += 1;
      while (i + 1 < len && src[i + 1] !== "\n" && src[i + 1] !== "\r") i += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 1;
      while (i + 2 < len && !(src[i + 1] === "*" && src[i + 2] === "/")) i += 1;
      i += 2;
      cur += " ";
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      cur += ch;
      continue;
    }
    if (ch === "(" || ch === "[" || ch === "{") {
      depth += 1;
      cur += ch;
    } else if (ch === ")" || ch === "]" || ch === "}") {
      if (depth === 0 && ch === ")") {
        closed = true;
        break;
      }
      depth -= 1;
      cur += ch;
    } else if (ch === "," && depth === 0) {
      parts.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  if (!closed) return [];
  if (cur.trim()) parts.push(cur.trim());
  return parts.map((p) => {
    if (!p || p.startsWith("...")) return null;
    const m = p.match(/^([A-Za-z_$][\w$]*)(?:\s*=[\s\S]*)?$/);
    return m ? m[1] : null;
  });
}

function serializeArguments(args, paramNames) {
  if (args.length === 1 && isPlainObject(args[0])) {
    const val = safeArgJsonValue(args[0]);
    const key = (paramNames && paramNames[0]) || "arg0";
    return isPlainObject(val) ? val : { [key]: val };
  }
  const named = {};
  const limit = Math.min(args.length, MAX_ARG_JSON_ITEMS);
  for (let i = 0; i < limit; i += 1) {
    const key = (paramNames && paramNames[i]) || `arg${i}`;
    named[key] = safeArgJsonValue(args[i]);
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
  const status =
    decision && decision.status !== undefined && decision.status !== null
      ? String(decision.status)
      : "";
  if (mode.startsWith("timeout")) {
    return new ToolTimedOut("the request timed out");
  }
  if (decision && decision.outcome === "refused") {
    return new ToolRefused(`refused (${status}): ${detail}`);
  }
  if (mode === "unavailable") {
    return new ToolUnavailable("the service is unavailable (503)");
  }
  return new ToolFailed(`error ${status}: ${detail}`);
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

function buildBeginBody(toolName, args, paramNames) {
  const missed = UNRECORDED[toolName] || 0;
  delete UNRECORDED[toolName];
  const body = { name: toolName, arguments: serializeArguments(args, paramNames) };
  if (missed > 0) body.unrecorded = missed;
  const callId = currentCallExecutionId();
  if (callId) body.call_execution_id = callId;
  return { body, missed };
}

function recordMissed(toolName, missed) {
  UNRECORDED[toolName] = (UNRECORDED[toolName] || 0) + missed + 1;
}

function isGeneratorFunction(fn) {
  const raw = PROXY_TARGET.get(fn) || PROXY_RAW_FN.get(fn) || fn;
  const ctorName = raw && raw.constructor ? raw.constructor.name : "";
  return ctorName === "GeneratorFunction" || ctorName === "AsyncGeneratorFunction";
}

function isClassFunction(fn) {
  if (typeof fn !== "function") return false;
  const raw = PROXY_TARGET.get(fn) || PROXY_RAW_FN.get(fn) || fn;
  try {
    return /^\s*class\b/.test(Function.prototype.toString.call(raw));
  } catch (_err) {
    return false;
  }
}

function skipJsTrivia(src, startIdx) {
  let i = startIdx;
  const len = src.length;
  while (i < len) {
    if (/\s/.test(src[i])) {
      i += 1;
    } else if (src[i] === "/" && src[i + 1] === "/") {
      i += 2;
      while (i < len && src[i] !== "\n" && src[i] !== "\r") i += 1;
    } else if (src[i] === "/" && src[i + 1] === "*") {
      i += 2;
      while (i + 1 < len && !(src[i] === "*" && src[i + 1] === "/")) i += 1;
      i = Math.min(i + 2, len);
    } else {
      break;
    }
  }
  return i;
}

function extractTopLevelBody(src) {
  if (!src || /\{\s*\[native code\]\s*\}$/.test(src)) return "";
  let i = skipJsTrivia(src, 0);
  const len = src.length;
  const singleArrow = src.slice(i).match(/^(?:async\s+)?[A-Za-z_$][\w$]*\s*=>/);
  if (singleArrow) {
    return src.slice(skipJsTrivia(src, i + singleArrow[0].length));
  }
  let openIdx = -1;
  while (i < len) {
    i = skipJsTrivia(src, i);
    if (i >= len) break;
    const ch = src[i];
    if (ch === "(") {
      openIdx = i;
      break;
    }
    if (ch === "[") {
      let bracketDepth = 1;
      i += 1;
      while (i < len && bracketDepth > 0) {
        if (src[i] === "[") bracketDepth += 1;
        else if (src[i] === "]") bracketDepth -= 1;
        i += 1;
      }
      continue;
    }
    if (ch === "{" || (ch === "=" && src[i + 1] === ">")) return "";
    i += 1;
  }
  if (openIdx === -1) return "";
  let depth = 0;
  let quote = null;
  let escaped = false;
  let closeIdx = -1;
  for (i = openIdx + 1; i < len; i += 1) {
    const ch = src[i];
    const next = i + 1 < len ? src[i + 1] : "";
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === "/" && next === "/") {
      i += 1;
      while (i + 1 < len && src[i + 1] !== "\n" && src[i + 1] !== "\r") i += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 1;
      while (i + 2 < len && !(src[i + 1] === "*" && src[i + 2] === "/")) i += 1;
      i += 2;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      continue;
    }
    if (ch === "(" || ch === "[" || ch === "{") {
      depth += 1;
    } else if (ch === ")" || ch === "]" || ch === "}") {
      if (depth === 0 && ch === ")") {
        closeIdx = i;
        break;
      }
      depth -= 1;
    }
  }
  if (closeIdx === -1) return "";
  i = skipJsTrivia(src, closeIdx + 1);
  if (src[i] === "=" && src[i + 1] === ">") {
    i = skipJsTrivia(src, i + 2);
  }
  return src.slice(i);
}

function isTranspiledAsyncFunction(fn) {
  if (typeof fn !== "function") return false;
  const raw = PROXY_TARGET.get(fn) || PROXY_RAW_FN.get(fn) || fn;
  if (raw.constructor && raw.constructor.name === "AsyncFunction") return true;
  try {
    const body = extractTopLevelBody(Function.prototype.toString.call(raw));
    if (!body) return false;
    if (body[0] === "{") {
      let inner = body.slice(skipJsTrivia(body, 1));
      const directive = inner.match(/^(?:"use strict"|'use strict')\s*;?/);
      if (directive) {
        inner = inner.slice(skipJsTrivia(inner, directive[0].length));
      }
      const ret = inner.match(/^return\b/);
      if (!ret) return false;
      const afterIdx = skipJsTrivia(inner, ret[0].length);
      if (/[\r\n]/.test(inner.slice(ret[0].length, afterIdx))) return false;
      return TRANSPILED_ASYNC_CALL_RE.test(inner.slice(afterIdx));
    }
    return TRANSPILED_ASYNC_CALL_RE.test(body);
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
  for (const key of Reflect.ownKeys(fn)) {
    if (typeof key === "string" && SKIP_FUNCTION_META_KEYS.has(key)) continue;
    try {
      const desc = Object.getOwnPropertyDescriptor(fn, key);
      if (desc) {
        Object.defineProperty(wrapped, key, desc);
      }
    } catch (_err) {
      // ignore non-copyable metadata properties
    }
  }
}

function errorSqlstate(err) {
  if (!err || typeof err !== "object") return "";
  const isPgErr =
    typeof err.code === "string" && typeof err.severity === "string" && typeof err.routine === "string";
  const raw = isPgErr ? err.code : typeof err.sqlstate === "string" ? err.sqlstate : "";
  const trimmed = raw.trim().toUpperCase();
  return /^[0-9A-Z]{5}$/.test(trimmed) ? trimmed : "";
}

function endErrorBody(callId, err) {
  const body = { id: callId, ok: false, error: formatError(err) };
  const sqlstate = errorSqlstate(err);
  if (sqlstate) body.sqlstate = sqlstate;
  return body;
}

function runAsyncThroughDoor(toolName, fn, thisArg, args, paramNames) {
  return (async () => {
    const { body, missed } = buildBeginBody(toolName, args, paramNames);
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
        await postJsonAsync("/end", endErrorBody(callId, err));
      }
      throw err;
    }
    if (callId) {
      const answer = await postJsonAsync("/end", {
        id: callId,
        ok: true,
        result: serializeResult(result),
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
  const paramNames = extractParameterNames(fn);
  if (isTranspiledAsyncFunction(fn)) {
    const wrappedAsync = function alkDoorAsync(...args) {
      return runAsyncThroughDoor(toolName, fn, this, args, paramNames);
    };
    copyFunctionMetadata(wrappedAsync, fn, toolName);
    wrappedAsync.__alk_world_door__ = true;
    return wrappedAsync;
  }

  const wrapped = function alkDoor(...args) {
    const { body, missed } = buildBeginBody(toolName, args, paramNames);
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
        postJsonSync("/end", endErrorBody(callId, err));
      }
      throw err;
    }
    if (result && typeof result.then === "function") {
      return result.then(
        async (resolved) => {
          if (callId) {
            const answer = await postJsonAsync("/end", {
              id: callId,
              ok: true,
              result: serializeResult(resolved),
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
            await postJsonAsync("/end", endErrorBody(callId, err));
          }
          throw err;
        }
      );
    }
    if (callId) {
      const answer = postJsonSync("/end", {
        id: callId,
        ok: true,
        result: serializeResult(result),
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
  if (!MARK_PATH || !URL_BASE || writeMarkOnce.done) return;
  try {
    fs.writeFileSync(MARK_PATH, "ok\n", "utf8");
    writeMarkOnce.done = true;
  } catch (_err) {
    // ignore mark write failures
  }
}
writeMarkOnce.done = false;

function isBuiltinRequest(request) {
  if (typeof request !== "string" || !request) return false;
  if (typeof Module.isBuiltin === "function") return Module.isBuiltin(request);
  return request.startsWith("node:") || BUILTINS.has(request);
}

function canonicalPath(filePath) {
  if (!filePath) return "";
  try {
    return fs.realpathSync(filePath);
  } catch (_err) {
    return path.resolve(filePath);
  }
}

function resolutionRoots() {
  const roots = [AGENT_ROOT];
  const mainScript = process.argv && process.argv[1] ? String(process.argv[1]).trim() : "";
  if (mainScript && !mainScript.startsWith("-")) {
    try {
      const mainDir = path.dirname(path.resolve(mainScript));
      if (mainDir && !roots.includes(mainDir)) {
        roots.push(mainDir);
      }
    } catch (_err) {
      // ignore unresolvable argv[1]
    }
  }
  return roots;
}

function resolveSpecFromDir(modSpec, baseDir) {
  if (!modSpec || !baseDir) return null;
  let resolver;
  try {
    resolver = Module.createRequire(path.join(baseDir, "__alk_world_door_root__.cjs"));
  } catch (_err) {
    return null;
  }
  const candidates = [modSpec];
  if (
    !modSpec.startsWith(".") &&
    !modSpec.startsWith("@") &&
    !path.isAbsolute(modSpec) &&
    (modSpec.includes("/") || modSpec.includes("\\"))
  ) {
    candidates.push("./" + modSpec);
  }
  for (const candidate of candidates) {
    try {
      return canonicalPath(resolver.resolve(candidate));
    } catch (_err) {
      continue;
    }
  }
  return null;
}

function resolveBindingFilename(modSpec, extraBaseDir) {
  if (!modSpec) return null;
  if (path.isAbsolute(modSpec)) {
    const direct = resolveSpecFromDir(modSpec, path.dirname(modSpec));
    if (direct) return direct;
  }
  for (const root of resolutionRoots()) {
    const found = resolveSpecFromDir(modSpec, root);
    if (found) return found;
  }
  if (extraBaseDir) {
    const found = resolveSpecFromDir(modSpec, extraBaseDir);
    if (found) return found;
  }
  return null;
}

function updateModuleCache(resolvedFilename, oldExports, newExports) {
  if (!resolvedFilename || !Module._cache || !Module._cache[resolvedFilename]) {
    return;
  }
  const mod = Module._cache[resolvedFilename];
  if (mod && mod.exports === oldExports) {
    try {
      mod.exports = newExports;
    } catch (_err) {
      // ignore non-writable cache entry
    }
  }
}

function makeWrappedDescriptor(owner, origDesc, current, wrappedFn, toolName) {
  if (origDesc && typeof origDesc.get === "function") {
    const realOwner = PROXY_TARGET.get(owner) || owner;
    let cachedOrig = current;
    let cachedWrapped = wrappedFn;
    return {
      enumerable: Boolean(origDesc.enumerable),
      configurable: true,
      get() {
        const live = origDesc.get.call(realOwner);
        if (live === cachedOrig) return cachedWrapped;
        const rawLive = PROXY_RAW_FN.get(live) || live;
        if (rawLive === cachedOrig) return cachedWrapped;
        if (
          typeof rawLive === "function" &&
          !isGeneratorFunction(rawLive) &&
          !isClassFunction(rawLive)
        ) {
          cachedOrig = rawLive;
          cachedWrapped = door(toolName, rawLive);
          return cachedWrapped;
        }
        return live;
      },
      set: origDesc.set ? (v) => origDesc.set.call(realOwner, v) : undefined,
    };
  }
  return {
    value: wrappedFn,
    enumerable: origDesc ? Boolean(origDesc.enumerable) : true,
    writable: true,
    configurable: true,
  };
}

function isConstructible(fn) {
  if (typeof fn !== "function") return false;
  try {
    Reflect.construct(function alkConstructProbe() {}, [], fn);
    return true;
  } catch (_err) {
    return false;
  }
}

function cloneWithReplacementProperty(target, propKey, replacementDesc) {
  const realTarget = PROXY_TARGET.get(target) || target;
  const proto = Object.getPrototypeOf(realTarget);
  let shadow;
  if (typeof realTarget === "function") {
    if (isConstructible(realTarget)) {
      shadow = function alkExportWrapper() {};
      Object.setPrototypeOf(shadow, proto);
      if ("prototype" in realTarget) {
        shadow.prototype = realTarget.prototype;
      }
    } else {
      shadow = () => {};
      Object.setPrototypeOf(shadow, proto);
    }
  } else {
    shadow = Object.create(proto);
  }
  const overrides = new Map();
  overrides.set(propKey, replacementDesc);
  const fnProxyCache = new WeakMap();

  const proxy = new Proxy(shadow, {
    get(_s, prop, receiver) {
      let val;
      if (overrides.has(prop)) {
        const desc = overrides.get(prop);
        val =
          "get" in desc || "set" in desc
            ? desc.get
              ? desc.get.call(receiver === proxy ? realTarget : receiver)
              : undefined
            : desc.value;
      } else {
        val = Reflect.get(
          realTarget,
          prop,
          receiver === proxy ? realTarget : receiver
        );
      }
      if (
        typeof val !== "function" ||
        isClassFunction(val) ||
        PROXY_TARGET.has(val)
      ) {
        return val;
      }
      let bound = fnProxyCache.get(val);
      if (!bound) {
        bound = new Proxy(val, {
          apply(fnTarget, thisArg, argList) {
            return Reflect.apply(
              fnTarget,
              thisArg === proxy ? realTarget : thisArg,
              argList
            );
          },
        });
        fnProxyCache.set(val, bound);
        PROXY_RAW_FN.set(bound, val);
      }
      return bound;
    },
    set(_s, prop, value, receiver) {
      if (overrides.has(prop)) {
        const desc = overrides.get(prop);
        if ("get" in desc || "set" in desc) {
          if (typeof desc.set === "function") {
            desc.set.call(receiver === proxy ? realTarget : receiver, value);
            return true;
          }
          return false;
        }
        if (!desc.writable) return false;
        overrides.set(prop, { ...desc, value });
        return true;
      }
      return Reflect.set(
        realTarget,
        prop,
        value,
        receiver === proxy ? realTarget : receiver
      );
    },
    has(s, prop) {
      if (overrides.has(prop) || Reflect.has(realTarget, prop)) return true;
      const sd = Object.getOwnPropertyDescriptor(s, prop);
      return Boolean(sd && !sd.configurable);
    },
    ownKeys(s) {
      const keys = new Set(Reflect.ownKeys(realTarget));
      for (const k of overrides.keys()) {
        keys.add(k);
      }
      for (const k of Reflect.ownKeys(s)) {
        const sd = Object.getOwnPropertyDescriptor(s, k);
        if (sd && !sd.configurable) {
          keys.add(k);
        }
      }
      return Array.from(keys);
    },
    getOwnPropertyDescriptor(s, prop) {
      if (prop === "prototype" && typeof s === "function") {
        const sd = Object.getOwnPropertyDescriptor(s, "prototype");
        if (sd && !sd.configurable) {
          return sd;
        }
      }
      if (overrides.has(prop)) {
        return { ...overrides.get(prop), configurable: true };
      }
      const td = Object.getOwnPropertyDescriptor(realTarget, prop);
      if (!td) return undefined;
      return { ...td, configurable: true };
    },
    defineProperty(s, prop, descriptor) {
      if (prop === "prototype" && typeof s === "function") {
        const sd = Object.getOwnPropertyDescriptor(s, "prototype");
        if (sd && !sd.configurable) {
          return Reflect.defineProperty(s, prop, descriptor);
        }
      }
      overrides.set(
        prop,
        "get" in descriptor || "set" in descriptor
          ? {
              enumerable: Boolean(descriptor.enumerable),
              configurable: true,
              get: descriptor.get,
              set: descriptor.set,
            }
          : {
              enumerable: Boolean(descriptor.enumerable),
              configurable: true,
              value: descriptor.value,
              writable: Boolean(descriptor.writable),
            }
      );
      return true;
    },
    getPrototypeOf() {
      return Object.getPrototypeOf(realTarget);
    },
    apply(_s, thisArg, argList) {
      return Reflect.apply(
        realTarget,
        thisArg === proxy ? realTarget : thisArg,
        argList
      );
    },
    construct(_s, argList, newTarget) {
      return Reflect.construct(
        realTarget,
        argList,
        newTarget === proxy ? realTarget : newTarget
      );
    },
  });
  PROXY_TARGET.set(proxy, realTarget);
  return proxy;
}

function applyDescriptorOrCloneChain(chain, keys, leafDesc) {
  let pendingDesc = leafDesc;
  for (let idx = chain.length - 1; idx >= 0; idx -= 1) {
    const owner = chain[idx];
    const key = keys[idx];
    const origDesc = Object.getOwnPropertyDescriptor(owner, key);
    if (origDesc) {
      if (origDesc.configurable) {
        Object.defineProperty(owner, key, pendingDesc);
        return chain[0];
      }
      if (origDesc.writable && !("get" in pendingDesc)) {
        owner[key] = pendingDesc.value;
        return chain[0];
      }
    } else if (Object.isExtensible(owner)) {
      Object.defineProperty(owner, key, pendingDesc);
      return chain[0];
    }
    const replacement = cloneWithReplacementProperty(owner, key, pendingDesc);
    if (idx === 0) {
      return replacement;
    }
    const parentOrig = Object.getOwnPropertyDescriptor(chain[idx - 1], keys[idx - 1]);
    pendingDesc = {
      value: replacement,
      enumerable: parentOrig ? Boolean(parentOrig.enumerable) : true,
      writable: true,
      configurable: true,
    };
  }
  return chain[0];
}

function patchExport(exportsObj, exportPath, toolName, resolvedFilename) {
  try {
    if (!exportPath) {
      if (typeof exportsObj !== "function") {
        UNREACHED.add(toolName);
        return { value: exportsObj, wrapped: false, passthrough: false };
      }
      if (exportsObj.__alk_world_door__) {
        return { value: exportsObj, wrapped: true, passthrough: false };
      }
      if (isGeneratorFunction(exportsObj) || isClassFunction(exportsObj)) {
        return { value: exportsObj, wrapped: false, passthrough: true };
      }
      const wrappedFn = door(toolName, exportsObj);
      updateModuleCache(resolvedFilename, exportsObj, wrappedFn);
      return {
        value: wrappedFn,
        wrapped: Boolean(wrappedFn.__alk_world_door__),
        passthrough: false,
      };
    }
    if (!exportsObj || (typeof exportsObj !== "object" && typeof exportsObj !== "function")) {
      UNREACHED.add(toolName);
      return { value: exportsObj, wrapped: false, passthrough: false };
    }
    const parts = String(exportPath).split(".").filter(Boolean);
    if (parts.length === 0) {
      UNREACHED.add(toolName);
      return { value: exportsObj, wrapped: false, passthrough: false };
    }
    const chain = [exportsObj];
    let owner = exportsObj;
    for (let i = 0; i < parts.length - 1; i += 1) {
      owner = owner && owner[parts[i]];
      if (!owner || (typeof owner !== "object" && typeof owner !== "function")) {
        UNREACHED.add(toolName);
        return { value: exportsObj, wrapped: false, passthrough: false };
      }
      chain.push(owner);
    }
    const leaf = parts[parts.length - 1];
    const current = owner[leaf];
    if (typeof current !== "function") {
      UNREACHED.add(toolName);
      return { value: exportsObj, wrapped: false, passthrough: false };
    }
    const rawCurrent = PROXY_RAW_FN.get(current) || current;
    if (rawCurrent.__alk_world_door__) {
      return { value: exportsObj, wrapped: true, passthrough: false };
    }
    if (isGeneratorFunction(rawCurrent) || isClassFunction(rawCurrent)) {
      return { value: exportsObj, wrapped: false, passthrough: true };
    }
    const wrappedFn = door(toolName, rawCurrent);
    const origDesc = Object.getOwnPropertyDescriptor(owner, leaf);
    const leafDesc = makeWrappedDescriptor(owner, origDesc, rawCurrent, wrappedFn, toolName);
    const updatedRoot = applyDescriptorOrCloneChain(chain, parts, leafDesc);
    if (updatedRoot !== exportsObj) {
      updateModuleCache(resolvedFilename, exportsObj, updatedRoot);
    }
    return { value: updatedRoot, wrapped: true, passthrough: false };
  } catch (_err) {
    UNREACHED.add(toolName);
    return { value: exportsObj, wrapped: false, passthrough: false };
  }
}

function installHook() {
  if (ROUTE_ENV) {
    process.stderr.write(
      `world door JS preload refuses ALK_WORLD_DOOR_ROUTE=${JSON.stringify(ROUTE_ENV)}: ` +
        "JS preload does not route tool bodies to the world MCP endpoint\n"
    );
    process.exit(1);
  }
  globalThis.__alk_world_door__ = door;
  globalThis.__alk_world_door_unreached__ = UNREACHED;
  globalThis.__alk_world_door_errors__ = {
    ToolTimedOut,
    ToolUnavailable,
    ToolFailed,
    ToolRefused,
  };
  const rawBindings = loadBindings();
  const validBindings = [];
  for (const binding of rawBindings) {
    if (!binding || typeof binding !== "object") continue;
    const modSpec = String(binding.module || "").trim();
    const toolName = String(binding.tool || "").trim();
    if (!modSpec || !toolName) continue;
    validBindings.push({
      module: modSpec,
      export: String(binding.export || "").trim(),
      tool: toolName,
    });
  }
  if (validBindings.length === 0 || Module._alkWorldDoorPatched) {
    return;
  }

  const bindingsByFile = new Map();
  let unresolvedBindings = [];
  const registerResolved = (canonFile, binding) => {
    const list = bindingsByFile.get(canonFile);
    if (list) list.push(binding);
    else bindingsByFile.set(canonFile, [binding]);
  };
  for (const binding of validBindings) {
    const resolvedFile = resolveBindingFilename(binding.module, null);
    if (resolvedFile) {
      registerResolved(resolvedFile, binding);
    } else {
      unresolvedBindings.push(binding);
    }
  }

  let resolving = false;
  const originalLoad = Module._load;
  Module._load = function alkWorldDoorLoad(request, parent, isMain) {
    let loaded = originalLoad.apply(this, arguments);
    if (resolving || isBuiltinRequest(request)) {
      return loaded;
    }
    let resolved = "";
    try {
      resolved = Module._resolveFilename(request, parent, isMain);
    } catch (_err) {
      return loaded;
    }
    const canonResolved = canonicalPath(resolved);
    if (unresolvedBindings.length > 0) {
      const parentDir =
        parent && typeof parent.filename === "string" && parent.filename
          ? path.dirname(parent.filename)
          : null;
      const stillUnresolved = [];
      resolving = true;
      try {
        for (const binding of unresolvedBindings) {
          const found = resolveBindingFilename(binding.module, parentDir);
          if (found) {
            registerResolved(found, binding);
          } else {
            stillUnresolved.push(binding);
          }
        }
      } finally {
        resolving = false;
      }
      unresolvedBindings = stillUnresolved;
    }
    const matched = bindingsByFile.get(canonResolved);
    if (!matched || matched.length === 0) {
      return loaded;
    }
    let anyWrapped = false;
    for (const binding of matched) {
      const outcome = patchExport(loaded, binding.export, binding.tool, resolved);
      loaded = outcome.value;
      if (outcome.wrapped) {
        anyWrapped = true;
      } else if (FAIL_CLOSED && !outcome.passthrough) {
        throw new ToolUnavailable(
          `world door could not wrap bound tool "${binding.tool}"`
        );
      }
    }
    if (anyWrapped) {
      writeMarkOnce();
    }
    return loaded;
  };
  Module._alkWorldDoorPatched = true;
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
    fail_closed: bool = False,
    agent_root: Path | None = None,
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
    node_options = (
        f"{base_options} {require_flag}".strip() if base_options else require_flag
    )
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
    if fail_closed:
        env[JS_DOOR_FAIL_CLOSED_ENV] = "1"
    if agent_root is not None:
        env[JS_DOOR_ROOT_ENV] = str(agent_root.resolve())
    return env
