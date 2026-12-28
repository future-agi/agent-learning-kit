// ESM customization hooks for tool_trace_node.cjs.
// Loaded from a short file:// URL via module.register() so Node.js stack traces
// never inline multi-KB base64 data: URLs that push real error messages out of log tails.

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

export async function resolve(specifier, context, nextResolve) {
  if (typeof specifier === "string" && specifier.includes("__alk_tt_raw__=1")) {
    return nextResolve(specifier, context);
  }
  const resolved = await nextResolve(specifier, context);
  if (!resolved || !resolved.url || !resolved.url.startsWith("file:")) {
    return resolved;
  }
  if (resolved.format === "commonjs") return resolved;
  const fam = familyForSpecifier(specifier);
  if (fam) {
    const sep = resolved.url.includes("?") ? "&" : "?";
    return {
      ...resolved,
      url: resolved.url + sep + "__alk_tt_fam__=" + encodeURIComponent(fam),
      shortCircuit: true,
    };
  }
  return resolved;
}

const SHADOW_EXPORTS = {
  langchain: ["tool"],
  vercel_ai: ["generateText", "streamText", "Experimental_Agent", "ToolLoopAgent"],
  openai_agents: ["tool"],
  mastra: ["createTool"],
  mcp_client: [],
};

export async function load(url, context, nextLoad) {
  if (typeof url !== "string" || !url.includes("__alk_tt_")) {
    return nextLoad(url, context);
  }
  const parsed = new URL(url);
  if (parsed.searchParams.has("__alk_tt_raw__")) {
    parsed.searchParams.delete("__alk_tt_raw__");
    return nextLoad(parsed.href, context);
  }
  const fam = parsed.searchParams.get("__alk_tt_fam__");
  if (!fam) return nextLoad(url, context);
  parsed.searchParams.delete("__alk_tt_fam__");
  const cleanUrl = parsed.href;
  const loaded = await nextLoad(cleanUrl, context);
  if (!loaded || loaded.format !== "module") return loaded;
  const rawText =
    typeof loaded.source === "string"
      ? loaded.source
      : Buffer.from(loaded.source || "").toString("utf8");
  const rawUrl =
    cleanUrl + (cleanUrl.includes("?") ? "&" : "?") + "__alk_tt_raw__=1";
  const hasDefault =
    /\bexport\s+default\b|\bexport\s*\{[^}]*\b(?:as\s+)?default\b/.test(rawText);
  const lines = [
    "import * as __alk_ns from " + JSON.stringify(rawUrl) + ";",
    'const __alk_wrapped = globalThis[Symbol.for("alk.tool_trace.esm")]?.wrapModule(' +
      JSON.stringify(fam) +
      ", Object.assign({}, __alk_ns)) || __alk_ns;",
    "export * from " + JSON.stringify(rawUrl) + ";",
  ];
  const shadows = SHADOW_EXPORTS[fam] || [];
  for (const name of shadows) {
    lines.push(
      "export const " +
        name +
        " = __alk_wrapped[" +
        JSON.stringify(name) +
        "];",
    );
  }
  if (hasDefault) lines.push("export default __alk_ns.default;");
  return { format: "module", source: lines.join("\n") + "\n", shortCircuit: true };
}
