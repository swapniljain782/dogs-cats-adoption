import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))
from scripts.security_gate import evaluate, main, render_summary


@pytest.fixture
def reports(tmp_path):
    model = tmp_path / "model.bin"
    model.write_bytes(b"reviewed model")
    checksum = tmp_path / "model.sha256"
    checksum.write_text(hashlib.sha256(model.read_bytes()).hexdigest() + "  model.bin\n")

    def write(name, value):
        path = tmp_path / name
        path.write_text(json.dumps(value))
        return path

    return SimpleNamespace(
        gitleaks=write("gitleaks.json", []),
        bandit=write("bandit.json", {"errors": [], "results": []}),
        trivy_fs=write("trivy-fs.json", {"Results": []}),
        trivy_image=write("trivy-image.json", {"Results": []}),
        kev=write(
            "kev.json",
            {
                "dateReleased": "2026-03-10T00:00:00.000Z",
                "vulnerabilities": [{"cveID": "CVE-2000-0000"}],
            },
        ),
        sbom=write("sbom.json", {"bomFormat": "CycloneDX", "components": [{"name": "app"}]}),
        cosign=write("cosign.json", [{"critical": {"identity": {"docker-reference": "image"}}}]),
        model_scan=write(
            "picklescan.json",
            {"scan_success": True, "infected": False, "dangerous_globals": 0},
        ),
        model=model,
        checksum=checksum,
        output=tmp_path / "reports" / "decision.json",
        summary=tmp_path / "summary.md",
    )


def gate_args(reports):
    return SimpleNamespace(
        gitleaks_report=reports.gitleaks,
        bandit_report=reports.bandit,
        trivy_fs_report=reports.trivy_fs,
        trivy_image_report=reports.trivy_image,
        kev_catalog=reports.kev,
        sbom=reports.sbom,
        cosign_report=reports.cosign,
        model_scan_report=reports.model_scan,
        model_file=reports.model,
        model_checksum=reports.checksum,
        commit_sha="abc123",
        output=reports.output,
        summary=reports.summary,
    )


def write_trivy_findings(path, findings, targets=None):
    targets = targets or ["site-packages"]
    path.write_text(
        json.dumps(
            {
                "Results": [
                    {"Target": target, "Vulnerabilities": findings}
                    for target in targets
                ]
            }
        )
    )


def vulnerability(cve, severity, **fields):
    return {
        "VulnerabilityID": cve,
        "PkgName": "example",
        "InstalledVersion": "1.0.0",
        "Severity": severity,
        **fields,
    }


def set_cli_args(monkeypatch, args):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "security_gate.py",
            "--gitleaks-report", str(args.gitleaks_report),
            "--bandit-report", str(args.bandit_report),
            "--trivy-fs-report", str(args.trivy_fs_report),
            "--trivy-image-report", str(args.trivy_image_report),
            "--kev-catalog", str(args.kev_catalog),
            "--sbom", str(args.sbom),
            "--cosign-report", str(args.cosign_report),
            "--model-scan-report", str(args.model_scan_report),
            "--model-file", str(args.model_file),
            "--model-checksum", str(args.model_checksum),
            "--image-ref", "ghcr.io/example/image@sha256:abc",
            "--commit-sha", args.commit_sha,
            "--output", str(args.output),
            "--summary", str(args.summary),
        ],
    )


def test_clean_inputs_approve(reports):
    report = evaluate(gate_args(reports))
    assert report["decision"] == "approve"
    assert report["model_sha256_verified"] is True


def test_secret_or_kev_vulnerability_rejects(reports):
    reports.gitleaks.write_text(json.dumps([{"RuleID": "generic-secret"}]))
    reports.trivy_image.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Vulnerabilities": [
                            {
                                "VulnerabilityID": "CVE-2025-1234",
                                "PkgName": "example",
                                "Severity": "LOW",
                            }
                        ]
                    }
                ]
            }
        )
    )
    reports.kev.write_text(
        json.dumps(
            {
                "dateReleased": "2026-03-10T00:00:00.000Z",
                "vulnerabilities": [{"cveID": "CVE-2025-1234"}],
            }
        )
    )
    report = evaluate(gate_args(reports))
    assert report["decision"] == "reject"
    assert len(report["reasons"]) == 2


def test_high_vulnerability_requires_manual_review(reports):
    write_trivy_findings(
        reports.trivy_image,
        [vulnerability("CVE-2025-4321", "HIGH")],
    )
    report = evaluate(gate_args(reports))
    assert report["decision"] == "manual_review"


def test_source_only_critical_is_reported_but_does_not_block(reports):
    write_trivy_findings(
        reports.trivy_fs,
        [vulnerability("CVE-2000-0000", "CRITICAL", FixedVersion="1.0.1")],
    )

    report = evaluate(gate_args(reports))

    assert report["decision"] == "approve"
    assert report["counts"]["vulnerabilities"] == 0
    assert report["counts"]["source_vulnerabilities"] == 1
    assert report["findings"][0]["disposition"] == "source_only"
    summary = render_summary(report)
    assert "Source-only CVEs" in summary
    assert "`CVE-2000-0000`" in summary


