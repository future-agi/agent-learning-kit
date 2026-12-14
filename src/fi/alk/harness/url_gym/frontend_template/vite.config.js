import fs from "node:fs";
import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

function stripQueryAndHash(id) {
  return String(id || "").split(/[?#]/, 1)[0];
}

function safeRealpathOrResolve(targetPath) {
  const resolved = path.resolve(targetPath);
  try {
    return fs.realpathSync(resolved);
  } catch {
    // Walk up to the nearest existing ancestor so symlinks in parent dirs are still resolved.
    let current = resolved;
    const tail = [];
    while (true) {
      const parent = path.dirname(current);
      if (parent === current) {
        return resolved;
      }
      tail.unshift(path.basename(current));
      current = parent;
      try {
        return path.join(fs.realpathSync(current), ...tail);
      } catch {
        // continue walking up
      }
    }
  }
}

function isWithinRoot(candidatePath, allowedRoot) {
  if (!allowedRoot) return false;
  const rel = path.relative(allowedRoot, candidatePath);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function alkSandboxFsGuard() {
  let rootReal = safeRealpathOrResolve(process.cwd());
  let nodeModulesReal = null;

  function refreshRoots(configRoot) {
    rootReal = safeRealpathOrResolve(configRoot || process.cwd());
    const nm = path.join(rootReal, "node_modules");
    nodeModulesReal = fs.existsSync(nm) ? safeRealpathOrResolve(nm) : null;
  }

  function isAllowedRealpath(realPath) {
    return (
      isWithinRoot(realPath, rootReal) ||
      (nodeModulesReal !== null && isWithinRoot(realPath, nodeModulesReal))
    );
  }

  function decodeAndClean(raw) {
    let cleaned = stripQueryAndHash(raw);
    if (cleaned.includes("\0")) {
      throw new Error(`alk_vite_sandbox_fs_denied: null byte in specifier: ${raw}`);
    }
    try {
      cleaned = decodeURIComponent(cleaned);
    } catch {
      throw new Error(`alk_vite_sandbox_fs_denied: malformed URI encoding: ${raw}`);
    }
    if (cleaned.includes("\0")) {
      throw new Error(`alk_vite_sandbox_fs_denied: encoded null byte in specifier: ${raw}`);
    }
    return cleaned;
  }

  function assertPathInsideSandbox(candidatePath, rawLabel, { allowNodeModules = true } = {}) {
    const real = safeRealpathOrResolve(candidatePath);
    const allowed = allowNodeModules
      ? isAllowedRealpath(real)
      : isWithinRoot(real, rootReal);
    if (!allowed) {
      throw new Error(
        `alk_vite_sandbox_fs_denied: path escapes site source root: ${rawLabel}`
      );
    }
    return real;
  }

  function assertSpecifierAllowed(rawSource, importer) {
    if (!rawSource || typeof rawSource !== "string") return;
    if (rawSource.startsWith("\0")) {
      const inner = rawSource.slice(1);
      if (inner.startsWith("/") || inner.includes("..")) {
        const cleanedInner = decodeAndClean(inner);
        assertPathInsideSandbox(cleanedInner, rawSource);
      }
      return;
    }

    const cleaned = decodeAndClean(rawSource).trim();
    if (!cleaned) return;
    if (/^(?:https?:|data:|blob:|mailto:)/i.test(cleaned)) return;

    if (
      cleaned.includes("\\") ||
      cleaned.startsWith("/@fs/") ||
      cleaned === "/@fs" ||
      cleaned.startsWith("/@id/") ||
      /^file:/i.test(cleaned)
    ) {
      throw new Error(
        `alk_vite_sandbox_fs_denied: forbidden host filesystem specifier: ${rawSource}`
      );
    }

    if (path.isAbsolute(cleaned)) {
      // Allow Vite root-relative paths (e.g. "/src/main.jsx") ONLY when the target exists
      // inside rootReal; NEVER allow Vite to fall through to OS absolute paths like "/etc/hosts".
      const withinProject = path.resolve(rootReal, "." + cleaned);
      const withinProjectReal = safeRealpathOrResolve(withinProject);
      if (isWithinRoot(withinProjectReal, rootReal) && fs.existsSync(withinProjectReal)) {
        return;
      }
      // Also allow already-resolved absolute paths strictly within rootReal or locked node_modules.
      assertPathInsideSandbox(cleaned, rawSource);
      return;
    }

    if (cleaned.startsWith(".") || cleaned.includes("..")) {
      const importerClean = importer ? stripQueryAndHash(importer).replace(/^\0/, "") : "";
      const baseDir =
        importerClean && path.isAbsolute(importerClean)
          ? path.dirname(importerClean)
          : rootReal;
      const resolved = path.resolve(baseDir, cleaned);
      assertPathInsideSandbox(resolved, rawSource);
    }
  }

  return {
    name: "alk-sandbox-fs-guard",
    enforce: "pre",
    configResolved(config) {
      refreshRoots(config.root);
    },
    async resolveId(source, importer, options) {
      assertSpecifierAllowed(source, importer);
      // Let Vite resolve allowed specifiers, then double-check the resolved realpath.
      if (!source || source.startsWith("\0")) return null;
      const resolved = await this.resolve(source, importer, {
        ...options,
        skipSelf: true,
      });
      if (resolved && resolved.id && !resolved.external) {
        if (resolved.id.startsWith("\0")) {
          const inner = resolved.id.slice(1);
          if (inner.startsWith("/") || inner.includes("..")) {
            assertPathInsideSandbox(decodeAndClean(inner), resolved.id);
          }
        } else {
          const cleaned = decodeAndClean(resolved.id);
          if (path.isAbsolute(cleaned) || cleaned.startsWith(".") || cleaned.includes("..")) {
            assertPathInsideSandbox(cleaned, resolved.id);
          }
        }
      }
      return resolved;
    },
    load(id) {
      if (!id) return null;
      if (id.startsWith("\0")) {
        const inner = id.slice(1);
        if (inner.startsWith("/") || inner.includes("..")) {
          assertPathInsideSandbox(decodeAndClean(inner), id);
        }
        return null;
      }
      const cleaned = decodeAndClean(id);
      if (cleaned.startsWith("/@fs/") || /^file:/i.test(cleaned)) {
        throw new Error(`alk_vite_sandbox_fs_denied: forbidden load id: ${id}`);
      }
      if (path.isAbsolute(cleaned) || cleaned.startsWith(".") || cleaned.includes("..")) {
        assertPathInsideSandbox(cleaned, id);
      }
      return null;
    },
    transform(code, id) {
      if (!id || id.startsWith("\0")) return null;
      const cleaned = decodeAndClean(id);
      const real = safeRealpathOrResolve(cleaned);
      // Skip locked third-party packages inside node_modules.
      if (nodeModulesReal !== null && isWithinRoot(real, nodeModulesReal)) {
        return null;
      }
      assertPathInsideSandbox(real, id, { allowNodeModules: false });

      // Block import.meta.glob / import.meta.globEager (including bracket/whitespace variants)
      // before vite:import-glob can call fast-glob on the host filesystem.
      if (
        /\bimport\s*\.\s*meta\s*(?:\.\s*glob(?:Eager)?\b|\[\s*["'`]glob(?:Eager)?["'`]\s*\])/.test(
          code
        )
      ) {
        throw new Error(
          `alk_vite_sandbox_fs_denied: import.meta.glob is forbidden in site source: ${path.relative(rootReal, real)}`
        );
      }

      // Guard `new URL("...", import.meta.url)` static asset resolution before vite:asset-import-meta-url.
      const importMetaUrlRe =
        /\bnew\s+URL\s*\(\s*["'`]([^"'`]+)["'`]\s*,\s*import\s*\.\s*meta\s*\.\s*url\s*\)/g;
      for (const match of code.matchAll(importMetaUrlRe)) {
        const ref = (match[1] || "").trim();
        if (ref) assertSpecifierAllowed(ref, real);
      }

      // Guard CSS @import and url(...) references against host filesystem escapes.
      if (/\.(?:css|scss|sass|less|pcss)$/i.test(cleaned)) {
        const cssImportRe = /@import\s+(?:url\(\s*)?(?:["']([^"']+)["']|([^)\s;]+))/gi;
        for (const match of code.matchAll(cssImportRe)) {
          const ref = (match[1] || match[2] || "").trim();
          if (ref) assertSpecifierAllowed(ref, real);
        }
        const cssUrlRe = /url\(\s*(?:["']([^"']+)["']|([^)\s]+))\s*\)/gi;
        for (const match of code.matchAll(cssUrlRe)) {
          const ref = (match[1] || match[2] || "").trim();
          if (ref) assertSpecifierAllowed(ref, real);
        }
      }
      return null;
    },
    transformIndexHtml: {
      order: "pre",
      handler(html) {
        const tagAttrRe = /<(?:script|link|img|source)\b[^>]*\b(?:src|href)\s*=\s*["']([^"']+)["']/gi;
        for (const match of html.matchAll(tagAttrRe)) {
          const ref = (match[1] || "").trim();
          if (ref) assertSpecifierAllowed(ref, path.join(rootReal, "index.html"));
        }
        return html;
      },
    },
  };
}

export default defineConfig({
  base: "/",
  cacheDir: ".vite-cache",
  envDir: ".alk-empty-env",
  publicDir: false,
  css: {
    postcss: {},
  },
  plugins: [alkSandboxFsGuard(), react()],
  worker: {
    plugins: () => [alkSandboxFsGuard()],
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
    assetsInlineLimit: 0,
    modulePreload: {
      polyfill: false,
    },
  },
});
