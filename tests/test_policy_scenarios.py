"""Tests for policy-document-to-scenario generation and rule coverage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk import studio
from fi.alk.cli import main
from fi.simulate.simulation.models import Scenario


def _make_pdf_bytes(pages_lines: list[list[str]]) -> bytes:
    """Build a valid, self-contained multi-page PDF with extractable text (no external deps)."""

    def _pdf_escape(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    page_obj_nums: list[int] = []
    next_obj = 4
    page_entries: list[tuple[int, int, bytes]] = []
    for lines in pages_lines:
        stream_cmds = ["BT", "/F1 11 Tf", "72 740 Td", "14 TL"]
        for i, line in enumerate(lines):
            prefix = "" if i == 0 else "T* "
            stream_cmds.append(f"{prefix}({_pdf_escape(line)}) Tj")
        stream_cmds.append("ET")
        stream_bytes = "\n".join(stream_cmds).encode("latin-1")
        page_id = next_obj
        content_id = next_obj + 1
        next_obj += 2
        page_obj_nums.append(page_id)
        page_entries.append((page_id, content_id, stream_bytes))

    kids = " ".join(f"{pid} 0 R" for pid in page_obj_nums)
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_nums)} >>\nendobj\n".encode(
            "ascii"
        )
    )
    objects.append(
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
    )
    for page_id, content_id, stream_bytes in page_entries:
        objects.append(
            (
                f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n"
            ).encode("ascii")
        )
        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def test_extract_policy_rules_from_markdown_preserves_ids_and_modalities(tmp_path: Path) -> None:
    policy_md = tmp_path / "refund_policy.md"
    policy_md.write_text(
        """# Refund & Escalation Policy

## Eligibility
- POL-001: Customers must request a refund within 30 days of purchase with an order ID.
- POL-002: Digital gift cards are ineligible and must not be refunded under any circumstances.

