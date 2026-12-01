# Phase A resume validation — 2026-12-01

A4, the two A3 review fixes, A5 and A6 are implemented. Nothing was pushed. `.phase-a-base-config.log` was deleted and never staged.

## Commands and results

The host has neither `timeout` nor `gtimeout`. Commands used this shell function (a 600-second subprocess timeout):

```sh
timeout() { ./.venv/bin/python -c 'import subprocess,sys; sys.exit(subprocess.run(sys.argv[2:], timeout=int(sys.argv[1])).returncode)' "$@"; }
```

The initial A4 invocation before defining this function exited 127 (`timeout` missing); no tests ran. Loopback tests required sandbox escalation. No remote service is used by the new tests.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_simulation_mark_gate.py
```

Red: 1 failed (guard removed); green: 2 passed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_reporting_gate.py
```

Red: 1 failed (sync semantics).

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_reporting_gate.py::test_invalid_mode_kill_switch_falls_back
```

Red: 1 failed (ModeError escaped).

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_reporting_gate.py::test_repo_keys_never_build_keyed_exporter
```

Red: 1 failed (exporter constructed).

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_reporting_gate.py tests/telemetry/test_telemetry_ledger.py
```

Sandbox: 37 passed, 1 failed (loopback bind denied); with loopback access: 51 passed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_cli_mode_flags.py
```

Red: 11 passed, 1 failed; green: 16 passed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_local_only_egress_e2e.py
```

Initially 1 collection error (recorder missing), then 1 failed (fixture omitted Checkpoint.kind); corrected fixture: 3 passed, repeated after restoring guard: 3 passed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_local_only_egress_e2e.py::test_local_only_egress_with_keys_in_shell_and_repo_env
```

Negative control with A3 platform guard removed: 1 failed; sink recorded 5 requests.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_local_only_egress_e2e.py::test_telemetry_offline_writes_ledger_no_egress
```

Negative control with A3 platform guard removed: 1 failed; sink recorded 5 requests.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_simulation_mark_gate.py tests/harness/test_local_only_egress_e2e.py tests/test_mode.py tests/harness/test_cli_mode_flags.py tests/harness/test_reporting_gate.py tests/telemetry/test_telemetry_ledger.py tests/test_config_and_facades.py tests/harness/test_observability.py tests/harness/test_cli_connection_env.py
```

Requested gate: 125 passed, 1 failed (social-memory framework score).

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_observability.py tests/harness/test_cli_connection_env.py
```

170 passed, 1 skipped.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/harness/test_simulation_mark_gate.py tests/harness/test_local_only_egress_e2e.py tests/test_mode.py tests/harness/test_cli_mode_flags.py tests/harness/test_reporting_gate.py tests/telemetry/test_telemetry_ledger.py tests/harness/test_observability.py tests/harness/test_cli_connection_env.py
```

Final affected gate: 257 passed, 1 skipped.

## Deviations

- The requested subagent-development skill and Claude reviewer are unavailable in this session; implementation and review were performed directly. No Claude approval is claimed.
- A6 uses a child Python process with `runpy.run_module` to invoke the real CLI and a test-only replacement for `simulation._run_one`. There is no production `ALK_TEST_MODE` backdoor.
- The harness simulation persists `runs/*/run.json` but does not wrap its execution in `run_telemetry`. The scripted scenario explicitly invokes the real telemetry context and observability lifecycle; offline assertions verify that real ledger. This does not claim automatic telemetry-ledger integration in the production harness.
- For A6 negative controls, only the A3 platform guard was removed temporarily and then restored, rather than reverting the entire A3 commit or stashing unrelated work. Both no-egress assertions failed with five HTTP requests.
- The broad phase gate was replaced by the user's explicit file list. Existing facade failures are recorded below; their assertions were not weakened.

## Config/facade failures and baseline comparisons

The initial requested gate stopped at the first facade failure. Subsequent first-failure runs excluded only failures already observed. The last additional run reached 69 passing tests and the twentieth distinct failure; later facade cases remain unexecuted. This is not a green full phase gate. No assertions or product code for these examples were changed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_social_memory_framework_simulation_example_runs
```

Pre-resume source (`e9f756a4`): 1 failed. Also run in isolation on the resumed source: 1 failed.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_optimize_facade_builds_and_runs_generic_target_manifest
```

Pre-resume source (`e9f756a4`): 1 failed. 

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_target_optimization_example_runs
```

Pre-resume source (`e9f756a4`): 1 failed. 

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_multi_agent_target_optimization_example_runs
```

Pre-resume source (`e9f756a4`): 1 failed. 

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs'
```

38 passed, 1 failed, 1 deselected.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest'
```

38 passed, 1 failed, 2 deselected.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs'
```

39 passed, 1 failed, 3 deselected.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs'
```

39 passed, 1 failed, 4 deselected.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs'
```

1 failed, 42 passed, 5 deselected, 4 warnings in 9.67s. Failed: `test_optimize_facade_builds_and_runs_task_world_manifest`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest'
```

1 failed, 42 passed, 6 deselected, 4 warnings in 9.09s. Failed: `test_sdk_task_world_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs'
```

1 failed, 46 passed, 7 deselected, 4 warnings in 12.75s. Failed: `test_sdk_optimization_lifecycle_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs'
```

1 failed, 46 passed, 8 deselected, 4 warnings in 14.57s. Failed: `test_sdk_orchestration_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs'
```

