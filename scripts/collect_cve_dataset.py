#!/usr/bin/env python3
"""Collect NVD CVEs and label matured records against the CISA KEV catalog."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections import Counter
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

NVD_API_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
KEV_CATALOG_URL = (
    "https://www.cisa.gov/sites/default/files/feeds/"
    "known_exploited_vulnerabilities.json"
)
RESULTS_PER_PAGE = 2000
MAX_WINDOW_DAYS = 120
OBSERVATION_DAYS = 90
REQUEST_TIMEOUT_SECONDS = 30
MAX_RETRIES = 5
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
OUTPUT_FILES = (
    Path("raw/cisa_kev.json"),
    Path("raw/nvd_cves.jsonl"),
    Path("processed/cve_dataset.jsonl"),
    Path("metadata.json"),
)
CVSS_METRIC_PREFERENCE = (
    "cvssMetricV40",
    "cvssMetricV31",
    "cvssMetricV30",
    "cvssMetricV2",
)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"Expected a calendar date in YYYY-MM-DD format: {value}"
        ) from exc


def parse_calendar_date(value: Any, field: str) -> date:
    if not isinstance(value, str) or len(value) < 10:
        raise ValueError(f"{field} must contain a YYYY-MM-DD date")
    try:
        return date.fromisoformat(value[:10])
    except ValueError as exc:
        raise ValueError(f"{field} must contain a YYYY-MM-DD date") from exc


def parse_nvd_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        # NVD timestamps are UTC, though its API may omit the Z suffix.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def publication_windows(start: date, end: date) -> Iterator[tuple[date, date]]:
    if start > end:
        raise ValueError("start date must not be after end date")
    current = start
    while current <= end:
        window_end = min(current + timedelta(days=MAX_WINDOW_DAYS - 1), end)
        yield current, window_end
        current = window_end + timedelta(days=1)


def nvd_timestamp(value: date, *, end_of_day: bool = False) -> str:
    timestamp = datetime_time(23, 59, 59, 999000) if end_of_day else datetime_time()
    return datetime.combine(value, timestamp, tzinfo=timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def request_json(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES - 1:
                raise RuntimeError(f"Request to {url} failed after retries") from exc
            sleep(2**attempt)
            continue

        if response.status_code in RETRYABLE_STATUSES:
            if attempt == MAX_RETRIES - 1:
                raise RuntimeError(
                    f"Request to {url} failed after retries "
                    f"(HTTP {response.status_code})"
                )
            retry_after = response.headers.get("Retry-After")
            try:
                delay = float(retry_after) if retry_after is not None else 2**attempt
            except ValueError:
                delay = float(2**attempt)
            sleep(max(delay, 0))
            continue

        try:
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            status = response.status_code
            raise RuntimeError(
                f"Request to {url} failed with HTTP {status}"
            ) from exc
        except ValueError as exc:
            raise RuntimeError(f"Data source {url} returned invalid JSON") from exc

    raise RuntimeError(f"Request to {url} failed after retries")


def validate_kev_catalog(catalog: Any) -> tuple[date, dict[str, date]]:
    if not isinstance(catalog, dict):
        raise ValueError("CISA KEV catalog must be a JSON object")
    catalog_date = parse_calendar_date(catalog.get("dateReleased"), "KEV dateReleased")
    entries = catalog.get("vulnerabilities")
    if not isinstance(entries, list) or not entries:
        raise ValueError("CISA KEV catalog must contain vulnerability entries")

    added_dates: dict[str, date] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("CISA KEV catalog contains an invalid entry")
        cve_id = entry.get("cveID")
        if not isinstance(cve_id, str) or not cve_id:
            raise ValueError("CISA KEV entry is missing cveID")
        added_date = parse_calendar_date(entry.get("dateAdded"), "KEV dateAdded")
        if added_date > catalog_date:
            raise ValueError(f"CISA KEV entry {cve_id} is dated after the catalog")
        added_dates[cve_id] = added_date
    return catalog_date, added_dates


def iter_nvd_records(
    session: requests.Session,
    start: date,
    end: date,
    *,
    api_key: str | None,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
    page_size: int = RESULTS_PER_PAGE,
) -> Iterator[dict[str, Any]]:
    if not 1 <= page_size <= RESULTS_PER_PAGE:
        raise ValueError(f"page size must be between 1 and {RESULTS_PER_PAGE}")

    headers = {"apiKey": api_key} if api_key else None
    delay = 0.7 if api_key else 6.1
    seen_cves: set[str] = set()
    request_count = 0

    for window_start, window_end in publication_windows(start, end):
        if progress:
            progress(f"Collecting NVD publications {window_start} through {window_end}")
        start_index = 0
        total_results: int | None = None

        while total_results is None or start_index < total_results:
            if request_count:
                sleep(delay)
            payload = request_json(
                session,
                NVD_API_URL,
                params={
                    "pubStartDate": nvd_timestamp(window_start),
                    "pubEndDate": nvd_timestamp(window_end, end_of_day=True),
                    "startIndex": start_index,
                    "resultsPerPage": page_size,
                },
                headers=headers,
                sleep=sleep,
            )
            request_count += 1
            if not isinstance(payload, dict):
                raise ValueError("NVD response must be a JSON object")
            page_total = payload.get("totalResults")
            records = payload.get("vulnerabilities")
            if (
                not isinstance(page_total, int)
                or isinstance(page_total, bool)
                or page_total < 0
                or not isinstance(records, list)
            ):
                raise ValueError("NVD response is missing valid pagination fields")
            total_results = page_total
            if not records and start_index < total_results:
                raise RuntimeError("NVD returned an empty page before the final result")

            for record in records:
                if not isinstance(record, dict) or not isinstance(
                    record.get("cve"), dict
                ):
                    raise ValueError("NVD response contains an invalid CVE record")
                cve_id = record["cve"].get("id")
                if not isinstance(cve_id, str) or not cve_id:
                    raise ValueError("NVD CVE record is missing its ID")
                if cve_id not in seen_cves:
                    seen_cves.add(cve_id)
                    yield record

            if start_index + len(records) >= total_results:
                break
            if not records:
                raise RuntimeError("NVD pagination made no progress")
            start_index += len(records)


def _description(cve: dict[str, Any]) -> str:
    descriptions = cve.get("descriptions") or []
    english = [
        item.get("value")
        for item in descriptions
        if isinstance(item, dict)
        and item.get("lang") == "en"
        and isinstance(item.get("value"), str)
    ]
    if english:
        return english[0]
    return next(
        (
            item["value"]
            for item in descriptions
            if isinstance(item, dict) and isinstance(item.get("value"), str)
        ),
        "",
    )


def _cvss(cve: dict[str, Any]) -> dict[str, Any]:
    metrics = cve.get("metrics") or {}
    if not isinstance(metrics, dict):
        return {
            "version": None,
            "base_score": None,
            "base_severity": None,
            "vector": None,
        }
    for metric_name in CVSS_METRIC_PREFERENCE:
        entries = metrics.get(metric_name)
        if not isinstance(entries, list) or not entries:
            continue
        metric = entries[0]
        if not isinstance(metric, dict):
            continue
        data = metric.get("cvssData")
        if not isinstance(data, dict):
            continue
        score = data.get("baseScore")
        return {
            "version": data.get("version"),
            "base_score": score if isinstance(score, (int, float)) else None,
            "base_severity": data.get("baseSeverity") or metric.get("baseSeverity"),
            "vector": data.get("vectorString"),
        }
    return {
        "version": None,
        "base_score": None,
        "base_severity": None,
        "vector": None,
    }


def _cwe_ids(cve: dict[str, Any]) -> list[str]:
    cwe_ids = set()
    for weakness in cve.get("weaknesses") or []:
        if not isinstance(weakness, dict):
            continue
        for item in weakness.get("description") or []:
            if (
                isinstance(item, dict)
                and item.get("lang") == "en"
                and isinstance(item.get("value"), str)
                and item["value"].startswith("CWE-")
            ):
                cwe_ids.add(item["value"])
    return sorted(cwe_ids)


def normalize_cve(
    record: dict[str, Any],
    kev_added_dates: dict[str, date],
    as_of_date: date,
) -> dict[str, Any]:
    cve = record["cve"]
    cve_id = cve["id"]
    published = parse_nvd_timestamp(cve.get("published"), "NVD published")
    published_date = published.date()
    kev_added = kev_added_dates.get(cve_id)
    days_to_kev = (kev_added - published_date).days if kev_added else None
    observation_matured = (
        published_date + timedelta(days=OBSERVATION_DAYS) <= as_of_date
    )
    temporally_consistent = days_to_kev is None or days_to_kev >= 0

    label = None
    if observation_matured and temporally_consistent:
        label = int(days_to_kev is not None and days_to_kev <= OBSERVATION_DAYS)

    cvss = _cvss(cve)
    return {
        "cve_id": cve_id,
        "published": published.isoformat().replace("+00:00", "Z"),
        "nvd_last_modified": cve.get("lastModified"),
        "vulnerability_status": cve.get("vulnStatus"),
        "source_identifier": cve.get("sourceIdentifier"),
        "description_en": _description(cve),
        "cvss_version": cvss["version"],
        "cvss_base_score": cvss["base_score"],
        "cvss_base_severity": cvss["base_severity"],
        "cvss_vector": cvss["vector"],
        "cwe_ids": _cwe_ids(cve),
        "kev_added_date": kev_added.isoformat() if kev_added else None,
        "days_to_kev": days_to_kev,
        "observation_matured": observation_matured,
        "temporal_consistent": temporally_consistent,
        "label_kev_within_90d": label,
    }


def _write_json_line(file_handle, value: Any) -> None:
    file_handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_handle:
        for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_dataset(
    session: requests.Session,
    *,
    start_date: date,
    end_date: date | None,
    as_of_date: date | None,
    output_dir: Path,
    api_key: str | None,
    overwrite: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    if start_date < date(2002, 1, 1):
        raise ValueError("NVD CVE API 2.0 publication queries start in 2002")

    output_dir = output_dir.resolve()
    existing_outputs = [output_dir / path for path in OUTPUT_FILES]
    if not overwrite and any(path.exists() for path in existing_outputs):
        raise FileExistsError(
            f"Output files already exist under {output_dir}; use --overwrite "
            "or select a new output directory"
        )
    output_dir.mkdir(parents=True, exist_ok=True)

    kev_catalog = request_json(session, KEV_CATALOG_URL, sleep=sleep)
    catalog_date, all_kev_dates = validate_kev_catalog(kev_catalog)
    effective_as_of = as_of_date or catalog_date
    if effective_as_of > catalog_date:
        raise ValueError("as-of date cannot be later than the CISA KEV snapshot")
    kev_dates = {
        cve_id: added_date
        for cve_id, added_date in all_kev_dates.items()
        if added_date <= effective_as_of
    }
    latest_matured_publication = effective_as_of - timedelta(
        days=OBSERVATION_DAYS
    )
    effective_end = end_date or latest_matured_publication
    if start_date > effective_end:
        raise ValueError("start date must not be after the effective end date")
    if effective_end > latest_matured_publication:
        raise ValueError(
            "end date includes CVEs without a full 90-day observation window"
        )

    with tempfile.TemporaryDirectory(
        prefix=".cve-collection-", dir=output_dir
    ) as temporary_dir:
        stage = Path(temporary_dir)
        raw_dir = stage / "raw"
        processed_dir = stage / "processed"
        raw_dir.mkdir()
        processed_dir.mkdir()
        kev_path = raw_dir / "cisa_kev.json"
        nvd_path = raw_dir / "nvd_cves.jsonl"
        dataset_path = processed_dir / "cve_dataset.jsonl"
        kev_path.write_text(
            json.dumps(kev_catalog, ensure_ascii=False, indent=2) + "\n"
        )

        counts: Counter[str] = Counter()
        with nvd_path.open("w", encoding="utf-8") as raw_file, dataset_path.open(
            "w", encoding="utf-8"
        ) as dataset_file:
            for record in iter_nvd_records(
                session,
                start_date,
                effective_end,
                api_key=api_key,
                sleep=sleep,
                progress=progress,
            ):
                _write_json_line(raw_file, record)
                counts["nvd_records"] += 1
                normalized = normalize_cve(record, kev_dates, effective_as_of)
                if not normalized["observation_matured"]:
                    counts["excluded_not_mature"] += 1
                    continue
                if not normalized["temporal_consistent"]:
                    counts["excluded_temporal_inconsistency"] += 1
                    continue
                _write_json_line(dataset_file, normalized)
                counts["dataset_records"] += 1
                counts[f"label_{normalized['label_kev_within_90d']}"] += 1

        metadata = {
            "schema_version": 1,
            "collected_at_utc": datetime.now(timezone.utc).isoformat(),
            "sources": {
                "nvd_api": NVD_API_URL,
                "cisa_kev_catalog": KEV_CATALOG_URL,
                "cisa_catalog_date_released": kev_catalog["dateReleased"],
            },
            "query": {
                "published_start_date": start_date.isoformat(),
                "published_end_date": effective_end.isoformat(),
                "as_of_date": effective_as_of.isoformat(),
                "observation_horizon_days": OBSERVATION_DAYS,
            },
            "counts": {
                "nvd_records": counts["nvd_records"],
                "dataset_records": counts["dataset_records"],
                "positive_kev_within_90d": counts["label_1"],
                "negative_kev_within_90d": counts["label_0"],
                "excluded_not_mature": counts["excluded_not_mature"],
                "excluded_temporal_inconsistency": counts[
                    "excluded_temporal_inconsistency"
                ],
            },
            "label_definition": (
                "1 when CISA dateAdded is on or after the NVD publication date "
                "and no later than 90 calendar days after publication; 0 when "
                "no such addition exists by the as-of date. Records are included "
                "only after the full 90-day observation window has elapsed."
            ),
            "label_only_fields": ["kev_added_date", "days_to_kev"],
            "point_in_time_limitation": (
                "NVD API 2.0 returns current CVE records, not historical "
                "as-published snapshots. Fields such as descriptions, CWE, and "
                "CVSS may have changed after publication; do not treat them as "
                "historically available without an independent point-in-time source."
            ),
            "sha256": {
                "raw/cisa_kev.json": _sha256(kev_path),
                "raw/nvd_cves.jsonl": _sha256(nvd_path),
                "processed/cve_dataset.jsonl": _sha256(dataset_path),
            },
        }
        metadata_path = stage / "metadata.json"
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )

        for relative_path in OUTPUT_FILES:
            target = output_dir / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / relative_path, target)

    return metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-date",
        type=parse_date,
        required=True,
        help="first CVE publication date to collect (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--end-date",
        type=parse_date,
        help="last publication date; defaults to the last fully matured date",
    )
    parser.add_argument(
        "--as-of-date",
        type=parse_date,
        help="KEV observation cutoff; defaults to the downloaded catalog date",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/cve_research"),
        help="output directory for raw snapshots, dataset, and metadata",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace existing collector output files",
    )
    args = parser.parse_args(argv)
    api_key = os.environ.get("NVD_API_KEY")
    if not api_key:
        print(
            "NVD_API_KEY is not set; using NVD's anonymous request limit.",
            file=sys.stderr,
        )

    try:
        with requests.Session() as session:
            metadata = collect_dataset(
                session,
                start_date=args.start_date,
                end_date=args.end_date,
                as_of_date=args.as_of_date,
                output_dir=args.output_dir,
                api_key=api_key,
                overwrite=args.overwrite,
                progress=lambda message: print(message, file=sys.stderr),
            )
    except (FileExistsError, OSError, RuntimeError, ValueError) as exc:
        print(f"Data collection failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(metadata, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
