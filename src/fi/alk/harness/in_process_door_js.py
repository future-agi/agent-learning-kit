"""In-process world door preload and helpers for JavaScript/Node.js agents.

Mirrors ``in_process_door_bootstrap.py`` over the same language-neutral HTTP
protocol (``POST /begin`` and ``POST /end`` on ``in_process_door.py``) using
Node.js built-in modules only, injected via ``NODE_OPTIONS=--require ...``.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path

JS_DOOR_PRELOAD_FILENAME = "alk_world_door_preload.cjs"
JS_DOOR_BINDINGS_ENV = "ALK_WORLD_DOOR_JS_BINDINGS"

_JS_PRELOAD_SOURCE = r'''"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const Module = require("node:module");
const path = require("node:path");

const URL_BASE = String(process.env.ALK_WORLD_DOOR_URL || "").replace(/\/+$/, "");
const MARK_PATH = String(process.env.ALK_WORLD_DOOR_MARK || "").trim();
const TIMEOUT_MS = 35_000;
const CALL_EXECUTION_ID_HEADER = "X-ALK-Call-Execution-Id";
const UNRECORDED = Object.create(null);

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

function safeJsonValue(value) {
  if (value === undefined) return null;
  try {
    return JSON.parse(
      JSON.stringify(value, (_key, v) => (typeof v === "bigint" ? String(v) : v))
    );
  } catch (_err) {
    return String(value);
  }
}

function serializeArguments(args) {
  if (
    args.length === 1 &&
    args[0] !== null &&
    typeof args[0] === "object" &&
    !Array.isArray(args[0])
  ) {
    return safeJsonValue(args[0]);
  }
  const named = {};
  for (let i = 0; i < args.length; i += 1) {
    named[`arg${i}`] = safeJsonValue(args[i]);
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
  "res.on('end',()=>{process.stdout.write(Buffer.concat(c).toString('utf8')||'{}');});",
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

function door(toolName, fn) {
  if (typeof fn !== "function" || fn.__alk_world_door__ || isGeneratorFunction(fn)) {
    return fn;
  }
  const isAsync = fn.constructor && fn.constructor.name === "AsyncFunction";
  if (isAsync) {
    const wrappedAsync = async function alkDoorAsync(...args) {
      const { body, missed } = buildBeginBody(toolName, args);
      const decision = await postJsonAsync("/begin", body);
      if (decision === null) {
        recordMissed(toolName, missed);
      } else if (decision.run === false) {
        if (Object.prototype.hasOwnProperty.call(decision, "answered")) {
          return decision.answered;
        }
        if (decision.mode === "timeout_before_commit") {
          await sleepAsync(delayMs(decision));
        }
        throw heldError(decision);
      }
      const callId = String((decision && decision.id) || "");
      let result;
      try {
        result = await fn.apply(this, args);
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
    };
    wrappedAsync.__alk_world_door__ = true;
    return wrappedAsync;
  }

  const wrappedSync = function alkDoorSync(...args) {
    const { body, missed } = buildBeginBody(toolName, args);
    const decision = postJsonSync("/begin", body);
    if (decision === null) {
      recordMissed(toolName, missed);
    } else if (decision.run === false) {
      if (Object.prototype.hasOwnProperty.call(decision, "answered")) {
        return decision.answered;
      }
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
  wrappedSync.__alk_world_door__ = true;
  return wrappedSync;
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

function patchExport(exportsObj, exportPath, toolName) {
  if (!exportPath) {
    return typeof exportsObj === "function" ? door(toolName, exportsObj) : exportsObj;
  }
  if (!exportsObj || (typeof exportsObj !== "object" && typeof exportsObj !== "function")) {
    return exportsObj;
  }
  const parts = String(exportPath).split(".").filter(Boolean);
  if (parts.length === 0) return exportsObj;
  let owner = exportsObj;
  for (let i = 0; i < parts.length - 1; i += 1) {
    owner = owner && owner[parts[i]];
    if (!owner) return exportsObj;
  }
  const leaf = parts[parts.length - 1];
  if (typeof owner[leaf] === "function") {
    owner[leaf] = door(toolName, owner[leaf]);
  }
  return exportsObj;
}

function installHook() {
  globalThis.__alk_world_door__ = door;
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
        const normMod = path.isAbsolute(modSpec)
          ? path.resolve(modSpec)
          : path.resolve(process.cwd(), modSpec);
        if (normResolved === normMod || request === modSpec) {
          loaded = patchExport(loaded, binding.export || "", toolName);
        }
      }
      return loaded;
    };
    Module._alkWorldDoorPatched = true;
  }
  if (MARK_PATH) {
    try {
      fs.writeFileSync(MARK_PATH, "ok\n", "utf8");
    } catch (_err) {
      // ignore mark write failures
    }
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
    existing_node_options: str = "",
) -> dict[str, str]:
    """Write ``alk_world_door_preload.cjs`` and return Node env vars to activate it."""
    directory.mkdir(parents=True, exist_ok=True)
    preload_path = (directory / JS_DOOR_PRELOAD_FILENAME).resolve()
    preload_path.write_text(render_js_door_preload(), encoding="utf-8")
    require_flag = f"--require {shlex.quote(str(preload_path))}"
    node_options = (
        f"{existing_node_options.strip()} {require_flag}".strip()
        if existing_node_options.strip()
        else require_flag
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
    return env
