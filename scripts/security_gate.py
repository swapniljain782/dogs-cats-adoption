#!/usr/bin/env python3
"""Apply deterministic policy to scanner reports before deploying an image."""

import argparse
import hashlib
import json
import os
import string
import sys
from collections import Counter
from pathlib import Path


def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read valid JSON report {path}: {exc}") from exc


def vulnerabilities(report, scan_source):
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
                    "source": scan_source,
                    "id": item.get("VulnerabilityID", "unknown"),
                    "package": item.get("PkgName", "unknown"),
                    "installed_version": item.get("InstalledVersion") or "unknown",
                    "fixed_version": item.get("FixedVersion") or "",
                    "status": str(item.get("Status") or "unknown").lower(),
                    "target": result.get("Target") or "unknown",
                    "severity": str(item.get("Severity", "UNKNOWN")).upper(),
                    "cvss": max(scores, default=None),
                }
            )
    return findings


def deduplicate_vulnerabilities(findings):
    unique = {}
    severity_rank = {
        "UNKNOWN": 0,
        "LOW": 1,
        "MEDIUM": 2,
        "HIGH": 3,
        "CRITICAL": 4,
    }
    for finding in findings:
        key = (
            finding["id"],
            finding["package"],
            finding["installed_version"],
        )
        current = unique.get(key)
        if current is None:
            current = {
                **finding,
                "targets": {finding["target"]},
                "fixed_versions": {finding["fixed_version"]}
                if finding["fixed_version"]
                else set(),
                "statuses": {finding["status"]},
            }
            unique[key] = current
            continue

        current["targets"].add(finding["target"])
        current["statuses"].add(finding["status"])
        if finding["fixed_version"]:
            current["fixed_versions"].add(finding["fixed_version"])
        if severity_rank.get(finding["severity"], 0) > severity_rank.get(
            current["severity"], 0
        ):
            current["severity"] = finding["severity"]
        if finding["cvss"] is not None and (
            current["cvss"] is None or finding["cvss"] > current["cvss"]
        ):
            current["cvss"] = finding["cvss"]

    results = []
    for finding in unique.values():
        finding["targets"] = sorted(finding["targets"])
        finding["fixed_versions"] = sorted(finding["fixed_versions"])
        finding["statuses"] = sorted(finding["statuses"])
        results.append(finding)
    return sorted(
        results,
        key=lambda item: (
            item["id"],
            item["package"],
            item["installed_version"],
        ),
    )


def is_not_affected(finding):
    return finding["statuses"] == ["not_affected"]


def model_hash_matches(model_path: Path, checksum_path: Path) -> bool:
    try:
        expected = checksum_path.read_text().split()[0].lower()
        if len(expected) != 64 or any(char not in string.hexdigits for char in expected):
            return False
        actual = hashlib.sha256(model_path.read_bytes()).hexdigest()
    except (OSError, UnicodeDecodeError, IndexError):
        return False
    return actual == expected


