#!/usr/bin/env python3
"""Apply deterministic policy to scanner reports before deploying an image."""

import argparse
import hashlib
import json
import string
import sys
from collections import Counter
from pathlib import Path


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read valid JSON report {path}: {exc}") from exc


def vulnerabilities(report):
    findings = []
    for result in report.get("Results", []):
        for item in result.get("Vulnerabilities") or []:
            scores = [
                score
                for source in (item.get("CVSS") or {}).values()
                if isinstance(source, dict)
                for score in (source.get("V3Score"), source.get("V2Score"))
                if isinstance(score, (int, float))
            ]
            findings.append(
                {
                    "id": item.get("VulnerabilityID", "unknown"),
                    "package": item.get("PkgName", "unknown"),
                    "severity": str(item.get("Severity", "UNKNOWN")).upper(),
                    "cvss": max(scores, default=None),
                }
            )
    return findings


def model_hash_matches(model_path: Path, checksum_path: Path) -> bool:
    try:
        expected = checksum_path.read_text().split()[0].lower()
        if len(expected) != 64 or any(char not in string.hexdigits for char in expected):
            return False
        actual = hashlib.sha256(model_path.read_bytes()).hexdigest()
    except (OSError, UnicodeDecodeError, IndexError):
        return False
    return actual == expected


def render_summary(report):
    decision = report["decision"]
    controls = {
        "reject": (
            "Deployment is blocked. Remediate the findings and rerun CI; "
            "rejection cannot be overridden through manual review."
        ),
        "manual_review": (
            "Deployment is held. A required reviewer must approve through the "
            "protected `security-review` environment."
        ),
        "approve": (
            "The policy gate passed. The workflow may continue to deployment "
            "authorization and Jenkins."
        ),
    }
    summary = [
        "## Security gate",
        "",
        f"**Decision:** `{decision.upper()}`",
        "",
        controls[decision],
        "",
        f"**Image:** `{report['image_ref']}`  ",
        f"**Policy version:** `{report['policy_version']}`  ",
        f"**CISA KEV catalog date:** `{report['kev_catalog_date'] or 'unavailable'}`",
        "",
        "### Scan totals",
        "",
        "| Secrets | Bandit findings | Vulnerabilities | SBOM components | Model scan findings |",
        "| ---: | ---: | ---: | ---: | ---: |",
        "| "
        + " | ".join(
            str(report["counts"].get(key, 0))
            for key in (
                "secrets",
                "bandit",
                "vulnerabilities",
                "sbom_components",
                "model_scan_findings",
            )
        )
        + " |",
        "",
        "### Decision reasons",
        "",
    ]
    reasons = Counter(report["reasons"])
    if reasons:
        for reason, count in sorted(reasons.items()):
            safe_reason = (
                reason.replace("\n", " ").replace("|", "\\|").replace("`", "\\`")
            )
            summary.append(
                f"- {safe_reason}" + (f" (x{count})" if count > 1 else "")
            )
    else:
        summary.append("- No blocking or review findings.")
    summary.extend(
        [
            "",
            "Full scanner outputs and `decision.json` are available in the "
            f"`security-reports-{report.get('commit_sha', '<commit-sha>')}` "
            "workflow artifact when uploaded.",
            "",
        ]
    )
    return "\n".join(summary)


