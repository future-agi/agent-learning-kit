"use strict";

// Node child-propagation program checks and script-reading constants, shared by
// `simulation_mark_node.cjs` and `tool_trace_node.cjs`. Program Sets stay private
// inside this module so untrusted code cannot mutate the exported checks. The
// Python copy in `simulation_mark_bootstrap.py` is kept equal by tests.

const setHas = Function.prototype.call.bind(Set.prototype.has);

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

function isNodeProgram(name) {
  return typeof name === "string" && setHas(NODE_PROGRAMS, name);
}

function isPackageManagerProgram(name) {
  return typeof name === "string" && setHas(PACKAGE_MANAGER_PROGRAMS, name);
}

function isToolchainName(name) {
  return typeof name === "string" && setHas(TOOLCHAIN_NAMES, name);
}

function isSystemShell(file) {
  return typeof file === "string" && setHas(SYSTEM_SHELLS, file);
}

function isPackageManagerFile(file) {
  if (typeof file !== "string" || !file) return false;
  const normalized = file.replace(/\\/g, "/");
  const base = normalized.slice(normalized.lastIndexOf("/") + 1).toLowerCase();
  return (
    setHas(PACKAGE_MANAGER_FILES, base) ||
    /\/(?:pnpm|npm|yarn|corepack)\//i.test(normalized)
  );
}

function listProgramGroups() {
  return Object.freeze({
    nodePrograms: Object.freeze([...NODE_PROGRAMS]),
    packageManagerPrograms: Object.freeze([...PACKAGE_MANAGER_PROGRAMS]),
    toolchainNames: Object.freeze([...TOOLCHAIN_NAMES]),
    packageManagerFiles: Object.freeze([...PACKAGE_MANAGER_FILES]),
    systemShells: Object.freeze([...SYSTEM_SHELLS]),
  });
}

module.exports = Object.freeze({
  SCRIPT_START_BYTES,
  isNodeProgram,
  isPackageManagerFile,
  isPackageManagerProgram,
  isSystemShell,
  isToolchainName,
  listProgramGroups,
});
