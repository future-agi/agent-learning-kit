# Third-Party Harbor Suites Notice & Licensing Register

Every key in `fi.alk.bench.runners.harbor_bundle.HARBOR_SUITE_CONFIGS` MUST have a
stanza below naming its upstream URL, pinned revision or digest, SPDX license
identifier, and any required `UPSTREAM_NOTICE` / `UPSTREAM_LICENSE` obligations.

Suites marked `UNVERIFIED` are **refused at seal time** until legal/owner review
establishes a verified SPDX identifier.

---

## `smoldataenvs`

- **Upstream URL:** `https://huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train`
- **Pinned Revision:** `FineEnvs/SmolDataEnvs-harbor@v1`
- **License (SPDX):** `Apache-2.0`
- **Access Status:** `available`
- **Upstream Notice:** Includes trajectory grader derivatives licensed under `MIT`. The `MIT` `UPSTREAM_LICENSE` text MUST accompany emitted `tests/` directories and sealed release `NOTICE` files.

---

## `mimo-v2-6-rl`

- **Upstream URL:** `https://huggingface.co/datasets/FineEnvs/MiMo-V2.6-RL`
- **Pinned Revision:** `pending-verification`
- **License (SPDX):** `UNVERIFIED`
- **Access Status:** `needs_access`
- **Upstream Notice:** License could not be verified from repository metadata (Track A OQ-3). Sealing is refused fail-closed until a verified SPDX license is recorded.

---

## `repo2rlenv`

- **Upstream URL:** `https://github.com/future-agi/Repo2RLEnv`
- **Pinned Revision:** `4f88f4f`
- **License (SPDX):** `Apache-2.0`
- **Access Status:** `available`
- **Upstream Notice:** Ported verifier harness components derive from `Repo2RLEnv` (`Apache-2.0`). Any exported SCALER verifier code MUST retain ByteDance's `UPSTREAM_NOTICE`; SmolDataEnvs-derived graders MUST retain `MIT` `UPSTREAM_LICENSE`; DataArc terminal branch carries no redistribution grant and is excluded.

---

## `openai-math`

- **Upstream URL:** `https://huggingface.co/datasets/FineEnvs/openai-math-harbor`
- **Pinned Revision:** `FineEnvs/openai-math@v1`
- **License (SPDX):** `Apache-2.0`
- **Access Status:** `available`
- **Upstream Notice:** Formal mathematics tasks targeting Lean 4 + Mathlib + Comparator. Tasks declaring an unsealed `Dockerfile` image are reported `unserved` (`bench_image_required`) in v1 under AD-5.

---

## `fineproof-envs`

- **Upstream URL:** `https://huggingface.co/datasets/FineEnvs/FineProofEnvs`
- **Pinned Revision:** `pending-verification`
- **License (SPDX):** `UNVERIFIED`
- **Access Status:** `needs_access`
- **Upstream Notice:** Upstream dataset card notes Apache-2.0 without a license field and pending confirmation for AoPS / IMOProofBench / ProofBench subsets (Track A OQ-4). Additionally requires verifier judge credentials (`bench_verifier_credentials_unavailable`, Track A OQ-6). Sealing is refused fail-closed until verified.
