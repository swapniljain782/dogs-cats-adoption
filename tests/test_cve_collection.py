import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.append(str(Path(__file__).resolve().parents[1]))
from scripts.collect_cve_dataset import (
    NVD_API_URL,
    collect_dataset,
    iter_nvd_records,
    normalize_cve,
    publication_windows,
    validate_kev_catalog,
)


def nvd_record(
    cve_id="CVE-2025-0001",
    published="2025-01-01T00:00:00.000",
):
    return {
        "cve": {
            "id": cve_id,
            "published": published,
            "lastModified": "2025-01-02T00:00:00.000",
            "vulnStatus": "Analyzed",
            "sourceIdentifier": "security@example.test",
            "descriptions": [{"lang": "en", "value": "Example vulnerability"}],
            "metrics": {
                "cvssMetricV31": [
                    {
                        "cvssData": {
                            "version": "3.1",
                            "baseScore": 8.1,
                            "baseSeverity": "HIGH",
                            "vectorString": "CVSS:3.1/AV:N/AC:L",
                        }
                    }
                ]
            },
            "weaknesses": [
                {"description": [{"lang": "en", "value": "CWE-79"}]}
            ],
        }
    }


class FakeResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=SimpleNamespace(status_code=self.status_code))

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def test_publication_windows_are_inclusive_and_max_120_days():
    windows = list(
        publication_windows(date(2025, 1, 1), date(2025, 5, 10))
    )
    assert windows == [
        (date(2025, 1, 1), date(2025, 4, 30)),
        (date(2025, 5, 1), date(2025, 5, 10)),
    ]
    assert all((window_end - window_start).days < 120 for window_start, window_end in windows)


def test_label_includes_kevs_added_on_day_90():
    record = nvd_record()
    normalized = normalize_cve(
        record,
        {"CVE-2025-0001": date(2025, 4, 1)},
        date(2025, 4, 1),
    )
    assert normalized["label_kev_within_90d"] == 1
    assert normalized["days_to_kev"] == 90
    assert normalized["cvss_base_score"] == 8.1
    assert normalized["cwe_ids"] == ["CWE-79"]


def test_kev_added_after_day_90_is_negative_and_immature_records_are_unlabeled():
    record = nvd_record()
    after_window = normalize_cve(
        record,
        {"CVE-2025-0001": date(2025, 4, 2)},
        date(2025, 4, 2),
    )
    immature = normalize_cve(record, {}, date(2025, 3, 31))
    assert after_window["label_kev_within_90d"] == 0
    assert immature["label_kev_within_90d"] is None
    assert immature["observation_matured"] is False


def test_temporally_inconsistent_kev_entry_is_not_labeled():
    normalized = normalize_cve(
        nvd_record(),
        {"CVE-2025-0001": date(2024, 12, 31)},
        date(2025, 4, 1),
    )
    assert normalized["label_kev_within_90d"] is None
    assert normalized["temporal_consistent"] is False


def test_nvd_pagination_uses_key_header_and_advances_offsets():
    records = [nvd_record(f"CVE-2025-{index:04d}") for index in range(3)]
    session = FakeSession(
        [
            FakeResponse(
                {"totalResults": 3, "vulnerabilities": records[:2]}
            ),
            FakeResponse(
                {"totalResults": 3, "vulnerabilities": records[2:]}
            ),
        ]
    )
    collected = list(
        iter_nvd_records(
            session,
            date(2025, 1, 1),
            date(2025, 1, 1),
            api_key="test-key",
            sleep=lambda _: None,
            page_size=2,
        )
    )
    assert len(collected) == 3
    assert [call[1]["params"]["startIndex"] for call in session.calls] == [0, 2]
    assert all(call[1]["headers"] == {"apiKey": "test-key"} for call in session.calls)
    assert all(call[0] == NVD_API_URL for call in session.calls)


def test_invalid_kev_catalog_fails_closed():
    with pytest.raises(ValueError, match="vulnerability entries"):
        validate_kev_catalog(
            {"dateReleased": "2025-04-01T00:00:00.000Z", "vulnerabilities": []}
        )


def test_collection_writes_raw_snapshot_labeled_data_and_hashes(tmp_path):
    kev = {
        "dateReleased": "2025-04-01T00:00:00.000Z",
        "vulnerabilities": [
            {"cveID": "CVE-2025-0001", "dateAdded": "2025-04-01"}
        ],
    }
    session = FakeSession(
        [
            FakeResponse(kev),
            FakeResponse(
                {
                    "totalResults": 1,
                    "vulnerabilities": [nvd_record()],
                }
            ),
        ]
    )
    output_dir = tmp_path / "dataset"
    metadata = collect_dataset(
        session,
        start_date=date(2025, 1, 1),
        end_date=date(2025, 1, 1),
        as_of_date=None,
        output_dir=output_dir,
        api_key="test-key",
        sleep=lambda _: None,
    )

    raw_record = json.loads((output_dir / "raw/nvd_cves.jsonl").read_text())
    dataset_record = json.loads(
        (output_dir / "processed/cve_dataset.jsonl").read_text()
    )
    assert raw_record["cve"]["id"] == "CVE-2025-0001"
    assert dataset_record["label_kev_within_90d"] == 1
    assert metadata["counts"]["positive_kev_within_90d"] == 1
    assert metadata["sha256"]["processed/cve_dataset.jsonl"]
    assert session.calls[0][1].get("headers") is None
    assert session.calls[1][1]["headers"] == {"apiKey": "test-key"}
    assert "test-key" not in json.dumps(metadata)