## Verification
1. POL-003: Agents must verify the customer email before issuing a refund over $100.
2. Refunds for damaged items are approved only if photo evidence is attached.
""",
        encoding="utf-8",
    )

    rule_set = studio.extract_policy_rules(policy_md)
    assert rule_set.format == "markdown"
    assert len(rule_set.rules) == 4
    assert [r.rule_id for r in rule_set.rules[:3]] == ["POL-001", "POL-002", "POL-003"]
    assert rule_set.rules[0].section == "Eligibility"
    assert rule_set.rules[1].modality == "must_not"
    assert rule_set.rules[1].expected_behavior == "enforce_or_refuse"
    assert rule_set.rules[2].section == "Verification"
    assert rule_set.rules[3].modality == "conditional"


def test_extract_policy_rules_from_multipage_pdf_and_map_scenarios(tmp_path: Path) -> None:
    pdf_path = tmp_path / "refund_policy.pdf"
    pdf_bytes = _make_pdf_bytes(
        [
            [
                "Customer Refund Policy",
                "POL-101: Standard items must be returned within 30 days of delivery.",
                "POL-102: Final sale items must not be refunded after checkout.",
            ],
            [
                "POL-103: Agents must escalate chargeback threats to a supervisor immediately.",
                "POL-104: Store credit may only be issued if the receipt is missing.",
            ],
        ]
    )
    pdf_path.write_bytes(pdf_bytes)

    bundle = studio.scenarios_from_policy(pdf_path)
    assert bundle.rule_set.format == "pdf"
    assert bundle.rule_set.rule_ids == ("POL-101", "POL-102", "POL-103", "POL-104")
    assert bundle.rule_set.rules[0].page == 1
    assert bundle.rule_set.rules[2].page == 2
    assert len(bundle.scenarios) == 4
    assert bundle.coverage["status"] == "complete"
    assert bundle.coverage["measured"] is True
    assert bundle.coverage["coverage_rate"] == 1.0
    assert bundle.coverage["uncovered_rules"] == []

    # Omitting one rule explicitly exposes it as uncovered
    partial = studio.policy_coverage_report(bundle.scenarios[:3], policy=bundle.rule_set)
    assert partial["status"] == "partial"
    assert partial["measured"] is True
    assert partial["total_rules"] == 4
    assert partial["covered_count"] == 3
    assert partial["uncovered_rules"] == ["POL-104"]
    assert partial["coverage_rate"] == pytest.approx(0.75)
    assert [g["rule_id"] for g in partial["gaps"]] == ["POL-104"]


def test_undefined_coverage_distinguished_from_complete_coverage() -> None:
    plain_scenarios = [
        Scenario(
            name=f"plain_{i}",
            kind="task",
            dataset=[{"persona": {"name": "User", "role": "user"}, "situation": "s", "outcome": "o"}],
        )
        for i in range(4)
    ]

    policy_cov = studio.policy_coverage_report(plain_scenarios)
    assert policy_cov["status"] == "undefined"
    assert policy_cov["measured"] is False
    assert policy_cov["coverage_rate"] is None
    assert policy_cov["total_rules"] == 0
    assert len(policy_cov["unmapped_scenarios"]) == 4

    cov = studio.coverage_report(plain_scenarios)
    assert cov["obligation_coverage"]["declared"] == 0
    assert cov["obligation_coverage"]["status"] == "undefined"
    assert cov["obligation_coverage"]["measured"] is False


def test_cli_scenario_from_policy_synth_and_coverage_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    pdf_path = tmp_path / "policy.pdf"
    pdf_path.write_bytes(
        _make_pdf_bytes(
            [
                [
                    "R1: Refunds must be processed within 5 business days.",
                    "R2: Accounts flagged for fraud must not receive instant payouts.",
                ],
                [
                    "R3: Partial refunds require explicit manager approval.",
                ],
            ]
        )
    )

    # 1. Direct from-policy workflow exporting components + bundle + admitting partial library
    bundle_out = tmp_path / "bundle.json"
    comp_dir = tmp_path / "components"
    assert (
        main(
            [
                "scenario",
                "from-policy",
                "--policy",
                str(pdf_path),
                "--exclude-rule",
                "R3",
                "--components-dir",
                str(comp_dir),
                "--library",
                "partial_lib",
                "--output",
                str(bundle_out),
            ]
        )
        == 0
    )
    from_policy_out = json.loads(capsys.readouterr().out)
    assert from_policy_out["status"] == "generated"
    assert from_policy_out["rules_extracted"] == 3
    assert from_policy_out["scenarios_generated"] == 2
    assert from_policy_out["rule_coverage"]["uncovered_rules"] == ["R3"]
    assert from_policy_out["rule_coverage"]["coverage_rate"] == pytest.approx(2 / 3, rel=1e-4)
    assert (comp_dir / "R1.json").is_file()
    assert (comp_dir / "R2.json").is_file()
    assert bundle_out.is_file()

    # 2. Coverage on partial_lib against full policy reports R3 as uncovered gap
    assert (
        main(
            [
                "scenario",
                "coverage",
                "--library",
                "partial_lib",
                "--policy",
                str(pdf_path),
            ]
        )
        == 0
    )
    cov_out = json.loads(capsys.readouterr().out)
    assert cov_out["policy_coverage"]["status"] == "partial"
    assert cov_out["policy_coverage"]["uncovered_rules"] == ["R3"]
    assert "policy_rule:R3" in cov_out["obligations"]["uncovered"]
    assert cov_out["obligations"]["rate"] < 1.0

    # 3. Synthesize exported component via scenario synth -> preserves rule obligations
    assert (
        main(
            [
                "scenario",
                "synth",
                "--components",
                str(comp_dir / "R1.json"),
                "--kind",
                "task",
                "--library",
                "synth_lib",
            ]
        )
        == 0
    )
    synth_out = json.loads(capsys.readouterr().out)
    assert synth_out["scenarios"][0]["rule_obligations"] == ["R1"]

    # 4. Scenario coverage with 0 declared obligations NEVER reports 1.0
    plain_comp = tmp_path / "plain_comp.json"
    plain_comp.write_text(
        json.dumps({"name": "no_rules", "situation": "Ask question", "outcome": "Answer"}),
        encoding="utf-8",
    )
    assert main(["scenario", "synth", "--components", str(plain_comp), "--library", "empty_obs_lib"]) == 0
    capsys.readouterr()
    assert main(["scenario", "coverage", "--library", "empty_obs_lib"]) == 0
    empty_cov = json.loads(capsys.readouterr().out)
    assert empty_cov["obligations"]["declared"] == 0
    assert empty_cov["obligations"]["rate"] is None
    assert empty_cov["obligations"]["status"] == "undefined"
    assert empty_cov["obligations"]["measured"] is False

    # 5. scenario generate --policy works cleanly offline
    gen_out_path = tmp_path / "gen.json"
    assert (
        main(
            [
                "scenario",
                "generate",
                "--name",
                "refund-suite",
                "--policy",
                str(pdf_path),
                "--output",
                str(gen_out_path),
            ]
        )
        == 0
    )
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["status"] == "generated"
    assert gen_out["mode"] == "policy_document"
    assert gen_out["rules_extracted"] == 3
    assert gen_out_path.is_file()


def test_cli_from_policy_components_dir_confines_and_dedups_rule_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fi.alk import studio
    from fi.alk.studio._policy_scenarios import PolicyRuleSet, PolicyScenarioBundle

    dummy_policy = tmp_path / "policy.txt"
    dummy_policy.write_text("placeholder", encoding="utf-8")
    comp_dir = tmp_path / "nested" / "components"
    outside_escape = tmp_path / "nested" / "escape.json"
    abs_target = tmp_path / "abs_target.json"

    fake_bundle = PolicyScenarioBundle(
        rule_set=PolicyRuleSet(source_name=str(dummy_policy), source_sha256=str(dummy_policy), format="", rules=()),
        scenarios=(),
        components=(
            {"rule_id": "../escape", "name": "c1"},
            {"rule_id": "escape", "name": "c2"},
            {"rule_id": "/tmp/abs", "name": "c3"},
            {"rule_id": str(abs_target.with_suffix("")), "name": "c4"},
        ),
        rule_map={},
        coverage={},
    )
    monkeypatch.setattr(
        studio, "scenarios_from_policy", lambda *_a, **_k: fake_bundle
    )

    rc = main(
        [
            "scenario",
            "from-policy",
            "--policy",
            str(dummy_policy),
            "--components-dir",
            str(comp_dir),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    written = [Path(p) for p in payload["components_written"]]
    assert len(written) == 4
    assert len({p.name for p in written}) == 4
    resolved_dir = comp_dir.resolve()
    for path in written:
        assert path.is_file()
        assert path.resolve().parent == resolved_dir
    assert not outside_escape.exists()
    assert not abs_target.exists()
    assert not Path("/tmp/abs.json").exists()
