"""Example: Path B hosted-agent GRPO loop with PolicyCaptureProxy and build_grpo_batch.

Run vLLM on the GPU with tool calling enabled, then start PolicyCaptureProxy in front of it
(behind your public HTTPS tunnel) so every hosted-agent call records token IDs and log-probs
keyed by ``(episode_id, attempt, call_seq)``.
"""

from __future__ import annotations

import os
import time

from fi.alk import trainer as sdk
from fi.alk.trainer_adapters.policy_capture import (
    PolicyCaptureProxy,
    build_grpo_batch,
    make_path_b_rollout_func,
)


def run_single_batch(
    *,
    environment: str,
    vllm_base_url: str,
    served_model: str,
    public_proxy_url: str,
    trials: int = 4,
) -> dict[str, list[dict]]:
    """Run one Path B batch and return the aligned GRPO groups keyed by task_spec."""
    tasks = sdk.tasks(environment, split="train")
    task_specs = [str(item["task_spec"]) for item in tasks[:2]]

    with PolicyCaptureProxy(
        vllm_base_url,
        served_model=served_model,
        log_path="path_b_capture.jsonl",
    ) as proxy:
        run = sdk.start_run(
            environment,
            policy_base_url=public_proxy_url,
            policy_api_key=proxy.inbound_api_key,
            tasks=task_specs,
            trials=trials,
        )
        run_id = str(run["run_id"])
        while True:
            episodes = sdk.run_episodes(run_id)
            if episodes.get("state") in {
                "completed",
                "failed",
                "canceled",
                "cancelled",
            }:
                break
            time.sleep(5.0)

        return build_grpo_batch(episodes, proxy.records())


def build_trl_rollout_example(
    *,
    environment: str,
    vllm_base_url: str,
    served_model: str,
    public_proxy_url: str,
):
    """Create a TRL ``rollout_func`` backed by ``PolicyCaptureProxy``."""
    proxy = PolicyCaptureProxy(vllm_base_url, served_model=served_model)
    return proxy, make_path_b_rollout_func(
        environment,
        proxy=proxy,
        policy_base_url=public_proxy_url,
        trials=4,
    )


if __name__ == "__main__":
    batch = run_single_batch(
        environment=os.environ["FI_RL_ENVIRONMENT"],
        vllm_base_url=os.environ.get("VLLM_BASE_URL", "http://127.0.0.1:8000/v1"),
        served_model=os.environ["VLLM_SERVED_MODEL"],
        public_proxy_url=os.environ["POLICY_PUBLIC_URL"],
    )
    for task_spec, samples in batch.items():
        rewards = [sample["reward"] for sample in samples]
        print(f"{task_spec}: {len(samples)} samples, rewards={rewards}")
