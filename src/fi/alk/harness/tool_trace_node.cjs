"use strict";

const childProcess = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const nodeModule = require("node:module");
const path = require("node:path");

const TOKEN = "ALK_HOOK_AUTH_TOKEN";
const REGISTER = "alk.tool_trace.langchain";
const PATCHED = Symbol.for("alk.tool_trace.patched");
const MAX_LINE = 65536;
const PACKAGE_RUNNER = /^(?:npm|npx|pnpm|pnpx|yarn|yarnpkg|corepack)(?:-cli)?(?:\.[cm]?js)?$/;
const TOOLS_MODULE = "/@langchain/core/dist/tools/index\\.[cm]?js$";
const REGISTER_CALL = `\n;if (typeof StructuredTool === "function") globalThis[Symbol.for("${REGISTER}")]?.(StructuredTool);\n`;

const tracePath = String(process.env.HARNESS_TOOL_TRACE || "").trim();
const token = String(process.env[TOKEN] || "").trim();

function callExecutionId() {
  const candidates = [
    process.env.FI_SIMULATION_CALL_FILE,
    process.env.ALK_CALL_EXECUTION_FILE,
    path.join(path.dirname(path.dirname(tracePath)), "simulation_call_execution_id"),
  ];
  for (const candidate of candidates) {
    if (!candidate) continue;
    try {
      const id = fs.readFileSync(candidate, "utf8").split(/\r?\n/, 1)[0].trim();
      if (id) return id;
    } catch (_) {
      continue;
    }
  }
  return "";
}

function canonical(record) {
  const pairs = Object.keys(record)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${JSON.stringify(record[key])}`);
  return `{${pairs.join(",")}}`.replace(
    /[\u007f-\uffff]/g,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}

function signedLine(record) {
  const body = canonical(record);
  if (!token) return body;
  const signature = crypto.createHmac("sha256", token).update(body).digest("hex");
  return canonical({ ...record, _alk_sig: signature });
}

function asText(value) {
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value) ?? "null";
  } catch (_) {
    return String(value);
  }
}

function record(tool, input, answer, failed, started, config) {
  try {
    const toolCall = input && input.type === "tool_call" && input.args !== undefined ? input : null;
    const message = answer && typeof answer === "object" && "tool_call_id" in answer && "content" in answer;
    const entry = {
      name: String(tool.name),
      arguments: asText(toolCall ? toolCall.args : input),
      output: asText(message ? answer.content : answer),
      is_error: failed || Boolean(message && answer.status === "error"),
      at: started,
      ended_at: Date.now() / 1000,
      source: "otel",
      scope: "alk_langchain_js",
    };
    const callId = toolCall?.id ?? config?.toolCall?.id;
    if (typeof callId === "string" && callId) entry.call_id = callId;
    const execution = callExecutionId();
    if (execution) entry.call_execution_id = execution;
    let line = signedLine(entry);
    if (line.length > MAX_LINE) {
      line = signedLine({
        ...entry,
        arguments: "<truncated>",
        output: "<truncated>",
        input_omitted: true,
        output_omitted: true,
      });
    }
    fs.appendFileSync(tracePath, `${line}\n`);
  } catch (_) {
    process.stderr.write("tool trace hook: failed\n");
  }
}

function watchTools(StructuredTool) {
  const original = StructuredTool.prototype.call;
  if (typeof original !== "function" || original[PATCHED]) return;
  const call = async function call(input, config, ...rest) {
    const started = Date.now() / 1000;
    let answer;
    try {
      answer = await original.call(this, input, config, ...rest);
    } catch (error) {
      if (!error?.is_bubble_up) record(this, input, String(error?.message ?? error), true, started, config);
      throw error;
    }
    record(this, input, answer, false, started, config);
    return answer;
  };
  call[PATCHED] = true;
  StructuredTool.prototype.call = call;
}

function watchModules() {
  Object.defineProperty(globalThis, Symbol.for(REGISTER), { value: watchTools });
  const target = new RegExp(TOOLS_MODULE);
  const compile = nodeModule.prototype._compile;
  nodeModule.prototype._compile = function _compile(content, filename, ...rest) {
    const source = target.test(String(filename)) ? `${content}${REGISTER_CALL}` : content;
    return compile.call(this, source, filename, ...rest);
  };
  if (typeof nodeModule.register !== "function") return;
  const loader = [
    `const target = new RegExp(${JSON.stringify(TOOLS_MODULE)});`,
    "export async function load(url, context, nextLoad) {",
    "  const loaded = await nextLoad(url, context);",
    "  if (loaded.format !== 'module' || !loaded.source || !target.test(url.split('?')[0])) return loaded;",
    "  const text = typeof loaded.source === 'string' ? loaded.source : Buffer.from(loaded.source).toString('utf8');",
    `  return { ...loaded, source: text + ${JSON.stringify(REGISTER_CALL)} };`,
    "}",
  ].join("\n");
  nodeModule.register(`data:text/javascript;base64,${Buffer.from(loader, "utf8").toString("base64")}`);
}

function passTokenToNodeChildren() {
  const spawn = childProcess.ChildProcess.prototype.spawn;
  childProcess.ChildProcess.prototype.spawn = function (options) {
    const pairs = options?.envPairs;
    const hooked =
      options?.file === process.execPath &&
      Array.isArray(pairs) &&
      pairs.some((pair) => pair.startsWith("NODE_OPTIONS=") && pair.includes(__filename));
    if (!hooked) return spawn.call(this, options);
    const kept = pairs.filter((pair) => !pair.startsWith(`${TOKEN}=`));
    return spawn.call(this, { ...options, envPairs: [...kept, `${TOKEN}=${token}`] });
  };
}

if (tracePath && !PACKAGE_RUNNER.test(path.basename(process.argv[1] || ""))) {
  delete process.env[TOKEN];
  try {
    if (token) passTokenToNodeChildren();
    watchModules();
  } catch (_) {
    process.stderr.write("tool trace hook: failed\n");
  }
}
