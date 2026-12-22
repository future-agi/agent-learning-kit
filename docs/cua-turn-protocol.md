# Remote CUA Turn Protocol (`alk.cua-turn.v1`)

This document specifies the outbound HTTPS turn protocol used by the `cua_endpoint` connector to let an external computer-use agent drive a Future AGI sandboxed browser or desktop environment.

## Why Outbound Turns (No Raw CDP / VNC Exposure)

Future AGI sandboxes deliberately do **not** expose raw Chrome DevTools Protocol (CDP), VNC (`x11vnc`), or the desktop action daemon (`alk-desktopd`) inbound:

1. **Loopback-only by design.** `CdpProxy`, `alk-desktopd`, and `x11vnc` (`-localhost -rfbauth`) bind strictly to loopback inside the sandbox.
2. **HTTP-only ingress relay.** The platform ingress relay does not terminate or proxy raw WebSocket upgrades.
3. **Reset, recording, and guard guarantees.** Routing agent actions through the sandbox's `SurfaceExecutor` guarantees clean per-trial `BrowserContext` resets, visual evidence capture, URL/egress enforcement, and anti-spoof CUA guards.

Requests asking for `agent.config.surface_access` of `"raw_cdp"` or `"raw_vnc"` are rejected at job creation with `remote_raw_surface_unsupported`. Run the agent inside the sandbox (code repository medium) if it must talk directly to `ALK_BROWSER_CDP_URL` or `DISPLAY`.

## Transport & Authentication

- **Method & URL:** `POST <source.endpoint>` (HTTPS required; IP literals and internal/single-label hostnames are refused).
- **Egress:** The endpoint hostname is automatically added to the sandbox's outbound egress allowlist.
- **Headers:**
  - `Content-Type: application/json`
  - `X-FI-Episode-Id: <episode_id>`
  - `Authorization: Bearer <CUA_ENDPOINT_TOKEN>` (sent **only** when the `CUA_ENDPOINT_TOKEN` secret ref is configured on the job).

## Request Body

```json
{
  "protocol": "alk.cua-turn.v1",
  "episode_id": "exec-1234",
  "step": 0,
  "task": {
    "instruction": "Approve invoice INV-42 in the billing portal.",
    "start_url": "https://portal.acme.test/invoices",
    "surface": "browser",
    "reference_png_b64": "<optional base64 PNG target image, sent on step 0 only>"
  },
  "observation": {
    "screenshot_png_b64": "<base64-encoded PNG>",
    "url": "https://portal.acme.test/invoices",
    "a11y_tree": [],
    "viewport": {
      "width": 1280,
      "height": 800
    }
  },
  "last_results": [
    {
      "ok": true
    }
  ],
  "tools": [
    {
      "name": "browser_click",
      "description": "Click an element by CSS selector or viewport coordinates (x, y).",
      "input_schema": {
        "type": "object",
        "properties": {
          "selector": { "type": "string" },
          "x": { "type": "number" },
          "y": { "type": "number" },
          "coord_space": { "type": "string", "enum": ["pixel", "normalized_1000"] },
          "button": { "type": "string", "enum": ["left", "middle", "right"] }
        }
      }
    }
  ]
}
```

### Data & Screenshot Scope

Screenshots leave the sandbox in `observation.screenshot_png_b64`. For simulated environments, screenshots contain only synthetic simulated-site data. For eval-only live-site runs (`browser_allowed_sites`), screenshots may contain data rendered from the allowlisted live site.

When a task declares `surface_task.reference_image`, its base64-encoded PNG bytes are sent once in `task.reference_png_b64` on `step == 0` only (omitted on later steps). When a task sets `surface_task.observation: "screenshot"`, `observation.a11y_tree` is always sent as `[]`.

## Response Body

The endpoint must return HTTP `200` with a JSON object matching `TurnResponse` (`extra="forbid"` — unknown keys are rejected):

```json
{
  "actions": [
    {
      "tool": "browser_click",
      "arguments": { "selector": "#approve-inv-42" }
    }
  ],
  "done": false,
  "message": "Clicking the approve button for INV-42."
}
```

| Field | Type | Constraints |
|---|---|---|
| `actions` | array of `{ "tool": string, "arguments": object }` | At most **10** actions per turn. Every `tool` must be in the `tools` list sent in the request. |
| `done` | boolean | Required. Set `true` when the agent has finished (after executing any actions in this turn). |
| `message` | string | Optional, default `""`, max **4000** characters. Recorded in the scenario transcript. |

Every response field is treated as untrusted input: navigation URLs are validated with `validate_safe_url` and enforced by the sandbox `EgressProxy`, and action execution failures are returned in the next turn's `last_results[i].error` without aborting the episode.

## Limits & Error Mapping

| Limit | Value |
|---|---|
| Max response size | **2 MiB** (`2,097,152` bytes), enforced via a streaming byte cap |
| Per-turn timeout | **60 seconds** |
| Network retries | **1 retry** on TCP/TLS connect error; **0 retries** on `4xx` responses |

| Condition | Harness `CallAborted` Code |
|---|---|
| HTTP `401` or `403` | `target_auth_failed` |
| Turn timeout (> 60 s) | `target_timeout` |
| Invalid JSON, extra/missing fields, > 2 MiB body, > 10 actions, or message > 4000 chars | `target_protocol_error` |
| Tool name not in request `tools` | `policy_protocol_error` |
| Other HTTP `4xx`/`5xx` or connect failure after retry | `target_agent_failed` |

## Build-Time Validation Probe

Before an environment build completes, ALK runs a single-turn validation probe (`max_turns=1`, up to 10 actions, 90 s overall deadline with up to 30 s reserved for surface observation and the full 60 s per-turn timeout for the endpoint) against `<source.endpoint>` using a representative scenario and a real sandbox browser or desktop surface. Validation requests carry `X-FI-Episode-Id: validate-<id>` and the optional `Authorization: Bearer <CUA_ENDPOINT_TOKEN>` header. Any valid HTTP `200` `TurnResponse` (whether `done: true` or `done: false`) passes the probe, and the world is reset before baseline certification so probe actions do not affect stored baselines.

Endpoint failures during this probe fail the build immediately as agent-owned errors (no LLM repair rounds) using closed build failure codes. Sandbox-side failures (no surface attached, screenshot/observe timeout) are platform errors and are not attributed to the endpoint.

| Condition | Build Failure Code |
|---|---|
| HTTP `401` or `403` | `cua_endpoint_auth_failed` |
| Endpoint did not reply within the 60 s turn timeout or before the probe deadline | `cua_endpoint_timeout` |
| Invalid URL, non-JSON, schema violation, > 2 MiB body, > 10 actions, or disallowed tool | `cua_endpoint_protocol_error` |
| Other HTTP `4xx`/`5xx` or connect failure after retry | `cua_endpoint_unreachable` |
