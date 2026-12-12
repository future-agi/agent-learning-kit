/**
 * Same-origin API client for simulated web apps.
 *
 * Reads the site key from `<meta name="alk-site-key" content="...">` and attaches
 * `x-alk-site-key` plus `Content-Type: application/json` to every same-origin request.
 */

export const SITE_KEY_HEADER = "x-alk-site-key";
const SESSION_STORAGE_KEY = "alk_portal_session";
const ALLOWED_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE"]);

/**
 * Read the site key injected into `<meta name="alk-site-key">`.
 * @returns {string}
 */
export function readSiteKey() {
  if (typeof document === "undefined") {
    return "";
  }
  const meta = document.querySelector('meta[name="alk-site-key"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

function readPortalSessionToken() {
  if (typeof window === "undefined") {
    return "";
  }
  try {
    const raw = window.sessionStorage.getItem(SESSION_STORAGE_KEY);
    if (!raw) {
      return "";
    }
    const parsed = JSON.parse(raw);
    return parsed && parsed.session_token ? String(parsed.session_token) : "";
  } catch (_err) {
    return "";
  }
}

const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;

function normalizeSameOriginPath(path) {
  if (typeof path !== "string" || !path.trim()) {
    throw new Error("API path must be a non-empty same-origin path starting with '/'");
  }
  if (CONTROL_CHAR_RE.test(path)) {
    throw new Error("Control characters are forbidden in API path");
  }
  const trimmed = path.trim();
  if (trimmed.charCodeAt(0) !== 47 || trimmed.charCodeAt(1) === 47 || trimmed.includes("\\")) {
    throw new Error("External or protocol-relative URLs are forbidden: " + trimmed);
  }
  return trimmed;
}

/**
 * Issue a same-origin JSON HTTP request with `x-alk-site-key` attached.
 *
 * @param {string} method HTTP verb (GET, POST, PUT, PATCH, DELETE)
 * @param {string} path Same-origin path starting with '/'
 * @param {Record<string, unknown> | null | undefined} [body] Optional JSON request body
 * @param {{ headers?: Record<string, string>, signal?: AbortSignal }} [options] Optional request options
 * @returns {Promise<unknown>}
 */
export async function apiRequest(method, path, body, options = {}) {
  const resolvedMethod = String(method || "POST").toUpperCase();
  if (!ALLOWED_METHODS.has(resolvedMethod)) {
    throw new Error("Unsupported HTTP method: " + resolvedMethod);
  }
  const safePath = normalizeSameOriginPath(path);

  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };

  const siteKey = readSiteKey();
  if (siteKey) {
    headers[SITE_KEY_HEADER] = siteKey;
  }
  const sessionToken = readPortalSessionToken();
  if (sessionToken && !headers["X-Portal-Session"]) {
    headers["X-Portal-Session"] = sessionToken;
  }

  const fetchOptions =
    resolvedMethod === "POST"
      ? { method: "POST", headers, credentials: "same-origin" }
      : { method: resolvedMethod, headers, credentials: "same-origin" };

  if (options.signal) {
    fetchOptions.signal = options.signal;
  }
  if (body !== undefined && body !== null && resolvedMethod !== "GET") {
    fetchOptions.body = JSON.stringify(body);
  }

  const response = await fetch(safePath, fetchOptions);
  if (response.status === 204) {
    return null;
  }

  let data = null;
  try {
    data = await response.json();
  } catch (_err) {
    data = null;
  }

  if (!response.ok) {
    const message =
      (data && (data.error || data.message || data.detail)) ||
      "Request failed with status " + response.status;
    const err = new Error(String(message));
    err.status = response.status;
    err.data = data;
    throw err;
  }

  if (data && typeof data === "object" && Object.prototype.hasOwnProperty.call(data, "ok")) {
    if (data.ok !== true) {
      const err = new Error(String(data.error || "Request failed"));
      err.status = response.status;
      err.data = data;
      throw err;
    }
    if (Object.prototype.hasOwnProperty.call(data, "result")) {
      return data.result;
    }
  }

  return data;
}

/**
 * Call a direct WorldTools endpoint using POST.
 *
 * @param {string} toolName Registered tool name
 * @param {Record<string, unknown>} [payload] Tool arguments
 * @returns {Promise<unknown>}
 */
export function callTool(toolName, payload = {}) {
  const safeTool = String(toolName || "").trim();
  if (!safeTool) {
    throw new Error("Tool name must be non-empty");
  }
  return apiRequest("POST", "/api/" + encodeURIComponent(safeTool), payload);
}

function interpolatePathTemplate(template, params = {}) {
  const missing = [];
  const resolved = String(template).replace(/\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (_match, key) => {
    const value = params[key];
    if (value === undefined || value === null || value === "") {
      missing.push(key);
      return "";
    }
    return encodeURIComponent(String(value));
  });
  if (missing.length > 0) {
    throw new Error("Missing required path parameter(s): " + missing.join(", "));
  }
  return resolved;
}

function appendQueryParams(path, query) {
  if (!query || typeof query !== "object") {
    return path;
  }
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null) {
      continue;
    }
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item !== undefined && item !== null) {
          search.append(key, String(item));
        }
      }
    } else {
      search.set(key, String(value));
    }
  }
  const qs = search.toString();
  if (!qs) {
    return path;
  }
  return path + (path.includes("?") ? "&" : "?") + qs;
}

/**
 * Build a typed same-origin client bound to declared route aliases.
 *
 * @param {Array<{ method: string, path_template: string, tool?: string | null, name?: string }> | { routes: Array<{ method: string, path_template: string, tool?: string | null, name?: string }> }} routeSpec
 */
export function createRouteClient(routeSpec) {
  const list = Array.isArray(routeSpec)
    ? routeSpec
    : routeSpec && Array.isArray(routeSpec.routes)
      ? routeSpec.routes
      : [];

  const registry = new Map();
  const client = {
    routes: list.map((route) => ({ ...route })),
    call(routeKey, callOptions = {}) {
      const fn = registry.get(routeKey);
      if (!fn) {
        throw new Error("Unknown route alias: " + routeKey);
      }
      return fn(callOptions);
    },
  };

  for (const route of list) {
    if (!route || typeof route.path_template !== "string") {
      continue;
    }
    const method = String(route.method || "GET").toUpperCase();
    const key = String(route.name || route.tool || method + "_" + route.path_template);

    const invoke = (callOptions = {}) => {
      const { params, query, body, headers, signal } = callOptions || {};
      const resolvedPath = appendQueryParams(
        interpolatePathTemplate(route.path_template, params),
        query
      );
      return apiRequest(method, resolvedPath, body, { headers, signal });
    };

    registry.set(key, invoke);
    if (!Object.prototype.hasOwnProperty.call(client, key)) {
      client[key] = invoke;
    }
  }

  return client;
}
