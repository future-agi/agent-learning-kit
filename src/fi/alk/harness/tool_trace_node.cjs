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

  const createHmac = crypto.createHmac;
  const appendFileSync = fs.appendFileSync;
  const readFileSync = fs.readFileSync;
  const realpathSync = fs.realpathSync;
  const accessSync = fs.accessSync;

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
      return realpathSync(target);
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

  const LOCAL_TS_BIN_TARGETS = {
    tsx: /\/node_modules\/tsx\/dist\/cli\.(?:m?js|cjs)$/,
    "ts-node": /\/node_modules\/ts-node\/dist\/bin(?:-[a-z-]+)?\.js$/,
  };
  const NODE_ENV_SHEBANG_RE = /^#![ \t]*\/usr\/bin\/env[ \t]+node[ \t]*$/;
  const NODE_ABS_SHEBANG_RE = /^#![ \t]*(\/[^\s]+\/node)[ \t]*$/;
  const PNPM_SHIM_EXEC_RE = /^exec\s+(?:"\$basedir\/node"|node)\s+"\$basedir\/([^"$;`&|\r\n]+)"\s+"\$@"$/;
  const PNPM_SHIM_EXPORT_NODE_PATH_RE = /^export\s+NODE_PATH="([A-Za-z0-9._/@:+~=-]|\$basedir|\$NODE_PATH)+"$/;
  const PNPM_SHIM_FIXED_LINES = new Set([
    "#!/bin/sh",
    'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")',
    "case `uname` in",
    '*CYGWIN*) basedir=`cygpath -w "$basedir"`;;',
    '*CYGWIN*|*MINGW*|*MSYS*) basedir=`cygpath -w "$basedir"`;;',
    "*CYGWIN*|*MINGW*|*MSYS*)",
    "if command -v cygpath > /dev/null 2>&1; then",
    'basedir=`cygpath -w "$basedir"`',
    'basedir=$(cygpath -w "$basedir")',
    "fi",
    ";;",
    "esac",
    'if [ -z "$NODE_PATH" ]; then',
    "else",
    'if [ -x "$basedir/node" ]; then',
    "ret=$?",
    "exit $ret",
  ]);

  function detectLocalTsRunnerLauncher() {
    const argv1 = process.argv && process.argv[1];
    if (typeof argv1 !== "string" || !argv1) return false;
    const resolved = safeRealpath(argv1);
    if (!resolved) return false;
    const normalized = resolved.replace(/\\/g, "/");
    return LOCAL_TS_BIN_TARGETS.tsx.test(normalized);
  }

  // tsx spawns a child node process to execute the target TS script, whereas ts-node executes
  // in-process; only tsx acts as a supervisor launcher here.
  const IS_LOCAL_TS_RUNNER = detectLocalTsRunnerLauncher();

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

  function safeToString(value, fallback = "") {
    try {
      return String(value);
    } catch (_) {
      return fallback;
    }
  }

  function defineOwnData(obj, key, value) {
    Object.defineProperty(obj, key, {
      value,
      enumerable: true,
      writable: true,
      configurable: true,
    });
  }

  function isLangChainToolMessage(obj) {
    if (!obj || typeof obj !== "object") return false;
    try {
      if (!Object.prototype.hasOwnProperty.call(obj, "content")) return false;
      if (typeof obj._getType === "function" && obj._getType() === "tool") return true;
      if (obj.constructor && obj.constructor.name === "ToolMessage") return true;
      if (Array.isArray(obj.lc_id) && obj.lc_id.includes("ToolMessage")) return true;
    } catch (_) {
      return false;
    }
    return false;
  }

  function boundString(text, state, limit = MAX_VALUE_CHARS) {
    const str = safeToString(text, "[unserializable]");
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
        return boundString(safeToString(val, `[${t}]`), state);
      }
      if (t !== "object") {
        return boundString(safeToString(val, "[unserializable]"), state);
      }

      if (isLangChainToolMessage(val)) {
        try {
          return walk(val.content, depth);
        } catch (_) {
          state.truncated = true;
          return "[unreadable]";
        }
      }
      try {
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
      } catch (_) {
        state.truncated = true;
        return "[unreadable]";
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
            defineOwnData(out, boundString(k, state, 256), walk(v, depth + 1));
            count += 1;
          }
          return out;
        }
        if (Array.isArray(val)) {
          const out = [];
          const limit = Math.min(val.length, MAX_LIST_ITEMS);
          if (val.length > MAX_LIST_ITEMS) state.truncated = true;
          for (let i = 0; i < limit; i++) {
            let elem;
            try {
              elem = val[i];
            } catch (_) {
              state.truncated = true;
              out.push("[unreadable]");
              continue;
            }
            out.push(walk(elem, depth + 1));
          }
          return out;
        }
        let keys;
        try {
          keys = Object.keys(val);
        } catch (_) {
          state.truncated = true;
          return "[unreadable]";
        }
        const out = {};
        let count = 0;
        for (let i = 0; i < keys.length; i++) {
          const k = keys[i];
          let v;
          try {
            v = val[k];
          } catch (_) {
            state.truncated = true;
            continue;
          }
          if (v === undefined || typeof v === "function" || typeof v === "symbol") {
            continue;
          }
          if (count >= MAX_LIST_ITEMS) {
            state.truncated = true;
            break;
          }
          defineOwnData(out, boundString(k, state, 256), walk(v, depth + 1));
          count += 1;
        }
        return out;
      } catch (_) {
        state.truncated = true;
        return "[unreadable]";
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
        const raw = readFileSync(candidate, "utf8");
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
    if (!TRACE_PATH || !HOOK_AUTH_TOKEN) return;
    try {
      let body = { ...payload };
      let canonical = canonicalJson(body);
      if (canonical.length > MAX_RECORD_CHARS - 128) {
        body = { ...body, output: "[truncated]", output_omitted: true, truncated: true };
        canonical = canonicalJson(body);
      }
      if (canonical.length > MAX_RECORD_CHARS - 128) {
        body = {
          ...body,
          arguments: { _truncated: true },
          input_omitted: true,
          truncated: true,
        };
        canonical = canonicalJson(body);
      }
      const sig = createHmac("sha256", HOOK_AUTH_TOKEN)
        .update(canonical, "utf8")
        .digest("hex");
      const line = canonicalJson({ ...body, _alk_sig: sig }) + "\n";
      appendFileSync(TRACE_PATH, line, { encoding: "utf8", mode: 0o644 });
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
      if (tok === "--") return false;
      if (
        tok === "--import" ||
        tok.startsWith("--import=") ||
        tok === "--loader" ||
        tok.startsWith("--loader=") ||
        tok === "--experimental-loader" ||
        tok.startsWith("--experimental-loader=")
      ) {
        return false;
      }
      let isRequire = false;
      let cand = "";
      if (tok.startsWith("--require=")) {
        isRequire = true;
        cand = tok.slice("--require=".length);
      } else if (tok === "--require" || tok === "-r") {
        isRequire = true;
        if (i + 1 >= tokens.length) return false;
        cand = tokens[++i];
      } else if (tok.startsWith("-r") && tok.length > 2) {
        isRequire = true;
        cand = tok.slice(2);
      }
      if (isRequire) {
        const resolved = cand ? safeRealpath(cand) : null;
        if (resolved && resolved === selfFile) return true;
        return false;
      }
    }
    return false;
  }

  function normalizeSpawnCwd(cwd) {
    if (!cwd) return null;
    if (typeof cwd === "string") return cwd;
    if (typeof cwd === "object" && typeof cwd.href === "string") {
      try {
        return nodeUrl.fileURLToPath(cwd);
      } catch (_) {
        return null;
      }
    }
    return null;
  }

  function resolveExecutablePath(file, envPath, spawnCwd, extraForbiddenDir) {
    if (typeof file !== "string" || !file) return null;
    const cwdReal = safeRealpath(process.cwd()) || STARTUP_CWD_REAL;
    const baseDir = normalizeSpawnCwd(spawnCwd) || process.cwd();
    const spawnCwdReal = spawnCwd ? safeRealpath(baseDir) || path.resolve(baseDir) : null;
    const extraReal = extraForbiddenDir
      ? safeRealpath(extraForbiddenDir) || path.resolve(extraForbiddenDir)
      : null;
    const isForbidden = (target) =>
      isInsideDir(target, cwdReal) ||
      isInsideDir(target, STARTUP_CWD_REAL) ||
      Boolean(spawnCwdReal && isInsideDir(target, spawnCwdReal)) ||
      Boolean(extraReal && isInsideDir(target, extraReal));

    if (file.includes("/") || file.includes(path.sep)) {
      const abs = path.isAbsolute(file) ? path.normalize(file) : path.resolve(baseDir, file);
      if (isForbidden(abs)) return null;
      try {
        accessSync(abs, fs.constants.X_OK);
        if (!fs.statSync(abs).isFile()) return null;
      } catch (_) {
        return null;
      }
      const resolved = safeRealpath(abs);
      if (!resolved || isForbidden(resolved)) return null;
      return resolved;
    }
    const rawPath = envPath !== undefined ? envPath : process.env.PATH;
    const dirs = String(rawPath || "").split(path.delimiter);
    for (let i = 0; i < dirs.length; i++) {
      const dir = dirs[i];
      if (!dir) continue;
      const candidate = path.resolve(baseDir, dir, file);
      try {
        accessSync(candidate, fs.constants.X_OK);
        if (!fs.statSync(candidate).isFile()) continue;
      } catch (_) {
        continue;
      }
      if (isForbidden(candidate)) return null;
      const resolved = safeRealpath(candidate);
      if (!resolved || isForbidden(resolved)) return null;
      return resolved;
    }
    return null;
  }

  function isVerifiedLocalTsBin(file, envPath, spawnCwd) {
    if (typeof file !== "string" || !file) return false;
    const baseDir = normalizeSpawnCwd(spawnCwd) || process.cwd();
    let abs = null;
    if (file.includes("/") || file.includes(path.sep)) {
      abs = path.isAbsolute(file) ? path.normalize(file) : path.resolve(baseDir, file);
    } else {
      const rawPath = envPath !== undefined ? envPath : process.env.PATH;
      const dirs = String(rawPath || "").split(path.delimiter);
      for (let i = 0; i < dirs.length; i++) {
        if (!dirs[i]) continue;
        const cand = path.resolve(baseDir, dirs[i], file);
        try {
          accessSync(cand, fs.constants.X_OK);
          if (!fs.statSync(cand).isFile()) continue;
          abs = cand;
          break;
        } catch (_) {
          continue;
        }
      }
    }
    if (!abs) return false;
    const base = path.basename(abs);
    const targetRe = Object.prototype.hasOwnProperty.call(LOCAL_TS_BIN_TARGETS, base)
      ? LOCAL_TS_BIN_TARGETS[base]
      : null;
    if (!targetRe) return false;
    const binDir = path.dirname(abs);
    if (path.basename(binDir) !== ".bin") return false;
    const nmDir = path.dirname(binDir);
    if (path.basename(nmDir) !== "node_modules") return false;
    const pkgRoot = path.dirname(nmDir);
    try {
      accessSync(abs, fs.constants.X_OK);
      const st = fs.statSync(abs);
      if (!st.isFile()) return false;
    } catch (_) {
      return false;
    }
    const resolved = safeRealpath(abs);
    if (!resolved) return false;
    const normalized = resolved.replace(/\\/g, "/");
    if (targetRe.test(normalized)) {
      try {
        const chunk = readFileSync(resolved, "utf8").slice(0, 256);
        const nl = chunk.indexOf("\n");
        if (nl === -1 && fs.statSync(resolved).size > 256) return false;
        const head = (nl === -1 ? chunk : chunk.slice(0, nl)).replace(/\r$/, "");
        if (NODE_ENV_SHEBANG_RE.test(head)) {
          return resolveExecutablePath("node", envPath, spawnCwd, pkgRoot) === SELF_EXEC;
        }
        const absMatch = NODE_ABS_SHEBANG_RE.exec(head);
        if (absMatch) {
          return resolveExecutablePath(absMatch[1], envPath, spawnCwd, pkgRoot) === SELF_EXEC;
        }
        return false;
      } catch (_) {
        return false;
      }
    }
    try {
      if (fs.lstatSync(abs).isSymbolicLink()) return false;
      if (fs.existsSync(path.join(binDir, "node"))) return false;
      const st = fs.statSync(abs);
      if (st.size > 8192) return false;
      const raw = readFileSync(abs, "utf8");
      if (!raw.startsWith("#!/bin/sh\n") && !raw.startsWith("#!/bin/sh\r\n")) return false;
      const execTargets = [];
      const lines = raw.split(/\r?\n/);
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i].trim();
        if (!line) continue;
        if (PNPM_SHIM_FIXED_LINES.has(line)) continue;
        if (PNPM_SHIM_EXPORT_NODE_PATH_RE.test(line)) continue;
        const m = PNPM_SHIM_EXEC_RE.exec(line);
        if (m) {
          execTargets.push(m[1]);
          continue;
        }
        return false;
      }
      if (execTargets.length === 0) return false;
      for (let i = 0; i < execTargets.length; i++) {
        const targetReal = safeRealpath(path.join(binDir, execTargets[i]));
        if (!targetReal || !targetRe.test(targetReal.replace(/\\/g, "/"))) return false;
      }
      return resolveExecutablePath("node", envPath, spawnCwd, pkgRoot) === SELF_EXEC;
    } catch (_) {
      return false;
    }
  }

  function isAllowedChildExecutable(file, options, childEnv, isFork) {
    if (!HOOK_AUTH_TOKEN) return false;
    const nodeOpts = childEnv && childEnv.NODE_OPTIONS;
    if (!nodeOptionsHasSelf(nodeOpts, SELF_FILE)) return false;
    const spawnCwd = options && options.cwd;
    const childPath =
      childEnv && Object.prototype.hasOwnProperty.call(childEnv, "PATH")
        ? childEnv.PATH
        : undefined;
    if (isFork) {
      if (options && typeof options.execPath === "string" && options.execPath) {
        const resolvedForkExec = resolveExecutablePath(options.execPath, childPath, spawnCwd);
        if (!resolvedForkExec) return false;
        if (resolvedForkExec === SELF_EXEC) return true;
        const forkBase = path.basename(options.execPath).toLowerCase();
        const forkResolvedBase = path.basename(resolvedForkExec).toLowerCase();
        return TOOLCHAIN_NAMES.has(forkBase) || TOOLCHAIN_NAMES.has(forkResolvedBase);
      }
      return true;
    }
    if (IS_LOCAL_TS_RUNNER) {
      if (options && options.shell) return false;
      const resolved = resolveExecutablePath(file, childPath, spawnCwd);
      return Boolean(resolved && resolved === SELF_EXEC);
    }
    if (!IS_PKG_MANAGER_LAUNCHER) {
      return false;
    }
    const useShell = Boolean(options && options.shell);
    if (useShell) {
      if (typeof options.shell === "string") {
        const resolvedShell = resolveExecutablePath(options.shell, childPath, spawnCwd);
        return Boolean(resolvedShell && SYSTEM_SHELLS.has(resolvedShell));
      }
      return true;
    }
    const resolved = resolveExecutablePath(file, childPath, spawnCwd);
    if (!resolved) {
      return isVerifiedLocalTsBin(file, childPath, spawnCwd);
    }
    if (resolved === SELF_EXEC) return true;
    const base = path.basename(file).toLowerCase();
    const resolvedBase = path.basename(resolved).toLowerCase();
    if (TOOLCHAIN_NAMES.has(base) || TOOLCHAIN_NAMES.has(resolvedBase)) {
      return true;
    }
    if (SYSTEM_SHELLS.has(file) || SYSTEM_SHELLS.has(resolved)) {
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
      let callArgs = rawArgs;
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
          callArgs = args;
        }
      } catch (_) {
        reportFailureOnce();
        callArgs = rawArgs;
      }
      return orig.apply(this, callArgs);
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

  if (!TRACE_PATH || !HOOK_AUTH_TOKEN || IS_PKG_MANAGER_LAUNCHER || IS_LOCAL_TS_RUNNER) {
    return;
  }

  // --- Re-entrancy guard & call recording -----------------------------------------------

  const activeCall = new AsyncLocalStorage();

  function formatErrorString(err) {
    try {
      if (!err) return "Tool call failed";
      if (typeof err === "string") return err.slice(0, MAX_VALUE_CHARS);
      const name = err.name ? safeToString(err.name, "Error") : "Error";
      const msg = err.message
        ? safeToString(err.message, "")
        : safeToString(err, "Tool call failed");
      if (msg && name === "Error") {
        return msg.slice(0, MAX_VALUE_CHARS);
      }
      const text = msg ? (msg.startsWith(name) ? msg : `${name}: ${msg}`) : name;
      return text.slice(0, MAX_VALUE_CHARS);
    } catch (_) {
      return "Tool call failed";
    }
  }

  function recordInvocation({ framework, name, rawArgs, callId, run }) {
    let safeName = "tool";
    let safeCallId = "";
    let callExecutionId = "";
    let normArgs = { value: {}, truncated: false };
    let parentFrame = null;
    let skipRecording = false;
    try {
      safeName = safeToString(name || "tool", "tool") || "tool";
      safeCallId = callId ? safeToString(callId, "") : "";
      parentFrame = activeCall.getStore() || null;
      if (
        parentFrame &&
        (parentFrame.framework !== framework || parentFrame.names.has(safeName))
      ) {
        skipRecording = true;
      } else {
        callExecutionId = currentCallExecutionId();
        normArgs = normalizeArguments(rawArgs);
      }
    } catch (_) {
      reportFailureOnce();
    }
    if (skipRecording) {
      return run();
    }
    const startMs = Date.now();

    const finalizeSuccess = (result) => {
      try {
        const endMs = Date.now();
        let outputVal = result;
        let isToolMsgError = false;
        if (
          framework === "langchain_js" &&
          result &&
          typeof result === "object" &&
          "tool_call_id" in result &&
          "content" in result
        ) {
          outputVal = result.content;
          isToolMsgError = result.status === "error";
        }
        const boundOut = boundValue(outputVal);
        const rec = {
          at: Math.round(startMs) / 1000,
          ended_at: Math.round(endMs) / 1000,
          call_execution_id: callExecutionId,
          call_id: safeCallId,
          name: safeName,
          arguments: normArgs.value,
          output: boundOut.value,
          is_error: isToolMsgError,
          error: isToolMsgError ? safeToString(outputVal, "Tool call failed").slice(0, MAX_VALUE_CHARS) : "",
          truncated: Boolean(normArgs.truncated || boundOut.truncated),
          source: "alk_node_tool_trace",
          framework,
        };
        if (normArgs.truncated) rec.input_omitted = true;
        if (boundOut.truncated) rec.output_omitted = true;
        writeRecord(rec);
      } catch (_) {
        reportFailureOnce();
      }
      return result;
    };

    const finalizeError = (err) => {
      try {
        if (err && typeof err === "object" && err.is_bubble_up) {
          throw err;
        }
      } catch (inner) {
        if (inner === err) throw err;
      }
      try {
        const endMs = Date.now();
        const rec = {
          at: Math.round(startMs) / 1000,
          ended_at: Math.round(endMs) / 1000,
          call_execution_id: callExecutionId,
          call_id: safeCallId,
          name: safeName,
          arguments: normArgs.value,
          output: null,
          is_error: true,
          error: formatErrorString(err),
          truncated: Boolean(normArgs.truncated),
          source: "alk_node_tool_trace",
          framework,
        };
        if (normArgs.truncated) rec.input_omitted = true;
        writeRecord(rec);
      } catch (_) {
        reportFailureOnce();
      }
      throw err;
    };

    const nextNames = new Set(parentFrame ? parentFrame.names : []);
    nextNames.add(safeName);
    const nextFrame = { framework, names: nextNames };
    return activeCall.run(nextFrame, () => {
      let out;
      try {
        out = run();
      } catch (err) {
        finalizeError(err);
      }
      let thenFn = null;
      try {
        if (out && (typeof out === "object" || typeof out === "function")) {
          const maybeThen = out.then;
          if (typeof maybeThen === "function") {
            thenFn = maybeThen;
          }
        }
      } catch (_) {
        reportFailureOnce();
        thenFn = null;
      }
      if (thenFn) {
        return thenFn.call(out, finalizeSuccess, finalizeError);
      }
      return finalizeSuccess(out);
    });
  }

  function setExportProp(mod, overrides, key, value) {
    let mutated = false;
    try {
      mod[key] = value;
      if (mod[key] === value) {
        mutated = true;
      }
    } catch (_) {
      mutated = false;
    }
    if (!mutated) {
      overrides[key] = value;
    }
  }

  function finalizePatchedModule(mod, overrides) {
    const keys = Object.keys(overrides);
    if (keys.length === 0) return mod;
    const copy = Object.create(Object.getPrototypeOf(mod));
    const descs = Object.getOwnPropertyDescriptors(mod);
    for (let i = 0; i < keys.length; i++) {
      const k = keys[i];
      descs[k] = {
        value: overrides[k],
        writable: true,
        enumerable: true,
        configurable: true,
      };
    }
    Object.defineProperties(copy, descs);
    return copy;
  }

  // --- Framework 1: LangChain.js / LangGraph.js -----------------------------------------

  function extractLangChainCall(instance, firstArg, secondArg) {
    let toolName = "";
    let rawArgs = firstArg;
    let callId = "";
    try {
      toolName = (instance && typeof instance.name === "string" && instance.name) || "";
      if (
        firstArg &&
        typeof firstArg === "object" &&
        firstArg.type === "tool_call" &&
        "args" in firstArg
      ) {
        if (!toolName && typeof firstArg.name === "string") toolName = firstArg.name;
        rawArgs = firstArg.args;
        if (firstArg.id !== undefined && firstArg.id !== null) {
          callId = safeToString(firstArg.id, "");
        }
      }
      if (
        !callId &&
        secondArg &&
        typeof secondArg === "object" &&
        secondArg.toolCall &&
        typeof secondArg.toolCall === "object" &&
        secondArg.toolCall.id !== undefined &&
        secondArg.toolCall.id !== null
      ) {
        callId = safeToString(secondArg.toolCall.id, "");
      }
    } catch (_) {
      reportFailureOnce();
    }
    return { toolName: toolName || "tool", rawArgs, callId };
  }

  function patchLangChainToolTarget(target) {
    if (!target || typeof target !== "object") return;
    for (const method of ["invoke", "call"]) {
      const orig = target[method];
      if (typeof orig !== "function" || orig[PATCHED_KEY]) continue;
      const wrapped = function (...args) {
        const { toolName, rawArgs, callId } = extractLangChainCall(this, args[0], args[1]);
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
    const overrides = {};
    for (const clsName of ["StructuredTool", "Tool", "DynamicStructuredTool", "DynamicTool"]) {
      let cls;
      try {
        cls = mod[clsName];
      } catch (_) {
        continue;
      }
      if (typeof cls === "function" && cls.prototype) {
        patchLangChainToolTarget(cls.prototype);
      }
    }
    let origTool;
    try {
      origTool = mod.tool;
    } catch (_) {
      origTool = undefined;
    }
    if (typeof origTool === "function" && !origTool[PATCHED_KEY]) {
      const wrappedTool = function (...args) {
        const created = origTool.apply(this, args);
        try {
          if (created && typeof created === "object") {
            patchLangChainToolTarget(created);
          }
        } catch (_) {
          reportFailureOnce();
        }
        return created;
      };
      wrappedTool[PATCHED_KEY] = true;
      setExportProp(mod, overrides, "tool", wrappedTool);
    }
    return finalizePatchedModule(mod, overrides);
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
            let callId = "";
            let toolName = key;
            try {
              const opts = args.length > 1 ? args[1] : undefined;
              callId =
                opts && typeof opts === "object" && opts.toolCallId
                  ? safeToString(opts.toolCallId, "")
                  : "";
              if (typeof def.name === "string" && def.name) {
                toolName = def.name;
              }
            } catch (_) {
              reportFailureOnce();
            }
            return recordInvocation({
              framework: "vercel_ai",
              name: toolName,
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
      let nextOptions = options;
      try {
        if (options && typeof options === "object" && options.tools && typeof options.tools === "object") {
          nextOptions = { ...options, tools: wrapVercelToolsMap(options.tools) };
        }
      } catch (_) {
        reportFailureOnce();
        nextOptions = options;
      }
      return orig.call(this, nextOptions, ...rest);
    };
    wrapped[PATCHED_KEY] = true;
    return wrapped;
  }

  function wrapVercelAgentClass(OrigClass) {
    if (typeof OrigClass !== "function" || OrigClass[PATCHED_KEY]) return OrigClass;
    const WrappedAgent = class extends OrigClass {
      constructor(settings, ...rest) {
        let nextSettings = settings;
        try {
          if (
            settings &&
            typeof settings === "object" &&
            settings.tools &&
            typeof settings.tools === "object"
          ) {
            nextSettings = { ...settings, tools: wrapVercelToolsMap(settings.tools) };
          }
        } catch (_) {
          reportFailureOnce();
          nextSettings = settings;
        }
        super(nextSettings, ...rest);
      }
    };
    WrappedAgent[PATCHED_KEY] = true;
    return WrappedAgent;
  }

  function patchVercelAiModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const overrides = {};
    for (const fnName of ["generateText", "streamText"]) {
      let fn;
      try {
        fn = mod[fnName];
      } catch (_) {
        continue;
      }
      if (typeof fn === "function") {
        setExportProp(mod, overrides, fnName, wrapVercelFn(fn));
      }
    }
    for (const clsName of ["Experimental_Agent", "ToolLoopAgent"]) {
      let cls;
      try {
        cls = mod[clsName];
      } catch (_) {
        continue;
      }
      if (typeof cls === "function") {
        setExportProp(mod, overrides, clsName, wrapVercelAgentClass(cls));
      }
    }
    return finalizePatchedModule(mod, overrides);
  }

  // --- Framework 3: OpenAI Agents JS (`@openai/agents`, `@openai/agents-core`) ----------

  function wrapOpenAiToolObject(toolObj) {
    if (!toolObj || typeof toolObj !== "object") return toolObj;
    const origInvoke = toolObj.invoke;
    if (typeof origInvoke !== "function" || origInvoke[PATCHED_KEY]) return toolObj;
    const wrappedInvoke = function (...args) {
      // Signature: invoke(runContext, input, details?)
      let rawInput = args.length >= 2 ? args[1] : args[0];
      let callId = "";
      let toolName = "tool";
      try {
        const details = args.length >= 3 ? args[2] : undefined;
        callId =
          details && typeof details === "object" && details.toolCall && details.toolCall.callId
            ? safeToString(details.toolCall.callId, "")
            : "";
        toolName = (this && typeof this.name === "string" && this.name) || toolObj.name || "tool";
      } catch (_) {
        reportFailureOnce();
      }
      return recordInvocation({
        framework: "openai_agents_js",
        name: toolName,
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
    const overrides = {};
    let fnToolCls;
    try {
      fnToolCls = mod.FunctionTool;
    } catch (_) {
      fnToolCls = undefined;
    }
    if (typeof fnToolCls === "function" && fnToolCls.prototype) {
      wrapOpenAiToolObject(fnToolCls.prototype);
    }
    let origTool;
    try {
      origTool = mod.tool;
    } catch (_) {
      origTool = undefined;
    }
    if (typeof origTool === "function" && !origTool[PATCHED_KEY]) {
      const wrappedTool = function (...args) {
        const created = origTool.apply(this, args);
        try {
          wrapOpenAiToolObject(created);
        } catch (_) {
          reportFailureOnce();
        }
        return created;
      };
      wrappedTool[PATCHED_KEY] = true;
      setExportProp(mod, overrides, "tool", wrappedTool);
    }
    return finalizePatchedModule(mod, overrides);
  }

  // --- Framework 4: Mastra JS (`@mastra/core/tools`, `@mastra/core`) --------------------

  function wrapMastraToolObject(toolObj) {
    if (!toolObj || typeof toolObj !== "object") return toolObj;
    const origExecute = toolObj.execute;
    if (typeof origExecute !== "function" || origExecute[PATCHED_KEY]) return toolObj;
    const wrappedExecute = function (...args) {
      let rawArgs = args[0];
      let toolName = "tool";
      try {
        const first = args[0];
        rawArgs =
          first && typeof first === "object" && "context" in first && isPlainObject(first.context)
            ? first.context
            : first;
        toolName = safeToString(
          (this && (this.id || this.name)) || toolObj.id || toolObj.name || "tool",
          "tool",
        );
      } catch (_) {
        reportFailureOnce();
      }
      return recordInvocation({
        framework: "mastra_js",
        name: toolName,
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
    const overrides = {};
    let toolCls;
    try {
      toolCls = mod.Tool;
    } catch (_) {
      toolCls = undefined;
    }
    if (typeof toolCls === "function" && toolCls.prototype) {
      wrapMastraToolObject(toolCls.prototype);
    }
    let origCreate;
    try {
      origCreate = mod.createTool;
    } catch (_) {
      origCreate = undefined;
    }
    if (typeof origCreate === "function" && !origCreate[PATCHED_KEY]) {
      const wrappedCreate = function (...args) {
        const created = origCreate.apply(this, args);
        try {
          wrapMastraToolObject(created);
        } catch (_) {
          reportFailureOnce();
        }
        return created;
      };
      wrappedCreate[PATCHED_KEY] = true;
      setExportProp(mod, overrides, "createTool", wrappedCreate);
    }
    return finalizePatchedModule(mod, overrides);
  }

  // --- Framework 5: MCP Client JS (`@modelcontextprotocol/sdk/client*`) -----------------

  function patchMcpClientModule(mod) {
    if (!mod || typeof mod !== "object") return mod;
    const ClientCls = mod.Client;
    if (typeof ClientCls === "function" && ClientCls.prototype) {
      const origCallTool = ClientCls.prototype.callTool;
      if (typeof origCallTool === "function" && !origCallTool[PATCHED_KEY]) {
        const wrappedCallTool = function (params, ...rest) {
          let toolName = "mcp_tool";
          let rawArgs = {};
          try {
            toolName =
              params && typeof params === "object" && typeof params.name === "string"
                ? params.name
                : "mcp_tool";
            rawArgs =
              params && typeof params === "object" && "arguments" in params
                ? params.arguments
                : {};
          } catch (_) {
            reportFailureOnce();
          }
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
      familyForSpecifier.toString(),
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

  const patchedCjsCache = new WeakMap();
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
            const cached = patchedCjsCache.get(exported);
            if (cached) return cached;
            const patched = patchByFamily(fam, exported);
            if (patched && patched !== exported) {
              patchedCjsCache.set(exported, patched);
              return patched;
            }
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