def evaluate(args):
    gitleaks = load_json(args.gitleaks_report)
    if not isinstance(gitleaks, list) or any(
        not isinstance(finding, dict) for finding in gitleaks
    ):
        raise ValueError("Gitleaks report must be a JSON array")

    bandit = load_json(args.bandit_report)
    if (
        not isinstance(bandit, dict)
        or not isinstance(bandit.get("results"), list)
        or any(not isinstance(finding, dict) for finding in bandit["results"])
    ):
        raise ValueError("Bandit report must contain a results array")
    if bandit.get("errors"):
        raise ValueError("Bandit reported scanner errors")

    trivy_reports = [
        load_json(args.trivy_fs_report),
        load_json(args.trivy_image_report),
    ]
    for report in trivy_reports:
        if (
            not isinstance(report, dict)
            or not isinstance(report.get("Results"), list)
            or any(not isinstance(result, dict) for result in report["Results"])
        ):
            raise ValueError("Trivy report must contain a Results array")
        for result in report["Results"]:
            items = result.get("Vulnerabilities")
            if items is not None and (
                not isinstance(items, list)
                or any(not isinstance(item, dict) for item in items)
            ):
                raise ValueError("Trivy Vulnerabilities must be an array of objects")
            for item in items or []:
                if not isinstance(item.get("VulnerabilityID"), str) or not item[
                    "VulnerabilityID"
                ]:
                    raise ValueError("Trivy vulnerability is missing its ID")
                if str(item.get("Severity", "UNKNOWN")).upper() not in {
                    "UNKNOWN",
                    "LOW",
                    "MEDIUM",
                    "HIGH",
                    "CRITICAL",
                }:
                    raise ValueError("Trivy vulnerability has an invalid severity")
                cvss = item.get("CVSS")
                if cvss is not None and not isinstance(cvss, dict):
                    raise ValueError("Trivy CVSS data must be an object")
                for source in (cvss or {}).values():
                    if not isinstance(source, dict):
                        raise ValueError("Trivy CVSS source data must be an object")
                    for key in ("V3Score", "V2Score"):
                        score = source.get(key)
                        if score is not None and not isinstance(score, (int, float)):
                            raise ValueError("Trivy CVSS scores must be numeric")
    vuln_findings = [
        finding
        for report in trivy_reports
        for finding in vulnerabilities(report)
    ]

    kev_catalog = load_json(args.kev_catalog)
    if not isinstance(kev_catalog, dict):
        raise ValueError("KEV catalog must be a JSON object")
    kev_entries = kev_catalog.get("vulnerabilities")
    if (
        not isinstance(kev_entries, list)
        or not kev_entries
        or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("cveID"), str)
            or not entry["cveID"]
            for entry in kev_entries
        )
        or not isinstance(kev_catalog.get("dateReleased"), str)
        or not kev_catalog["dateReleased"]
    ):
        raise ValueError("KEV catalog must contain valid vulnerability entries")
    kev_ids = {entry.get("cveID") for entry in kev_entries}

    sbom = load_json(args.sbom)
    if (
        not isinstance(sbom, dict)
        or sbom.get("bomFormat") != "CycloneDX"
        or not isinstance(sbom.get("components"), list)
        or any(not isinstance(component, dict) for component in sbom["components"])
    ):
        raise ValueError("SBOM must be a CycloneDX JSON document")

    cosign = load_json(args.cosign_report)
    if not isinstance(cosign, list) or not cosign or any(
        not isinstance(entry, dict) for entry in cosign
    ):
        raise ValueError("Cosign verification report is empty or invalid")

    model_scan = load_json(args.model_scan_report)
    if (
        not isinstance(model_scan, dict)
        or model_scan.get("scan_success") is not True
        or not isinstance(model_scan.get("infected"), bool)
        or not isinstance(model_scan.get("dangerous_globals"), int)
        or isinstance(model_scan.get("dangerous_globals"), bool)
        or model_scan["dangerous_globals"] < 0
    ):
        raise ValueError("PickleScan did not complete successfully")

    checksum_ok = model_hash_matches(args.model_file, args.model_checksum)
    findings = []
    reject_reasons = []
    review_reasons = []

    if gitleaks:
        reject_reasons.append("Gitleaks detected one or more secrets")
        findings.append({"type": "secrets", "count": len(gitleaks)})
    if not checksum_ok:
        reject_reasons.append("model artifact SHA-256 does not match its manifest")
    if model_scan.get("infected") is True:
        reject_reasons.append("PickleScan detected suspicious model-file content")
    if not sbom["components"]:
        review_reasons.append("SBOM contains no components")

    for item in vuln_findings:
        finding = {"type": "vulnerability", **item}
        findings.append(finding)
        if item["id"] in kev_ids:
            reject_reasons.append(f"{item['id']} is listed in the CISA KEV catalog")
        elif item["severity"] == "CRITICAL" or (
            item["cvss"] is not None and item["cvss"] >= 9.0
        ):
            reject_reasons.append(f"{item['id']} is Critical severity")
        elif item["severity"] in {"HIGH", "UNKNOWN"} or (
            item["cvss"] is not None and item["cvss"] >= 7.0
        ):
            review_reasons.append(f"{item['id']} requires vulnerability review")

    for item in bandit["results"]:
        severity = str(item.get("issue_severity", "UNKNOWN")).upper()
        if severity in {"HIGH", "MEDIUM", "UNKNOWN"}:
            findings.append(
                {
                    "type": "source",
                    "id": item.get("test_id", "unknown"),
                    "severity": severity,
                }
            )
            review_reasons.append(
                f"Bandit finding {item.get('test_id', 'unknown')} requires review"
            )

    if reject_reasons:
        decision = "reject"
    elif review_reasons:
        decision = "manual_review"
    else:
        decision = "approve"

    return {
        "decision": decision,
        "policy_version": 1,
        "image_ref": getattr(args, "image_ref", "unknown"),
        "kev_catalog_date": kev_catalog.get("dateReleased"),
        "counts": {
            "secrets": len(gitleaks),
            "bandit": len(bandit["results"]),
            "vulnerabilities": len(vuln_findings),
            "sbom_components": len(sbom["components"]),
            "model_scan_findings": model_scan.get("dangerous_globals", 0),
        },
        "model_sha256_verified": checksum_ok,
        "findings": findings,
        "reasons": reject_reasons + review_reasons,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gitleaks-report", type=Path, required=True)
    parser.add_argument("--bandit-report", type=Path, required=True)
    parser.add_argument("--trivy-fs-report", type=Path, required=True)
    parser.add_argument("--trivy-image-report", type=Path, required=True)
    parser.add_argument("--kev-catalog", type=Path, required=True)
    parser.add_argument("--sbom", type=Path, required=True)
    parser.add_argument("--cosign-report", type=Path, required=True)
    parser.add_argument("--model-scan-report", type=Path, required=True)
    parser.add_argument("--model-file", type=Path, required=True)
    parser.add_argument("--model-checksum", type=Path, required=True)
    parser.add_argument("--image-ref", default="unknown")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()

    try:
        report = evaluate(args)
    except ValueError as exc:
        report = {
            "decision": "reject",
            "policy_version": 1,
            "image_ref": args.image_ref,
            "kev_catalog_date": None,
            "counts": {},
            "model_sha256_verified": False,
            "findings": [],
            "reasons": [str(exc)],
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    if args.summary:
        with args.summary.open("a") as summary_file:
            summary_file.write(render_summary(report))
    print(json.dumps(report, indent=2))

    if report["decision"] == "reject":
        return 1
    if report["decision"] == "manual_review":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
