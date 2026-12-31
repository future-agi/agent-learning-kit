"use strict";

// The framework an import specifier names, shared by the CJS and ESM sides of tool_trace_node.cjs.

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

exports.familyForSpecifier = familyForSpecifier;

