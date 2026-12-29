"use strict";

// Node child-propagation program lists and script-reading constants, shared by
// `simulation_mark_node.cjs` and `tool_trace_node.cjs`. The Python copy in
// `simulation_mark_bootstrap.py` is kept equal by tests.

// bun is left out of NODE_PROGRAMS: it does not load the mark hook, so it would keep the key.
const NODE_PROGRAMS = new Set(["node", "nodejs", "tsx", "ts-node"]);
const PACKAGE_MANAGER_PROGRAMS = new Set(["npm", "npx", "pnpm", "yarn"]);
const TOOLCHAIN_NAMES = new Set([
  ...NODE_PROGRAMS,
  ...PACKAGE_MANAGER_PROGRAMS,
  "bun",
]);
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

function isPackageManagerFile(file) {
  if (typeof file !== "string" || !file) return false;
  const normalized = file.replace(/\\/g, "/");
  const base = normalized.slice(normalized.lastIndexOf("/") + 1).toLowerCase();
  return (
    PACKAGE_MANAGER_FILES.has(base) ||
    /\/(?:pnpm|npm|yarn|corepack)\//i.test(normalized)
  );
}

module.exports = {
  NODE_PROGRAMS,
  PACKAGE_MANAGER_PROGRAMS,
  TOOLCHAIN_NAMES,
  PACKAGE_MANAGER_FILES,
  SCRIPT_START_BYTES,
  SYSTEM_SHELLS,
  isPackageManagerFile,
};