def markdown_text(value):
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
        .replace("`", "\\`")
        .replace("\r", " ")
        .replace("\n", " ")
    )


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
        "| Secrets | Bandit findings | Runtime CVEs | Source-only CVEs | SBOM components | Model scan findings |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
        "| "
        + " | ".join(
            str(report["counts"].get(key, 0))
            for key in (
                "secrets",
                "bandit",
                "vulnerabilities",
                "source_vulnerabilities",
                "sbom_components",
                "model_scan_findings",
            )
        )
        + " |",
    ]
    source_findings = [
        finding
        for finding in report["findings"]
        if finding.get("type") == "source_vulnerability"
    ]
    summary.extend(["### Source-only CVEs", ""])
    if source_findings:
        summary.append(
            "These findings are outside the built runtime image and do not "
            "block this deployment."
        )
        for finding in source_findings[:20]:
            package = markdown_text(
                f"{finding['package']}@{finding['installed_version']}"
            )
            cve = markdown_text(finding["id"])
            summary.append(
                f"- `{cve}` - `{package}` "
                f"({finding['severity']})"
            )
        if len(source_findings) > 20:
            summary.append(
                f"- Plus {len(source_findings) - 20} more; see the "
                "security-reports artifact."
            )
    else:
        summary.append("- None.")
    summary.extend(["", "### Decision reasons", ""])
    reasons = Counter(report["reasons"])
    if reasons:
        for reason, count in sorted(reasons.items()):
            safe_reason = markdown_text(reason)
            summary.append(
                f"- {safe_reason}" + (f" (x{count})" if count > 1 else "")
            )
    else:
        summary.append("- No blocking or review findings.")
    summary.extend(
        [
            "",
            "Full scanner outputs and `decision.json` are available in the "
            f"`security-reports-{report.get('commit_sha') or '<commit-sha>'}` "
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
                for key in ("PkgName", "InstalledVersion", "FixedVersion", "Status"):
                    if item.get(key) is not None and not isinstance(item[key], str):
                        raise ValueError(
                            f"Trivy vulnerability field {key} must be a string"
                        )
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
    source_findings = deduplicate_vulnerabilities(
        vulnerabilities(trivy_reports[0], "source")
    )
    runtime_findings = deduplicate_vulnerabilities(
        vulnerabilities(trivy_reports[1], "runtime_image")
    )
    runtime_keys = {
        (item["id"], item["package"], item["installed_version"])
        for item in runtime_findings
    }
    source_keys = {
        (item["id"], item["package"], item["installed_version"])
        for item in source_findings
    }
    source_only_findings = [
        item
        for item in source_findings
        if (item["id"], item["package"], item["installed_version"])
        not in runtime_keys
    ]
    for item in runtime_findings:
        item["also_in_source_scan"] = (
            item["id"],
            item["package"],
            item["installed_version"],
        ) in source_keys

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

    for item in source_only_findings:
        findings.append(
            {
                "type": "source_vulnerability",
                "disposition": "source_only",
                **item,
            }
        )

    for item in runtime_findings:
        finding = {"type": "runtime_vulnerability", **item}
        findings.append(finding)
        if is_not_affected(item):
            finding["disposition"] = "not_affected"
            continue
        if item["id"] in kev_ids:
            finding["disposition"] = "reject"
            reject_reasons.append(
                f"{item['id']} ({item['package']} {item['installed_version']}) "
                "is listed in the CISA KEV catalog"
            )
        elif item["severity"] == "CRITICAL" or (
            item["cvss"] is not None and item["cvss"] >= 9.0
        ):
            if item["fixed_versions"]:
                finding["disposition"] = "reject"
                reject_reasons.append(
                    f"{item['id']} ({item['package']} {item['installed_version']}) "
                    f"is Critical severity; fixed version available: "
                    f"{', '.join(item['fixed_versions'])}"
                )
            else:
                finding["disposition"] = "manual_review"
                review_reasons.append(
                    f"{item['id']} ({item['package']} {item['installed_version']}) "
                    "is Critical severity with no fixed version reported"
                )
        elif item["severity"] in {"HIGH", "UNKNOWN"} or (
            item["cvss"] is not None and item["cvss"] >= 7.0
        ):
            finding["disposition"] = "manual_review"
            review_reasons.append(
                f"{item['id']} ({item['package']} {item['installed_version']}) "
                "requires vulnerability review"
            )
        else:
            finding["disposition"] = "monitor"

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
        "policy_version": 2,
        "commit_sha": getattr(args, "commit_sha", ""),
        "image_ref": getattr(args, "image_ref", "unknown"),
        "kev_catalog_date": kev_catalog.get("dateReleased"),
        "counts": {
            "secrets": len(gitleaks),
            "bandit": len(bandit["results"]),
            "vulnerabilities": len(runtime_findings),
            "source_vulnerabilities": len(source_only_findings),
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
    parser.add_argument("--commit-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()

    try:
        report = evaluate(args)
    except ValueError as exc:
        report = {
            "decision": "reject",
            "policy_version": 2,
            "commit_sha": args.commit_sha,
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
