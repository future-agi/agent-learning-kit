# Importing External RL Environments (`alk env import` & `alk env fetch`)

This guide documents immutable upstream pinning, SSRF/token security invariants, license tiering, `upstream.lock.json`, and the `alk env import` / `alk env fetch` CLI commands.

---

## 1. Strict Immutable Pinning

`alk env import` **only** accepts immutably pinned 40-character lowercase hex commit SHAs:

| Source | Canonical Pinned Ref Format |
|---|---|
| Hugging Face Dataset | `hf://datasets/<org>/<name>@<40hex>[#subpath]` |
| Hugging Face Space | `hf://spaces/<org>/<name>@<40hex>[#subpath]` |
| GitHub Repository | `gh://<org>/<repo>@<40hex>[#subpath]` |

Floating refs (`@main`, branch names, tags, missing `@`, `:latest`, or unpinned OCI tags) are hard-rejected with exit code `2` (`FLOATING_REF`).

### Resolving a Floating Ref First

Use `--resolve` to convert a branch or tag into a pinned 40-char commit SHA without downloading task bytes:

```bash
PIN=$(alk env import --resolve hf://datasets/FineEnvs/sample@main)
alk env import "$PIN" --dest ./sample-env
```

For machine-readable output:

```bash
alk env import --resolve gh://org/repo@main --json
```

### Container Image Digest Pinning

Any container image referenced by an imported environment must be pinned by `@sha256:<64hex>`. Unpinned tags and `:latest` are rejected with `DIGEST_REQUIRED`.

When `ENV_HUB_REGISTRY_MIRROR` is set (for example `us-central1-docker.pkg.dev/futureagi/env-hub-mirror`), pinned images can be rewritten through the configured mirror while preserving the original digest.

---

## 2. `upstream.lock.json` Sidecar

Every imported package writes a schema-validated `upstream.lock.json` (`futureagi.env-upstream-pin.v1`) into the package root. Because it is a public package file, `alk env push` / `package.pack` hashes it directly into `alk-env.lock.json`.

Required invariants:
- `revision` must be a 40-char lowercase hex commit SHA.
- `upstream_url` and `license.source_url` must use `https://` and contain the exact pinned `revision`.
- Every entry in `oci_digests` must match `^sha256:[0-9a-f]{64}$`.
- `subpath` must be a clean relative POSIX path (no leading `/`, `..`, or backslashes).

---

## 3. License Normalization & Storage Tiers

Upstream license tags (such as Hugging Face `apache-2.0`, `mit`, `cc-by-4.0`, `cc-by-nc-4.0`, `odc-by`, `odbl`) are normalized to canonical SPDX identifiers and evaluated against `fi.alk.envkit.licenses.evaluate_licenses`:

| Tier | Policy / Condition | Behavior |
|---|---|---|
| **Tier 1 (`FEATURED`)** | `HOSTED` license + `featured=True` | Hosted warm on Future AGI Hub |
| **Tier 2 (`LONG_TAIL`)** | `HOSTED` license + `featured=False` | On-demand pull-through via `alk env fetch` |
| **Tier 3 (`BYO`)** | `BYO_ONLY` (`CC-BY-NC-4.0`, `CC-BY-NC-SA-4.0`), `PRIVATE` (`LicenseRef-Proprietary`), or `gated`/`private` upstream | Pointer only; local import requires explicit `--accept-license <SPDX>` |
| **Refused** | `REFUSED` (`CC-BY-ND-4.0` or unlisted licenses) | Rejected with `LICENSE_REFUSED` |

For Tier 3 (`BYO`) upstreams, `--accept-license` must **exactly** match the normalized SPDX string (case-sensitive, e.g. `--accept-license CC-BY-NC-4.0`). The acknowledgement is checked in memory and is **never persisted** to disk or lockfiles.

---

## 4. Security & Size Invariants

`HttpFetcher` enforces strict fail-closed network and integrity rules on every request and every redirect hop:

- **HTTPS-only:** `http://`, `file://`, `ftp://`, `gopher://`, and embedded URL userinfo are refused (`FETCH_DENIED`).
- **Host allowlist:** Only `huggingface.co`, `*.hf.co`, `cdn-lfs.huggingface.co`, `cdn-lfs-us-1.huggingface.co`, `cdn-lfs-eu-1.huggingface.co`, `github.com`, `api.github.com`, `raw.githubusercontent.com`, `codeload.github.com`, `objects.githubusercontent.com`, and an optional `ENV_HUB_REGISTRY_MIRROR` host are permitted.
- **DNS / IP SSRF blocking:** Every hostname is resolved via DNS on every hop (up to 5 redirects); private, loopback, link-local (`169.254.169.254`, `fe80::/10`), multicast, unspecified, reserved, and non-global IPs (including IPv4-mapped IPv6 addresses) are blocked.
- **Token hygiene:** Tokens are read only from explicit parameter or `ALK_UPSTREAM_TOKEN` / `HF_TOKEN` / `GITHUB_TOKEN`, sent solely via `Authorization: Bearer <token>` to the initial allowlisted host (stripped on cross-host redirects), and scrubbed from all error messages and logs.
- **Size & integrity caps:** `MAX_FILE_BYTES = 64 MiB`, `MAX_TOTAL_BYTES = 200 MiB`, `MAX_FILES = 20,000`. Optional `expected_sha256` (and HF LFS `oid` digests) are verified with constant-time comparison (`INTEGRITY_MISMATCH` on mismatch).

---

## 5. CLI Reference

### `alk env import`

```bash
alk env import <ref> [options]
```

Options:
- `--resolve`: Resolve a floating ref to a pinned 40-char commit SHA without materializing.
- `--ecosystem {harbor,mimo,nemo_gym,verifiers,skyrl_verl}`: Override automatic ecosystem detection.
- `--dest DIR`: Target directory for the materialized envkit package.
- `--accept-license SPDX`: Exact case-sensitive SPDX acknowledgement for Tier 3 (BYO) upstreams (never persisted).
- `--json`: Output JSON to stdout.
- `--local-only`: Refuse remote network calls.

### `alk env fetch`

Prepare an on-demand (Tier 2 pull-through) Hub environment via `POST /simulate/api/hub/environments/{handle}/{name}/prepare/`, poll until ready, and delegate to `hub.pull_package`:

```bash
alk env fetch @handle/name [--dest ./dir] [--base-url https://api.futureagi.com] [--timeout 300] [--json]
```