1 failed, 51 passed, 9 deselected, 4 warnings in 14.09s. Failed: `test_sdk_multi_agent_simulation_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs'
```

1 failed, 51 passed, 10 deselected, 4 warnings in 14.90s. Failed: `test_sdk_multi_agent_framework_handoff_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs'
```

1 failed, 51 passed, 11 deselected, 4 warnings in 13.66s. Failed: `test_sdk_multi_agent_framework_handoff_simulation_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs'
```

1 failed, 51 passed, 12 deselected, 4 warnings in 18.05s. Failed: `test_sdk_optimizer_governance_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs'
```

1 failed, 51 passed, 13 deselected, 4 warnings in 14.39s. Failed: `test_sdk_optimizer_governance_simulation_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs'
```

1 failed, 57 passed, 14 deselected, 4 warnings in 16.03s. Failed: `test_sdk_memory_simulation_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs and not test_sdk_memory_simulation_example_runs'
```

1 failed, 69 passed, 15 deselected, 4 warnings in 24.17s. Failed: `test_optimize_facade_builds_and_runs_redteam_campaign_manifest`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs and not test_sdk_memory_simulation_example_runs and not test_optimize_facade_builds_and_runs_redteam_campaign_manifest'
```

1 failed, 69 passed, 16 deselected, 4 warnings in 23.15s. Failed: `test_sdk_redteam_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs and not test_sdk_memory_simulation_example_runs and not test_optimize_facade_builds_and_runs_redteam_campaign_manifest and not test_sdk_redteam_optimization_example_runs'
```

1 failed, 69 passed, 17 deselected, 4 warnings in 22.55s. Failed: `test_sdk_redteam_autogen_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs and not test_sdk_memory_simulation_example_runs and not test_optimize_facade_builds_and_runs_redteam_campaign_manifest and not test_sdk_redteam_optimization_example_runs and not test_sdk_redteam_autogen_optimization_example_runs'
```

1 failed, 69 passed, 18 deselected, 4 warnings in 24.07s. Failed: `test_sdk_adaptive_redteam_optimization_example_runs`.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py -k 'not test_sdk_social_memory_framework_simulation_example_runs and not test_optimize_facade_builds_and_runs_generic_target_manifest and not test_sdk_target_optimization_example_runs and not test_sdk_multi_agent_target_optimization_example_runs and not test_sdk_memory_target_optimization_example_runs and not test_optimize_facade_builds_and_runs_task_world_manifest and not test_sdk_task_world_optimization_example_runs and not test_sdk_optimization_lifecycle_example_runs and not test_sdk_orchestration_optimization_example_runs and not test_sdk_multi_agent_simulation_example_runs and not test_sdk_multi_agent_framework_handoff_optimization_example_runs and not test_sdk_multi_agent_framework_handoff_simulation_example_runs and not test_sdk_optimizer_governance_optimization_example_runs and not test_sdk_optimizer_governance_simulation_example_runs and not test_sdk_memory_simulation_example_runs and not test_optimize_facade_builds_and_runs_redteam_campaign_manifest and not test_sdk_redteam_optimization_example_runs and not test_sdk_redteam_autogen_optimization_example_runs and not test_sdk_adaptive_redteam_optimization_example_runs'
```

1 failed, 69 passed, 19 deselected, 4 warnings in 24.57s. Failed: `test_sdk_redteam_adaptive_loop_optimization_example_runs`.

### Additional baseline confirmations

Each command below was run with the five production files changed during this resume temporarily restored to `e9f756a4`. All current files were restored in a `finally` block afterward. Together with the first four confirmations above, all 20 observed facade failures reproduce on the pre-resume source.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_memory_target_optimization_example_runs
```

1 failed, 4 warnings in 3.73s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_optimize_facade_builds_and_runs_task_world_manifest
```

1 failed, 4 warnings in 2.76s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_task_world_optimization_example_runs
```

1 failed, 4 warnings in 2.81s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_optimization_lifecycle_example_runs
```

1 failed, 4 warnings in 3.05s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_orchestration_optimization_example_runs
```

1 failed, 4 warnings in 5.11s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_multi_agent_simulation_example_runs
```

1 failed, 4 warnings in 2.94s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_multi_agent_framework_handoff_optimization_example_runs
```

1 failed, 4 warnings in 3.52s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_multi_agent_framework_handoff_simulation_example_runs
```

1 failed, 4 warnings in 2.86s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_optimizer_governance_optimization_example_runs
```

1 failed, 4 warnings in 6.53s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_optimizer_governance_simulation_example_runs
```

1 failed, 4 warnings in 3.08s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_memory_simulation_example_runs
```

1 failed, 4 warnings in 2.98s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_optimize_facade_builds_and_runs_redteam_campaign_manifest
```

1 failed, 4 warnings in 3.55s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_redteam_optimization_example_runs
```

1 failed, 4 warnings in 3.56s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_redteam_autogen_optimization_example_runs
```

1 failed, 4 warnings in 3.50s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_adaptive_redteam_optimization_example_runs
```

1 failed, 4 warnings in 4.81s.

```sh
timeout 600 ./.venv/bin/python -m pytest -q -p no:cacheprovider -x tests/test_config_and_facades.py::test_sdk_redteam_adaptive_loop_optimization_example_runs
```

1 failed, 4 warnings in 4.95s.

No tests hung. `git diff --check` passed. The skipped affected-gate test is an existing optional-dependency test.
