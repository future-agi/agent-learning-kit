"use strict";

/**
 * In-process Node.js tool-call capture preload (`NODE_OPTIONS=--require`).
 *
 * Zero-dependency CommonJS preload supporting both CJS (`Module._load`) and native ESM
 * (`module.register`) across five JS/TS agent frameworks:
 *   1. LangChain.js / LangGraph.js (`@langchain/core/tools`, `@langchain/core`, `langchain/tools`, `langchain`)
 *   2. Vercel AI SDK (`ai`)
 *   3. OpenAI Agents JS (`@openai/agents`, `@openai/agents-core`)
 *   4. Mastra JS (`@mastra/core/tools`, `@mastra/core`)
 *   5. MCP Client JS (`@modelcontextprotocol/sdk/client/index.js`, `@modelcontextprotocol/sdk/client`)
 *
 * Emits Python-exact canonical JSONL records signed with HMAC-SHA256 (`_alk_sig`) to
 * `HARNESS_TOOL_TRACE` so `call_runner._verify_hook_record` accepts them verbatim.
 * Immediately deletes `process.env.ALK_HOOK_AUTH_TOKEN` before user JS loads, and
 * propagates it only to verified non-repo child toolchain executables that carry this
 * preload in `NODE_OPTIONS`.
 */

const INSTALLED_KEY = Symbol.for("alk.tool_trace_node.installed");
const ESM_BRIDGE_KEY = Symbol.for("alk.tool_trace.esm");
const PATCHED_KEY = Symbol.for("alk.tool_trace.patched");

