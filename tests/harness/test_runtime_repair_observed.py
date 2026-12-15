"""Security and invariant tests for the runtime_repair observed-evidence gate (ALK-6)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from fi.alk.harness.contract import (
    AgentContract,
    Runtime,
    RuntimeHttpSetupRequest,
    RuntimeInterface,
    write_contract,
)
from fi.alk.harness.runtime_repair import (
    OBSERVED_LITERALS,
    ObservedChange,
    RuntimePlanPatch,
    _contract_hash,
    apply_runtime_plan_patch,
    validate_runtime_plan_patch,
)


def _contract(
    *,
    command: list[str] | None = None,
    headers_template: dict[str, str] | None = None,
) -> AgentContract:
    return AgentContract(
        agent="demo",
        one_liner="demo chat agent",
        modality="chat",
        runtime=Runtime(
            language="python",
            command=command or [],
            interface=RuntimeInterface(
                kind="http",
                protocol="json_template",
                port=8000,
                path="/chat",
                request_template={"message": "{{new_message_content}}"},
                response_path="reply",
                headers_template=headers_template or {},
            ),
        ),
    )


def test_model_submitted_patch_cannot_set_observed() -> None:
    contract = _contract()
    assert contract.runtime is not None
    payload = {
        "base_contract_hash": _contract_hash(contract),
        "runtime": contract.runtime.model_dump(mode="json"),
        "evidence_paths": ["Procfile"],
        "diagnostic_codes": ["generated_runtime_plan_invalid"],
        "summary": "model attempt",
    }
    clean = RuntimePlanPatch.model_validate(payload)
    assert clean._observed is None
    assert clean._kit_made is False

    # Passing _observed in model_validate input is rejected by extra="forbid".
    with pytest.raises(ValidationError):
        RuntimePlanPatch.model_validate(
            {
                **payload,
                "_observed": {
                    "fields": ["command"],
                    "origin": "Procfile",
                    "argv": ["uvicorn", "app:app"],
                },
            }
        )


def test_observed_with_kit_made_false_is_ignored_by_apply_runtime_plan_patch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    contract = _contract()
    write_contract(contract, authoring)
    assert contract.runtime is not None and contract.runtime.interface is not None

    patched_iface = contract.runtime.interface.model_copy(
        update={
            "headers_template": {
                "Origin": "{{base_url}}",
                "Referer": "{{base_url}}/",
            }
        }
    )
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": patched_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="forged non-kit observed",
    )
    # _kit_made stays False even though _observed is attached.
    patch._observed = ObservedChange(
        fields=frozenset({"headers_template"}),
        origin="harness",
    )
    with pytest.raises(ValueError, match="runtime_repair_evidence_missing"):
        apply_runtime_plan_patch(
            source,
            authoring / "contract.json",
            patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
        )


def test_observed_header_and_content_type_outside_literals_refused(
    tmp_path: Path,
) -> None:
    contract = _contract()
    assert contract.runtime is not None and contract.runtime.interface is not None

    # Disallowed header value.
    bad_val_iface = contract.runtime.interface.model_copy(
        update={"headers_template": {"Origin": "https://evil.example.com"}}
    )
    bad_val_patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": bad_val_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="bad header value",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_literal_required"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            bad_val_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"headers_template"}),
                origin="harness",
            ),
        )

    # Disallowed header key.
    bad_key_iface = contract.runtime.interface.model_copy(
        update={"headers_template": {"X-Injected": "{{base_url}}"}}
    )
    bad_key_patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": bad_key_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="bad header key",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_literal_required"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            bad_key_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"headers_template"}),
                origin="harness",
            ),
        )

    # Disallowed capture value in setup_requests.
    bad_cap_iface = contract.runtime.interface.model_copy(
        update={
            "setup_requests": [
                RuntimeHttpSetupRequest(
                    method="GET",
                    path="/",
                    capture={"csrftoken": "cookie:secret_session"},
                )
            ]
        }
    )
    bad_cap_patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": bad_cap_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="bad capture",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_literal_required"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            bad_cap_patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"setup_requests", "capture"}),
                origin="harness",
            ),
        )


def test_observed_command_token_not_in_origin_refused(tmp_path: Path) -> None:
    (tmp_path / "Procfile").write_text(
        "web: uvicorn app:app --port 8000\n", encoding="utf-8"
    )
    contract = _contract()
    assert contract.runtime is not None

    argv = ("uvicorn", "app:app", "--host", "127.0.0.1", "--port", "{{PORT_agent}}")
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"command": list(argv)}),
        evidence_paths=("Procfile",),
        diagnostic_codes=("generated_runtime_plan_invalid",),
        summary="extra ungrounded token",
    )
    with pytest.raises(
        ValueError, match="runtime_repair_observed_command_token_ungrounded"
    ):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
            observed=ObservedChange(
                fields=frozenset({"command"}),
                origin="Procfile",
                argv=argv,
            ),
        )


def test_observed_command_escape_and_secret_list_still_refused(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("uvicorn app:app\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (repo / "Procfile").write_text(
        "web: uvicorn app:app --env-file .env\n", encoding="utf-8"
    )

    contract = _contract()
    assert contract.runtime is not None

    # Escaping origin path is refused.
    escape_patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"command": ["uvicorn", "app:app"]}),
        evidence_paths=("Procfile",),
        diagnostic_codes=("generated_runtime_plan_invalid",),
        summary="escape",
    )
    with pytest.raises(
        ValueError, match="runtime_repair_observed_origin_escapes_repository"
    ):
        validate_runtime_plan_patch(
            repo,
            contract,
            escape_patch,
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
            observed=ObservedChange(
                fields=frozenset({"command"}),
                origin="../outside.txt",
                argv=("uvicorn", "app:app"),
            ),
        )

    # Secret-list check STILL runs on observed patches through apply_runtime_plan_patch!
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    write_contract(contract, authoring)
    env_argv = ("uvicorn", "app:app", "--env-file", ".env")
    env_patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"command": list(env_argv)}),
        evidence_paths=("Procfile",),
        diagnostic_codes=("generated_runtime_plan_invalid",),
        summary="reads .env",
    )
    env_patch._kit_made = True
    env_patch._observed = ObservedChange(
        fields=frozenset({"command"}),
        origin="Procfile",
        argv=env_argv,
    )
    with pytest.raises(ValueError, match="runtime_repair_runtime_names_kept_out_file"):
        apply_runtime_plan_patch(
            repo,
            authoring / "contract.json",
            env_patch,
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
        )


@pytest.mark.parametrize(
    ("procfile_line", "argv", "expected_error"),
    [
        ("web: sh -c 'echo hi'", ("sh", "-c", "echo hi"), "inline_or_shell"),
        ("web: bash run.sh", ("bash", "run.sh"), "inline_or_shell"),
        ("web: python -c 'print(1)'", ("python", "-c", "print(1)"), "inline_or_shell"),
        (
            "web: npx serve dist",
            ("npx", "serve", "dist"),
            "registry_package_execution_forbidden",
        ),
        (
            "web: pnpm dlx serve",
            ("pnpm", "dlx", "serve"),
            "registry_package_execution_forbidden",
        ),
    ],
)
def test_shell_inline_and_registry_gates_still_refuse_under_observed(
    tmp_path: Path,
    procfile_line: str,
    argv: tuple[str, ...],
    expected_error: str,
) -> None:
    (tmp_path / "Procfile").write_text(procfile_line + "\n", encoding="utf-8")
    contract = _contract()
    assert contract.runtime is not None

    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"command": list(argv)}),
        evidence_paths=("Procfile",),
        diagnostic_codes=("generated_runtime_plan_invalid",),
        summary="unsafe observed command",
    )
    with pytest.raises(ValueError, match=expected_error):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
            observed=ObservedChange(
                fields=frozenset({"command"}),
                origin="Procfile",
                argv=argv,
            ),
        )


def test_undeclared_field_change_alongside_observed_is_refused(tmp_path: Path) -> None:
    contract = _contract()
    assert contract.runtime is not None and contract.runtime.interface is not None

    sneaky_iface = contract.runtime.interface.model_copy(
        update={
            "headers_template": {"Origin": "{{base_url}}"},
            "path": "/admin",
        }
    )
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": sneaky_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="sneaky path change",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_field_undeclared"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"headers_template"}),
                origin="harness",
            ),
        )


def test_valid_observed_launcher_patch_passes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "Procfile").write_text(
        "web: uvicorn app:app --host 0.0.0.0 --port 8000\n", encoding="utf-8"
    )
    contract = _contract()
    write_contract(contract, authoring)
    assert contract.runtime is not None

    argv = ("uvicorn", "app:app", "--host", "0.0.0.0", "--port", "{{PORT_agent}}")
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"command": list(argv)}),
        evidence_paths=("Procfile",),
        diagnostic_codes=("generated_runtime_plan_invalid",),
        summary="observed launcher",
    )
    patch._kit_made = True
    patch._observed = ObservedChange(
        fields=frozenset({"command"}),
        origin="Procfile",
        argv=argv,
    )
    repaired = apply_runtime_plan_patch(
        source,
        authoring / "contract.json",
        patch,
        allowed_diagnostic_codes={"generated_runtime_plan_invalid"},
    )
    assert repaired.runtime is not None
    assert repaired.runtime.command == list(argv)
    assert "{{PORT_agent}}" in OBSERVED_LITERALS
    assert "{{base_url}}" in OBSERVED_LITERALS


def test_observed_mismatched_header_pair_refused(tmp_path: Path) -> None:
    """Header names must pair with their exact closed literal (Origin: csrftoken is refused)."""
    contract = _contract()
    assert contract.runtime is not None and contract.runtime.interface is not None

    bad_iface = contract.runtime.interface.model_copy(
        update={"headers_template": {"Origin": "csrftoken"}}
    )
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract),
        runtime=contract.runtime.model_copy(update={"interface": bad_iface}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="mismatched header pair",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_literal_required"):
        validate_runtime_plan_patch(
            tmp_path,
            contract,
            patch,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"headers_template"}),
                origin="harness",
            ),
        )


def test_base_url_placeholder_only_allowed_in_headers_and_does_not_shadow_captures() -> (
    None
):
    """P2-4: base_url does not reserve a template input name and is forbidden in interface.path."""
    # Existing contracts that capture a variable named `base_url` still validate cleanly.
    iface_with_capture = RuntimeInterface(
        kind="http",
        protocol="json_template",
        port=8000,
        path="/chat",
        request_template={"message": "{{new_message_content}}"},
        setup_requests=[
            RuntimeHttpSetupRequest(
                method="POST",
                path="/session",
                capture={"base_url": "url"},
            )
        ],
    )
    assert iface_with_capture.setup_requests[0].capture == {"base_url": "url"}

    # Using {{base_url}} in interface.path is rejected at authoring time.
    with pytest.raises(
        ValidationError, match="runtime_http_request_unknown_placeholders"
    ):
        RuntimeInterface(
            kind="http",
            protocol="json_template",
            port=8000,
            path="/{{base_url}}/chat",
            request_template={"message": "{{new_message_content}}"},
        )

    # Using {{base_url}} in headers_template is accepted.
    iface_with_origin = RuntimeInterface(
        kind="http",
        protocol="json_template",
        port=8000,
        path="/chat",
        request_template={"message": "{{new_message_content}}"},
        headers_template={"Origin": "{{base_url}}", "Referer": "{{base_url}}/"},
    )
    assert iface_with_origin.headers_template["Origin"] == "{{base_url}}"


def test_observed_existing_setup_step_modification_guards(tmp_path: Path) -> None:
    """Updating an existing GET / setup step with csrftoken capture passes, but mutating non-GET / or arbitrary captures fails."""
    base = _contract()
    assert base.runtime is not None and base.runtime.interface is not None

    # Existing POST /login cannot be modified under observed.
    post_contract = base.model_copy(
        update={
            "runtime": base.runtime.model_copy(
                update={
                    "interface": base.runtime.interface.model_copy(
                        update={
                            "setup_requests": [
                                RuntimeHttpSetupRequest(
                                    method="POST", path="/login", capture={}
                                )
                            ]
                        }
                    )
                }
            )
        }
    )
    assert (
        post_contract.runtime is not None
        and post_contract.runtime.interface is not None
    )
    mutated_post = post_contract.runtime.interface.model_copy(
        update={
            "setup_requests": [
                RuntimeHttpSetupRequest(
                    method="POST",
                    path="/login",
                    capture={"csrftoken": "cookie:csrftoken"},
                )
            ]
        }
    )
    patch_post = RuntimePlanPatch(
        base_contract_hash=_contract_hash(post_contract),
        runtime=post_contract.runtime.model_copy(update={"interface": mutated_post}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="mutate POST setup",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_setup_modified"):
        validate_runtime_plan_patch(
            tmp_path,
            post_contract,
            patch_post,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"setup_requests", "capture"}),
                origin="harness",
            ),
        )

    # Existing GET / cannot receive a non-allowlisted capture.
    get_contract = base.model_copy(
        update={
            "runtime": base.runtime.model_copy(
                update={
                    "interface": base.runtime.interface.model_copy(
                        update={
                            "setup_requests": [
                                RuntimeHttpSetupRequest(
                                    method="GET", path="/", capture={}
                                )
                            ]
                        }
                    )
                }
            )
        }
    )
    assert (
        get_contract.runtime is not None and get_contract.runtime.interface is not None
    )
    bad_get = get_contract.runtime.interface.model_copy(
        update={
            "setup_requests": [
                RuntimeHttpSetupRequest(
                    method="GET", path="/", capture={"csrftoken": "cookie:sessionid"}
                )
            ]
        }
    )
    patch_bad_get = RuntimePlanPatch(
        base_contract_hash=_contract_hash(get_contract),
        runtime=get_contract.runtime.model_copy(update={"interface": bad_get}),
        evidence_paths=("harness",),
        diagnostic_codes=("chat_ingress_failed",),
        summary="bad cookie capture on GET /",
    )
    with pytest.raises(ValueError, match="runtime_repair_observed_literal_required"):
        validate_runtime_plan_patch(
            tmp_path,
            get_contract,
            patch_bad_get,
            allowed_diagnostic_codes={"chat_ingress_failed"},
            observed=ObservedChange(
                fields=frozenset({"setup_requests", "capture"}),
                origin="harness",
            ),
        )