def test_fixable_runtime_critical_rejects_and_deduplicates(reports):
    finding = vulnerability(
        "CVE-2025-4321", "CRITICAL", FixedVersion="1.0.1"
    )
    write_trivy_findings(
        reports.trivy_image,
        [finding],
        targets=["site-packages/a", "site-packages/b"],
    )

    report = evaluate(gate_args(reports))

    assert report["decision"] == "reject"
    assert report["counts"]["vulnerabilities"] == 1
    assert len(report["reasons"]) == 1
    assert report["findings"][0]["targets"] == [
        "site-packages/a",
        "site-packages/b",
    ]


def test_unfixed_runtime_critical_requires_manual_review(reports):
    write_trivy_findings(
        reports.trivy_image,
        [vulnerability("CVE-2025-4321", "CRITICAL")],
    )

    report = evaluate(gate_args(reports))

    assert report["decision"] == "manual_review"
    assert "no fixed version reported" in report["reasons"][0]


def test_not_affected_kev_finding_does_not_block(reports):
    reports.kev.write_text(
        json.dumps(
            {
                "dateReleased": "2026-03-10T00:00:00.000Z",
                "vulnerabilities": [{"cveID": "CVE-2025-1234"}],
            }
        )
    )
    write_trivy_findings(
        reports.trivy_image,
        [
            vulnerability(
                "CVE-2025-1234", "CRITICAL", Status="not_affected"
            )
        ],
    )

    report = evaluate(gate_args(reports))

    assert report["decision"] == "approve"
    assert report["findings"][0]["disposition"] == "not_affected"


def test_model_checksum_mismatch_rejects(reports):
    reports.model.write_bytes(b"modified model")
    report = evaluate(gate_args(reports))
    assert report["decision"] == "reject"
    assert report["model_sha256_verified"] is False


def test_suspicious_model_content_rejects(reports):
    reports.model_scan.write_text(
        json.dumps({"scan_success": True, "infected": True, "dangerous_globals": 1})
    )
    report = evaluate(gate_args(reports))
    assert report["decision"] == "reject"


def test_invalid_scanner_report_fails_closed(reports):
    reports.trivy_fs.write_text("not JSON")
    with pytest.raises(ValueError, match="Cannot read valid JSON"):
        evaluate(gate_args(reports))


def test_malformed_scanner_schema_fails_closed(reports):
    reports.trivy_fs.write_text(json.dumps({"Results": [None]}))
    with pytest.raises(ValueError, match="Results array"):
        evaluate(gate_args(reports))


def test_empty_kev_catalog_fails_closed(reports):
    reports.kev.write_text(
        json.dumps({"dateReleased": "2026-03-10T00:00:00.000Z", "vulnerabilities": []})
    )
    with pytest.raises(ValueError, match="KEV catalog"):
        evaluate(gate_args(reports))


def test_cli_writes_json_decision_and_returns_approve_exit_code(reports, monkeypatch):
    args = gate_args(reports)
    set_cli_args(monkeypatch, args)

    assert main() == 0
    output = json.loads(args.output.read_text())
    assert output["decision"] == "approve"
    assert output["model_sha256_verified"] is True
    assert output["image_ref"] == "ghcr.io/example/image@sha256:abc"
    assert output["commit_sha"] == "abc123"


def test_cli_manual_review_returns_review_exit_code(reports, monkeypatch):
    args = gate_args(reports)
    write_trivy_findings(
        reports.trivy_image,
        [vulnerability("CVE-2025-4321", "HIGH")],
    )
    set_cli_args(monkeypatch, args)

    assert main() == 2
    assert json.loads(args.output.read_text())["decision"] == "manual_review"


def test_cli_malformed_report_writes_reject_and_returns_failure(reports, monkeypatch):
    args = gate_args(reports)
    reports.trivy_fs.write_text("not JSON")
    set_cli_args(monkeypatch, args)

    assert main() == 1
    output = json.loads(args.output.read_text())
    assert output["decision"] == "reject"
    assert output["image_ref"] == "ghcr.io/example/image@sha256:abc"
    assert output["reasons"]
    summary = args.summary.read_text()
    assert "**Decision:** `REJECT`" in summary
    assert "Deployment is blocked." in summary
    assert "Cannot read valid JSON report" in summary


def test_summary_groups_repeated_reasons_and_shows_manual_review_control(reports):
    report = evaluate(gate_args(reports))
    report["decision"] = "manual_review"
    report["reasons"] = ["CVE-2025-4321 requires vulnerability review"] * 2

    summary = render_summary(report)
    assert "**Decision:** `MANUAL_REVIEW`" in summary
    assert "protected `security-review` environment" in summary
    assert "CVE-2025-4321 requires vulnerability review (x2)" in summary