if (!globalThis[INSTALLED_KEY]) {
  globalThis[INSTALLED_KEY] = true;

  const { AsyncLocalStorage } = require("node:async_hooks");
  const childProcess = require("node:child_process");
  const crypto = require("node:crypto");
  const fs = require("node:fs");
  const nodeModule = require("node:module");
  const path = require("node:path");
  const nodeUrl = require("node:url");

  const TRACE_PATH = String(process.env.HARNESS_TOOL_TRACE || "").trim();
  const HOOK_AUTH_TOKEN = String(process.env.ALK_HOOK_AUTH_TOKEN || "").trim();
  // Remove token from process.env immediately before any user code runs.
  delete process.env.ALK_HOOK_AUTH_TOKEN;

  const MAX_RECORD_CHARS = 10000;
  const MAX_VALUE_CHARS = 2000;
  const MAX_DEPTH = 32;
  const MAX_NODES = 256;
  const MAX_LIST_ITEMS = 64;

  const PKG_MANAGER_FILES = new Set([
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
  const TOOLCHAIN_NAMES = new Set([
    "node",
    "nodejs",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "tsx",
    "ts-node",
    "bun",
  ]);
  const SYSTEM_SHELLS = new Set([
    "/bin/sh",
    "/usr/bin/sh",
    "/bin/bash",
    "/usr/bin/bash",
    "/bin/dash",
    "/usr/bin/dash",
  ]);

  let failedReported = false;
  function reportFailureOnce() {
    if (!failedReported) {
      failedReported = true;
      try {
        process.stderr.write("tool trace node hook: failed\n");
      } catch (_) {
        // ignore stderr failures
      }
    }
  }

  function safeRealpath(target) {
    if (typeof target !== "string" || !target) return null;
    try {
      return fs.realpathSync(target);
    } catch (_) {
      return null;
    }
  }

  function isInsideDir(targetPath, dirPath) {
    if (!targetPath || !dirPath) return false;
    return targetPath === dirPath || targetPath.startsWith(dirPath + path.sep);
  }

  const SELF_FILE = safeRealpath(__filename) || path.resolve(__filename);
  const SELF_EXEC = safeRealpath(process.execPath) || path.resolve(process.execPath);
  const STARTUP_CWD_REAL = safeRealpath(process.cwd()) || path.resolve(process.cwd());

  function detectPkgManagerLauncher() {
    const argv1 = process.argv && process.argv[1];
    if (typeof argv1 !== "string" || !argv1) return false;
    const resolved = safeRealpath(argv1);
    if (!resolved) return false;
    if (isInsideDir(resolved, STARTUP_CWD_REAL)) return false;
    const base = path.basename(resolved).toLowerCase();
    if (PKG_MANAGER_FILES.has(base)) return true;
    const normalized = resolved.replace(/\\/g, "/").toLowerCase();
    return (
      normalized.includes("/pnpm/") ||
      normalized.includes("/npm/") ||
      normalized.includes("/yarn/") ||
      normalized.includes("/corepack/")
    );
  }

  const IS_PKG_MANAGER_LAUNCHER = detectPkgManagerLauncher();

  // --- Python-exact canonical JSON & HMAC-SHA256 signing --------------------------------

  function compareCodePoints(a, b) {
    const pa = Array.from(a);
    const pb = Array.from(b);
    const len = Math.min(pa.length, pb.length);
    for (let i = 0; i < len; i++) {
      const ca = pa[i].codePointAt(0);
      const cb = pb[i].codePointAt(0);
      if (ca !== cb) return ca - cb;
    }
    return pa.length - pb.length;
  }

  function canonicalString(str) {
    return JSON.stringify(str).replace(/[^\x20-\x7e]/g, (ch) => {
      return "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0");
    });
  }

  function canonicalNumber(n) {
    if (!Number.isFinite(n)) return "null";
    if (Object.is(n, -0) || n === 0) return "0";
    const abs = Math.abs(n);
    if (Number.isInteger(n) && abs < 1e16) {
      return String(n);
    }
    if (abs >= 1e-4 && abs < 1e16) {
      return String(n);
    }
    return n.toExponential().replace(/e([+-])(\d)$/, "e$10$2");
  }

  function canonicalJson(value) {
    if (value === null || value === undefined) return "null";
    const t = typeof value;
    if (t === "boolean") return value ? "true" : "false";
    if (t === "number") return canonicalNumber(value);
    if (t === "string") return canonicalString(value);
    if (Array.isArray(value)) {
      const items = [];
      for (let i = 0; i < value.length; i++) {
        const elem = value[i];
        items.push(elem === undefined ? "null" : canonicalJson(elem));
      }
      return "[" + items.join(",") + "]";
    }
    if (t === "object") {
      const keys = Object.keys(value)
        .filter((k) => value[k] !== undefined)
        .sort(compareCodePoints);
      const pairs = [];
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        pairs.push(canonicalString(k) + ":" + canonicalJson(value[k]));
      }
      return "{" + pairs.join(",") + "}";
    }
    return canonicalString(String(value));
  }

  // --- Bounded serialization ------------------------------------------------------------

  function isLangChainToolMessage(obj) {
    if (!obj || typeof obj !== "object") return false;
    if (!Object.prototype.hasOwnProperty.call(obj, "content")) return false;
    try {
      if (typeof obj._getType === "function" && obj._getType() === "tool") return true;
      if (obj.constructor && obj.constructor.name === "ToolMessage") return true;
      if (Array.isArray(obj.lc_id) && obj.lc_id.includes("ToolMessage")) return true;
    } catch (_) {
      return false;
    }
    return false;
  }

  function boundString(text, state, limit = MAX_VALUE_CHARS) {
    const str = String(text);
    if (str.length <= limit) return str;
    state.truncated = true;
    return str.slice(0, limit);
  }

  function boundValue(raw) {
    const state = { nodes: 0, truncated: false };
    const seen = new WeakSet();

    function walk(val, depth) {
      if (val === null || val === undefined) return null;
      const t = typeof val;
      if (t === "boolean") return val;
      if (t === "number") {
        if (!Number.isFinite(val)) return null;
        return Object.is(val, -0) ? 0 : val;
      }
      if (t === "bigint") {
        return boundString(val.toString(), state);
      }
      if (t === "string") {
        return boundString(val, state);
      }
      if (t === "function" || t === "symbol") {
        return boundString(String(val), state);
      }
      if (t !== "object") {
        return boundString(String(val), state);
      }

      if (isLangChainToolMessage(val)) {
        return walk(val.content, depth);
      }
      if (val instanceof Error) {
        return {
          name: boundString(val.name || "Error", state),
          message: boundString(val.message || "", state),
        };
      }
      if (Buffer.isBuffer(val)) {
        return boundString(val.toString("utf8"), state);
      }
      if (ArrayBuffer.isView(val)) {
        return boundString(
          Buffer.from(val.buffer, val.byteOffset, val.byteLength).toString("utf8"),
          state,
        );
      }
      if (val instanceof Date) {
        return Number.isNaN(val.getTime()) ? null : val.toISOString();
      }
      if (val instanceof RegExp) {
        return boundString(val.toString(), state);
      }

      if (depth >= MAX_DEPTH || state.nodes >= MAX_NODES) {
        state.truncated = true;
        return "[truncated]";
      }
      if (seen.has(val)) {
        state.truncated = true;
        return "[circular]";
      }

      state.nodes += 1;
      seen.add(val);
      try {
        if (val instanceof Set) {
          const out = [];
          let count = 0;
          for (const item of val) {
            if (count >= MAX_LIST_ITEMS) {
              state.truncated = true;
              break;
            }
            out.push(walk(item, depth + 1));
            count += 1;
          }
          return out;
        }
        if (val instanceof Map) {
          const out = {};
          let count = 0;
          for (const [k, v] of val.entries()) {
            if (count >= MAX_LIST_ITEMS) {
              state.truncated = true;
              break;
            }
            out[boundString(k, state, 256)] = walk(v, depth + 1);
            count += 1;
          }
          return out;
        }
        if (Array.isArray(val)) {
          const out = [];
          const limit = Math.min(val.length, MAX_LIST_ITEMS);
          if (val.length > MAX_LIST_ITEMS) state.truncated = true;
          for (let i = 0; i < limit; i++) {
            out.push(walk(val[i], depth + 1));
          }
          return out;
        }
        const keys = Object.keys(val);
        const out = {};
        let count = 0;
        for (let i = 0; i < keys.length; i++) {
          const k = keys[i];
          const v = val[k];
          if (v === undefined || typeof v === "function" || typeof v === "symbol") {
            continue;
          }
          if (count >= MAX_LIST_ITEMS) {
            state.truncated = true;
            break;
          }
          out[boundString(k, state, 256)] = walk(v, depth + 1);
          count += 1;
        }
        return out;
      } finally {
        seen.delete(val);
      }
    }

    const bounded = walk(raw, 0);
    return { value: bounded, truncated: state.truncated };
  }

  function isPlainObject(val) {
    if (!val || typeof val !== "object" || Array.isArray(val)) return false;
    if (
      val instanceof Error ||
      val instanceof Date ||
      val instanceof RegExp ||
      val instanceof Map ||
      val instanceof Set ||
      Buffer.isBuffer(val) ||
      ArrayBuffer.isView(val)
    ) {
      return false;
    }
    return true;
  }

  function normalizeArguments(raw) {
    if (raw === null || raw === undefined) {
      return { value: {}, truncated: false };
    }
    if (typeof raw === "string") {
      try {
        const parsed = JSON.parse(raw);
        if (isPlainObject(parsed)) {
          return boundValue(parsed);
        }
      } catch (_) {
        // non-JSON string argument
      }
      const b = boundValue(raw);
      return { value: { input: b.value }, truncated: b.truncated };
    }
    if (isPlainObject(raw)) {
      const b = boundValue(raw);
      if (isPlainObject(b.value)) {
        return b;
      }
      return { value: { input: b.value }, truncated: b.truncated };
    }
    const b = boundValue(raw);
    return { value: { input: b.value }, truncated: b.truncated };
  }

  function currentCallExecutionId() {
    const candidates = [
      process.env.FI_SIMULATION_CALL_FILE,
      process.env.ALK_CALL_EXECUTION_FILE,
      TRACE_PATH
        ? path.join(path.dirname(path.dirname(TRACE_PATH)), "simulation_call_execution_id")
        : "",
    ];
    for (let i = 0; i < candidates.length; i++) {
      const candidate = String(candidates[i] || "").trim();
      if (!candidate) continue;
      try {
        const raw = fs.readFileSync(candidate, "utf8");
        const lines = raw.split(/\r?\n/);
        for (let j = 0; j < lines.length; j++) {
          const line = lines[j].trim();
          if (line) return line;
        }
      } catch (_) {
        // ignore missing or unreadable pointer file
      }
    }
    return "";
  }

  function writeRecord(payload) {
    if (!TRACE_PATH) return;
    try {
      let body = { ...payload };
      let canonical = canonicalJson(body);
      if (canonical.length > MAX_RECORD_CHARS - 128) {
        body = { ...body, output: "[truncated]", truncated: true };
        canonical = canonicalJson(body);
      }
      if (canonical.length > MAX_RECORD_CHARS - 128) {
        body = { ...body, arguments: { _truncated: true }, truncated: true };
        canonical = canonicalJson(body);
      }
      let line;
      if (HOOK_AUTH_TOKEN) {
        const sig = crypto
          .createHmac("sha256", HOOK_AUTH_TOKEN)
          .update(canonical, "utf8")
          .digest("hex");
        line = canonicalJson({ ...body, _alk_sig: sig }) + "\n";
      } else {
        line = canonical + "\n";
      }
      fs.appendFileSync(TRACE_PATH, line, { encoding: "utf8", mode: 0o644 });
    } catch (_) {
      reportFailureOnce();
    }
  }

  // --- Safe child-process token propagation ---------------------------------------------

  function parseNodeOptionsTokens(raw) {
    if (typeof raw !== "string" || !raw.trim()) return [];
    const tokens = [];
    let current = "";
    let quote = null;
    for (let i = 0; i < raw.length; i++) {
      const ch = raw[i];
      if (quote) {
        if (ch === "\\" && quote === '"' && i + 1 < raw.length) {
          current += raw[++i];
        } else if (ch === quote) {
          quote = null;
        } else {
          current += ch;
        }
      } else if (ch === '"' || ch === "'") {
        quote = ch;
      } else if (/\s/.test(ch)) {
        if (current) {
          tokens.push(current);
          current = "";
        }
      } else {
        current += ch;
      }
    }
    if (current) tokens.push(current);
    return tokens;
  }

  function nodeOptionsHasSelf(nodeOptions, selfFile) {
    if (typeof nodeOptions !== "string" || !nodeOptions) return false;
    const tokens = parseNodeOptionsTokens(nodeOptions);
    for (let i = 0; i < tokens.length; i++) {
      const tok = tokens[i];
      let cand = "";
      if (tok.startsWith("--require=")) {
        cand = tok.slice("--require=".length);
      } else if ((tok === "--require" || tok === "-r") && i + 1 < tokens.length) {
        cand = tokens[i + 1];
      }
      if (cand) {
        const resolved = safeRealpath(cand);
        if (resolved && resolved === selfFile) return true;
      }
    }
    return false;
  }

  function resolveExecutablePath(file, envPath) {
    if (typeof file !== "string" || !file) return null;
    const cwdReal = safeRealpath(process.cwd()) || STARTUP_CWD_REAL;
    if (file.includes("/") || file.includes(path.sep)) {
      const abs = path.isAbsolute(file) ? file : path.resolve(file);
      if (isInsideDir(abs, cwdReal) || isInsideDir(abs, STARTUP_CWD_REAL)) return null;
      const resolved = safeRealpath(abs);
      if (!resolved) return null;
      if (isInsideDir(resolved, cwdReal) || isInsideDir(resolved, STARTUP_CWD_REAL)) return null;
      return resolved;
    }
    const dirs = String(envPath || process.env.PATH || "").split(path.delimiter);
    for (let i = 0; i < dirs.length; i++) {
      const dir = dirs[i];
      if (!dir) continue;
      const candidate = path.join(dir, file);
      try {
        fs.accessSync(candidate, fs.constants.X_OK);
      } catch (_) {
        continue;
      }
      if (isInsideDir(path.resolve(candidate), cwdReal)) return null;
      const resolved = safeRealpath(candidate);
      if (!resolved) return null;
      if (isInsideDir(resolved, cwdReal) || isInsideDir(resolved, STARTUP_CWD_REAL)) return null;
      return resolved;
    }
    return null;
  }

  function isAllowedChildExecutable(file, options, childEnv, isFork) {
    if (!HOOK_AUTH_TOKEN) return false;
    const nodeOpts = childEnv && childEnv.NODE_OPTIONS;
    if (!nodeOptionsHasSelf(nodeOpts, SELF_FILE)) return false;
    if (isFork) return true;
    const useShell = Boolean(options && options.shell);
    if (useShell) {
      if (!IS_PKG_MANAGER_LAUNCHER) return false;
      if (typeof options.shell === "string") {
        const resolvedShell = resolveExecutablePath(options.shell, childEnv.PATH);
        return Boolean(resolvedShell && SYSTEM_SHELLS.has(resolvedShell));
      }
      return true;
    }
    const resolved = resolveExecutablePath(file, childEnv && childEnv.PATH);
    if (!resolved) return false;
    if (resolved === SELF_EXEC) return true;
    const base = path.basename(file).toLowerCase();
    const resolvedBase = path.basename(resolved).toLowerCase();
    if (TOOLCHAIN_NAMES.has(base) || TOOLCHAIN_NAMES.has(resolvedBase)) {
      return true;
    }
    if (
      IS_PKG_MANAGER_LAUNCHER &&
      (SYSTEM_SHELLS.has(file) || SYSTEM_SHELLS.has(resolved))
    ) {
      return true;
    }
    return false;
  }

  function withChildToken(file, options, isFork) {
    const opts = options && typeof options === "object" ? options : {};
    const baseEnv = opts.env ? { ...opts.env } : { ...process.env };
    if (!isAllowedChildExecutable(file, opts, baseEnv, isFork)) {
      return options;
    }
    baseEnv.ALK_HOOK_AUTH_TOKEN = HOOK_AUTH_TOKEN;
    return { ...opts, env: baseEnv };
  }

  function wrapChildProcessMethod(methodName, isFork) {
    const orig = childProcess[methodName];
    if (typeof orig !== "function" || orig[PATCHED_KEY]) return;
    const wrapped = function (...rawArgs) {
      try {
        if (HOOK_AUTH_TOKEN && rawArgs.length >= 1) {
          const file = rawArgs[0];
          const args = rawArgs.slice();
          let optsIdx = -1;
          if (args.length === 1) {
            args.push(withChildToken(file, undefined, isFork));
          } else if (Array.isArray(args[1])) {
            if (args.length === 2) {
              args.push(withChildToken(file, undefined, isFork));
            } else if (typeof args[2] === "function") {
              const updated = withChildToken(file, undefined, isFork);
              if (updated !== undefined) {
                args.splice(2, 0, updated);
              }
            } else {
              optsIdx = 2;
            }
          } else if (typeof args[1] === "function") {
            const updated = withChildToken(file, undefined, isFork);
            if (updated !== undefined) {
              args.splice(1, 0, updated);
            }
          } else {
            optsIdx = 1;
          }
          if (optsIdx !== -1) {
            args[optsIdx] = withChildToken(file, args[optsIdx], isFork);
          }
          return orig.apply(this, args);
        }
      } catch (_) {
        reportFailureOnce();
      }
      return orig.apply(this, rawArgs);
    };
    wrapped[PATCHED_KEY] = true;
    childProcess[methodName] = wrapped;
  }

  if (HOOK_AUTH_TOKEN) {
    wrapChildProcessMethod("spawn", false);
    wrapChildProcessMethod("spawnSync", false);
    wrapChildProcessMethod("execFile", false);
    wrapChildProcessMethod("execFileSync", false);
    wrapChildProcessMethod("fork", true);
  }

  if (!TRACE_PATH) {
    return;
  }

  // --- Re-entrancy guard & call recording -----------------------------------------------

  const activeCall = new AsyncLocalStorage();

  function formatErrorString(err) {
    if (!err) return "Tool call failed";
    if (typeof err === "string") return err.slice(0, MAX_VALUE_CHARS);
    const name = err.name ? String(err.name) : "Error";
    const msg = err.message ? String(err.message) : String(err);
    const text = msg.startsWith(name) ? msg : `${name}: ${msg}`;
    return text.slice(0, MAX_VALUE_CHARS);
  }

  function recordInvocation({ framework, name, rawArgs, callId, run }) {
    if (activeCall.getStore()) {
      return run();
    }
    const startMs = Date.now();
    const callExecutionId = currentCallExecutionId();
    const normArgs = normalizeArguments(rawArgs);

    const finalizeSuccess = (result) => {
      const endMs = Date.now();
      const boundOut = boundValue(result);
      writeRecord({
        at: Math.round(startMs) / 1000,
        ended_at: Math.round(endMs) / 1000,
        call_execution_id: callExecutionId,
        call_id: callId ? String(callId) : "",
        name: String(name || "tool"),
        arguments: normArgs.value,
        output: boundOut.value,
        is_error: false,
        error: "",
        truncated: Boolean(normArgs.truncated || boundOut.truncated),
        source: "alk_node_tool_trace",
        framework,
      });
      return result;
    };

    const finalizeError = (err) => {
      const endMs = Date.now();
      writeRecord({
        at: Math.round(startMs) / 1000,
        ended_at: Math.round(endMs) / 1000,
        call_execution_id: callExecutionId,
        call_id: callId ? String(callId) : "",
        name: String(name || "tool"),
        arguments: normArgs.value,
        output: null,
        is_error: true,
        error: formatErrorString(err),
        truncated: Boolean(normArgs.truncated),
        source: "alk_node_tool_trace",
        framework,
      });
      throw err;
    };

    return activeCall.run(true, () => {
      let out;
      try {
        out = run();
      } catch (err) {
        finalizeError(err);
      }
      if (out && typeof out.then === "function") {
        return out.then(finalizeSuccess, finalizeError);
      }
      return finalizeSuccess(out);
    });
  }

  // --- Framework 1: LangChain.js / LangGraph.js -----------------------------------------

  function extractLangChainCall(instance, firstArg) {
    let toolName = (instance && typeof instance.name === "string" && instance.name) || "";
    let rawArgs = firstArg;
    let callId = "";
    if (
      firstArg &&
      typeof firstArg === "object" &&
      firstArg.type === "tool_call" &&
      "args" in firstArg
    ) {
      if (!toolName && typeof firstArg.name === "string") toolName = firstArg.name;
      rawArgs = firstArg.args;
      if (firstArg.id !== undefined && firstArg.id !== null) callId = String(firstArg.id);
    }
    return { toolName: toolName || "tool", rawArgs, callId };
  }

  function patchLangChainToolTarget(target) {
    if (!target || typeof target !== "object") return;
    for (const method of ["invoke", "call"]) {
      const orig = target[method];
      if (typeof orig !== "function" || orig[PATCHED_KEY]) continue;
      const wrapped = function (...args) {
        const { toolName, rawArgs, callId } = extractLangChainCall(this, args[0]);
        return recordInvocation({
          framework: "langchain_js",
          name: toolName,
          rawArgs,
          callId,
          run: () => orig.apply(this, args),
        });
      };
      wrapped[PATCHED_KEY] = true;
      target[method] = wrapped;
    }
  }

  function patchLangChainModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    for (const clsName of ["StructuredTool", "Tool", "DynamicStructuredTool", "DynamicTool"]) {
      const cls = mod[clsName];
      if (typeof cls === "function" && cls.prototype) {
        patchLangChainToolTarget(cls.prototype);
      }
    }
    if (typeof mod.tool === "function" && !mod.tool[PATCHED_KEY]) {
      const origTool = mod.tool;
      const wrappedTool = function (...args) {
        const created = origTool.apply(this, args);
        if (created && typeof created === "object") {
          patchLangChainToolTarget(created);
        }
        return created;
      };
      wrappedTool[PATCHED_KEY] = true;
      try {
        mod.tool = wrappedTool;
      } catch (_) {
        // frozen ESM namespace handled by ESM wrapper
      }
    }
    return mod;
  }

  // --- Framework 2: Vercel AI SDK (`ai`) ------------------------------------------------

  function wrapVercelToolsMap(toolsMap) {
    if (!toolsMap || typeof toolsMap !== "object") return toolsMap;
    const copy = {};
    for (const key of Object.keys(toolsMap)) {
      const def = toolsMap[key];
      if (def && typeof def === "object" && typeof def.execute === "function") {
        if (def.execute[PATCHED_KEY]) {
          copy[key] = def;
        } else {
          const origExecute = def.execute;
          const wrappedExecute = function (...args) {
            const opts = args.length > 1 ? args[1] : undefined;
            const callId =
              opts && typeof opts === "object" && opts.toolCallId
                ? String(opts.toolCallId)
                : "";
            return recordInvocation({
              framework: "vercel_ai",
              name: (typeof def.name === "string" && def.name) || key,
              rawArgs: args[0],
              callId,
              run: () => origExecute.apply(this, args),
            });
          };
          wrappedExecute[PATCHED_KEY] = true;
          copy[key] = { ...def, execute: wrappedExecute };
        }
      } else {
        copy[key] = def;
      }
    }
    return copy;
  }

  function wrapVercelFn(orig) {
    if (typeof orig !== "function" || orig[PATCHED_KEY]) return orig;
    const wrapped = function (options, ...rest) {
      if (options && typeof options === "object" && options.tools && typeof options.tools === "object") {
        const nextOptions = { ...options, tools: wrapVercelToolsMap(options.tools) };
        return orig.call(this, nextOptions, ...rest);
      }
      return orig.call(this, options, ...rest);
    };
    wrapped[PATCHED_KEY] = true;
    return wrapped;
  }

  function wrapVercelAgentClass(OrigClass) {
    if (typeof OrigClass !== "function" || OrigClass[PATCHED_KEY]) return OrigClass;
    const WrappedAgent = class extends OrigClass {
      constructor(settings, ...rest) {
        if (settings && typeof settings === "object" && settings.tools && typeof settings.tools === "object") {
          super({ ...settings, tools: wrapVercelToolsMap(settings.tools) }, ...rest);
        } else {
          super(settings, ...rest);
        }
      }
    };
    WrappedAgent[PATCHED_KEY] = true;
    return WrappedAgent;
  }

  function patchVercelAiModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const out = Object.assign({}, mod);
    if (typeof out.generateText === "function") {
      out.generateText = wrapVercelFn(out.generateText);
      try {
        mod.generateText = out.generateText;
      } catch (_) {}
    }
    if (typeof out.streamText === "function") {
      out.streamText = wrapVercelFn(out.streamText);
      try {
        mod.streamText = out.streamText;
      } catch (_) {}
    }
    for (const clsName of ["Experimental_Agent", "ToolLoopAgent"]) {
      if (typeof out[clsName] === "function") {
        out[clsName] = wrapVercelAgentClass(out[clsName]);
        try {
          mod[clsName] = out[clsName];
        } catch (_) {}
      }
    }
    return out;
  }

  // --- Framework 3: OpenAI Agents JS (`@openai/agents`, `@openai/agents-core`) ----------

  function wrapOpenAiToolObject(toolObj) {
    if (!toolObj || typeof toolObj !== "object") return toolObj;
    const origInvoke = toolObj.invoke;
    if (typeof origInvoke !== "function" || origInvoke[PATCHED_KEY]) return toolObj;
    const wrappedInvoke = function (...args) {
      // Signature: invoke(runContext, input, details?)
      const rawInput = args.length >= 2 ? args[1] : args[0];
      const details = args.length >= 3 ? args[2] : undefined;
      const callId =
        details && typeof details === "object" && details.toolCall && details.toolCall.callId
          ? String(details.toolCall.callId)
          : "";
      return recordInvocation({
        framework: "openai_agents_js",
        name: (this && typeof this.name === "string" && this.name) || toolObj.name || "tool",
        rawArgs: rawInput,
        callId,
        run: () => origInvoke.apply(this, args),
      });
    };
    wrappedInvoke[PATCHED_KEY] = true;
    toolObj.invoke = wrappedInvoke;
    return toolObj;
  }

  function patchOpenAiAgentsModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const out = Object.assign({}, mod);
    if (typeof out.FunctionTool === "function" && out.FunctionTool.prototype) {
      wrapOpenAiToolObject(out.FunctionTool.prototype);
    }
    if (typeof out.tool === "function" && !out.tool[PATCHED_KEY]) {
      const origTool = out.tool;
      const wrappedTool = function (...args) {
        const created = origTool.apply(this, args);
        return wrapOpenAiToolObject(created);
      };
      wrappedTool[PATCHED_KEY] = true;
      out.tool = wrappedTool;
      try {
        mod.tool = wrappedTool;
      } catch (_) {}
    }
    return out;
  }

  // --- Framework 4: Mastra JS (`@mastra/core/tools`, `@mastra/core`) --------------------

  function wrapMastraToolObject(toolObj) {
    if (!toolObj || typeof toolObj !== "object") return toolObj;
    const origExecute = toolObj.execute;
    if (typeof origExecute !== "function" || origExecute[PATCHED_KEY]) return toolObj;
    const wrappedExecute = function (...args) {
      const first = args[0];
      const rawArgs =
        first && typeof first === "object" && "context" in first && isPlainObject(first.context)
          ? first.context
          : first;
      const toolName =
        (this && (this.id || this.name)) || toolObj.id || toolObj.name || "tool";
      return recordInvocation({
        framework: "mastra_js",
        name: String(toolName),
        rawArgs,
        callId: "",
        run: () => origExecute.apply(this, args),
      });
    };
    wrappedExecute[PATCHED_KEY] = true;
    toolObj.execute = wrappedExecute;
    return toolObj;
  }

  function patchMastraModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const out = Object.assign({}, mod);
    if (typeof out.Tool === "function" && out.Tool.prototype) {
      wrapMastraToolObject(out.Tool.prototype);
    }
    if (typeof out.createTool === "function" && !out.createTool[PATCHED_KEY]) {
      const origCreate = out.createTool;
      const wrappedCreate = function (...args) {
        const created = origCreate.apply(this, args);
        return wrapMastraToolObject(created);
      };
      wrappedCreate[PATCHED_KEY] = true;
      out.createTool = wrappedCreate;
      try {
        mod.createTool = wrappedCreate;
      } catch (_) {}
    }
    return out;
  }

  // --- Framework 5: MCP Client JS (`@modelcontextprotocol/sdk/client*`) -----------------

  function patchMcpClientModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const ClientCls = mod.Client;
    if (typeof ClientCls === "function" && ClientCls.prototype) {
      const origCallTool = ClientCls.prototype.callTool;
      if (typeof origCallTool === "function" && !origCallTool[PATCHED_KEY]) {
        const wrappedCallTool = function (params, ...rest) {
          const toolName =
            params && typeof params === "object" && typeof params.name === "string"
              ? params.name
              : "mcp_tool";
          const rawArgs =
            params && typeof params === "object" && "arguments" in params
              ? params.arguments
              : {};
          return recordInvocation({
            framework: "mcp_client_js",
            name: toolName,
            rawArgs,
            callId: "",
            run: () => origCallTool.call(this, params, ...rest),
          });
        };
        wrappedCallTool[PATCHED_KEY] = true;
        ClientCls.prototype.callTool = wrappedCallTool;
      }
    }
    return mod;
  }

  // --- Specifier matching & Module._load + ESM module.register --------------------------

  function familyForSpecifier(spec) {
    if (typeof spec !== "string" || !spec) return null;
    if (
      spec === "@langchain/core/tools" ||
      spec === "@langchain/core" ||
      spec.startsWith("@langchain/core/tools/") ||
      spec === "langchain/tools" ||
      spec === "langchain"
    ) {
      return "langchain";
    }
    if (spec === "ai") return "vercel_ai";
    if (spec === "@openai/agents" || spec === "@openai/agents-core") {
      return "openai_agents";
    }
    if (spec === "@mastra/core/tools" || spec === "@mastra/core") {
      return "mastra";
    }
    if (
      spec === "@modelcontextprotocol/sdk/client/index.js" ||
      spec === "@modelcontextprotocol/sdk/client" ||
      spec === "@modelcontextprotocol/sdk/client/index"
    ) {
      return "mcp_client";
    }
    return null;
  }

  function familyForResolvedPath(filePath) {
    if (typeof filePath !== "string" || !filePath) return null;
    const normalized = filePath.replace(/\\/g, "/");
    const marker = "/node_modules/";
    const idx = normalized.lastIndexOf(marker);
    if (idx === -1) return null;
    const sub = normalized.slice(idx + marker.length);
    if (sub.startsWith("@langchain/core/") || sub.startsWith("langchain/")) {
      return "langchain";
    }
    if (sub.startsWith("ai/")) return "vercel_ai";
    if (sub.startsWith("@openai/agents/") || sub.startsWith("@openai/agents-core/")) {
      return "openai_agents";
    }
    if (sub.startsWith("@mastra/core/")) return "mastra";
    if (sub.startsWith("@modelcontextprotocol/sdk/")) {
      if (sub.includes("/client/")) return "mcp_client";
    }
    return null;
  }

  function patchByFamily(family, mod) {
    switch (family) {
      case "langchain":
        return patchLangChainModule(mod);
      case "vercel_ai":
        return patchVercelAiModule(mod);
      case "openai_agents":
        return patchOpenAiAgentsModule(mod);
      case "mastra":
        return patchMastraModule(mod);
      case "mcp_client":
        return patchMcpClientModule(mod);
      default:
        return mod;
    }
  }

  globalThis[ESM_BRIDGE_KEY] = {
    wrapModule(family, nsObj) {
      try {
        return patchByFamily(family, nsObj);
      } catch (_) {
        reportFailureOnce();
        return nsObj;
      }
    },
  };

  if (typeof nodeModule.register === "function") {
    const esmLoaderSource = [
      "function familyForSpecifier(spec) {",
      "  if (typeof spec !== 'string' || !spec) return null;",
      "  if (spec === '@langchain/core/tools' || spec === '@langchain/core' || spec.startsWith('@langchain/core/tools/') || spec === 'langchain/tools' || spec === 'langchain') return 'langchain';",
      "  if (spec === 'ai') return 'vercel_ai';",
      "  if (spec === '@openai/agents' || spec === '@openai/agents-core') return 'openai_agents';",
      "  if (spec === '@mastra/core/tools' || spec === '@mastra/core') return 'mastra';",
      "  if (spec === '@modelcontextprotocol/sdk/client/index.js' || spec === '@modelcontextprotocol/sdk/client' || spec === '@modelcontextprotocol/sdk/client/index') return 'mcp_client';",
      "  return null;",
      "}",
      "export async function resolve(specifier, context, nextResolve) {",
      "  if (typeof specifier === 'string' && specifier.includes('__alk_tt_raw__=1')) {",
      "    return nextResolve(specifier, context);",
      "  }",
      "  const resolved = await nextResolve(specifier, context);",
      "  if (!resolved || !resolved.url || !resolved.url.startsWith('file:')) return resolved;",
      "  if (resolved.format === 'commonjs') return resolved;",
      "  const fam = familyForSpecifier(specifier);",
      "  if (fam) {",
      "    const sep = resolved.url.includes('?') ? '&' : '?';",
      "    return { ...resolved, url: resolved.url + sep + '__alk_tt_fam__=' + encodeURIComponent(fam), shortCircuit: true };",
      "  }",
      "  return resolved;",
      "}",
      "const SHADOW_EXPORTS = {",
      "  langchain: ['tool'],",
      "  vercel_ai: ['generateText', 'streamText', 'Experimental_Agent', 'ToolLoopAgent'],",
      "  openai_agents: ['tool'],",
      "  mastra: ['createTool'],",
      "  mcp_client: [],",
      "};",
      "export async function load(url, context, nextLoad) {",
      "  if (typeof url !== 'string' || !url.includes('__alk_tt_')) {",
      "    return nextLoad(url, context);",
      "  }",
      "  const parsed = new URL(url);",
      "  if (parsed.searchParams.has('__alk_tt_raw__')) {",
      "    parsed.searchParams.delete('__alk_tt_raw__');",
      "    return nextLoad(parsed.href, context);",
      "  }",
      "  const fam = parsed.searchParams.get('__alk_tt_fam__');",
      "  if (!fam) return nextLoad(url, context);",
      "  parsed.searchParams.delete('__alk_tt_fam__');",
      "  const cleanUrl = parsed.href;",
      "  const loaded = await nextLoad(cleanUrl, context);",
      "  if (!loaded || loaded.format !== 'module') return loaded;",
      "  const rawText = typeof loaded.source === 'string' ? loaded.source : Buffer.from(loaded.source || '').toString('utf8');",
      "  const rawUrl = cleanUrl + (cleanUrl.includes('?') ? '&' : '?') + '__alk_tt_raw__=1';",
      "  const hasDefault = /\\bexport\\s+default\\b|\\bexport\\s*\\{[^}]*\\b(?:as\\s+)?default\\b/.test(rawText);",
      "  const lines = [",
      "    'import * as __alk_ns from ' + JSON.stringify(rawUrl) + ';',",
      "    'const __alk_wrapped = globalThis[Symbol.for(\"alk.tool_trace.esm\")]?.wrapModule(' + JSON.stringify(fam) + ', Object.assign({}, __alk_ns)) || __alk_ns;',",
      "    'export * from ' + JSON.stringify(rawUrl) + ';',",
      "  ];",
      "  const shadows = SHADOW_EXPORTS[fam] || [];",
      "  for (const name of shadows) {",
      "    lines.push('export const ' + name + ' = __alk_wrapped[' + JSON.stringify(name) + '];');",
      "  }",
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
      // Older Node versions without ESM register() stay on CJS hooking.
    }
  }

  const originalLoad = nodeModule._load;
  if (typeof originalLoad === "function" && !originalLoad[PATCHED_KEY]) {
    const wrappedLoad = function _load(request, parent, isMain) {
      const exported = originalLoad.call(this, request, parent, isMain);
      try {
        if (typeof request === "string" && exported && typeof exported === "object") {
          const fam =
            familyForSpecifier(request) ||
            (path.isAbsolute(request) ? familyForResolvedPath(request) : null);
          if (fam) {
            patchByFamily(fam, exported);
          }
        }
      } catch (_) {
        reportFailureOnce();
      }
      return exported;
    };
    wrappedLoad[PATCHED_KEY] = true;
    nodeModule._load = wrappedLoad;
  }
}
