import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.pipeline.rules as rules_mod
import server.store as store_mod
from server.main import app

client = TestClient(app)


def _sample_visit_result(visit_id: str, cab_status: str = "filled", notes_status: str = "missing") -> dict[str, Any]:
    return {
        "visitId": visit_id,
        "photos": [],
        "flags": [],
        "checklist": {
            "type": "h360Offer",
            "blocks": [
                {
                    "name": "PV",
                    "segments": [
                        {
                            "name": "Electrical",
                            "items": [
                                {"id": "t1", "type": "Title", "title": "Heading"},
                                {
                                    "id": "i-cab",
                                    "type": "Radio",
                                    "title": "Meter cabinet replacement",
                                    "required": True,
                                    "parts": [
                                        {"id": "p-yes", "text": "Yes"},
                                        {"id": "p-no", "text": "No"},
                                    ],
                                    "result": {
                                        "value": "p-yes" if cab_status == "filled" else None,
                                        "status": cab_status,
                                        "confidence": 0.9 if cab_status == "filled" else 0.0,
                                        "evidence": [{"kind": "photo", "file": "cab.jpeg"}] if cab_status == "filled" else [],
                                    },
                                },
                                {
                                    "id": "i-notes",
                                    "type": "Freetext",
                                    "title": "Meter cabinet number",
                                    "required": True,
                                    "parts": [],
                                    "result": {
                                        "value": "12345" if notes_status == "filled" else None,
                                        "status": notes_status,
                                        "confidence": 0.85 if notes_status == "filled" else 0.0,
                                        "evidence": [],
                                    },
                                },
                            ],
                        }
                    ],
                }
            ],
        },
    }


def test_extract_item_rows_produces_one_row_per_fillable_item() -> None:
    rows = store_mod.extract_item_rows(_sample_visit_result("v-1"))
    assert len(rows) == 2  # Title skipped; Radio + Freetext included
    by_id = {r["item_id"]: r for r in rows}
    assert by_id["i-cab"]["status"] == "filled"
    assert by_id["i-cab"]["evidence_count"] == 1
    assert by_id["i-cab"]["required"] == 1
    assert by_id["i-notes"]["status"] == "missing"
    assert by_id["i-notes"]["evidence_count"] == 0


def test_record_visit_and_most_missed_query_with_mocked_clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    inserted_ndjson: list[str] = []
    queries: list[str] = []

    def fake_ch_request(sql: str, *, body: bytes | None = None, config=None) -> str:
        queries.append(sql)
        if sql.startswith("INSERT INTO"):
            assert body is not None
            inserted_ndjson.append(body.decode("utf-8"))
            return ""
        if "SELECT" in sql:
            return json.dumps(
                {
                    "data": [
                        {
                            "item_title": "Meter cabinet number",
                            "item_type": "Freetext",
                            "missing_count": 2,
                            "conflict_count": 0,
                            "needs_human_count": 0,
                            "total_visits": 2,
                            "missing_pct": 100.0,
                        }
                    ]
                }
            )
        return ""

    monkeypatch.setattr(store_mod, "_ch_request", fake_ch_request)
    monkeypatch.setattr(store_mod, "_SCHEMA_READY", False)
    monkeypatch.setattr(store_mod, "_UNREACHABLE_UNTIL", 0.0)
    monkeypatch.setattr(store_mod, "is_trusted_checklist", lambda checklist: True)

    rec = store_mod.record_visit(_sample_visit_result("v-ch-1"))
    assert rec == {"backend": "clickhouse", "rows": 2}
    assert any("CREATE TABLE IF NOT EXISTS visit_item_results" in q for q in queries)
    assert len(inserted_ndjson) == 1
    parsed_rows = [json.loads(line) for line in inserted_ndjson[0].strip().splitlines()]
    assert len(parsed_rows) == 2

    report = store_mod.query_most_missed_items(limit=5)
    assert report["backend"] == "clickhouse"
    assert report["items"][0]["item_title"] == "Meter cabinet number"
    assert report["items"][0]["missing_count"] == 2

    # FastAPI analytics endpoint returns the query result
    res = client.get("/analytics/most-missed?limit=5")
    assert res.status_code == 200
    assert res.json()["items"][0]["item_title"] == "Meter cabinet number"


def test_tavily_source_lookup_caches_and_attaches_to_risk_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_file = tmp_path / "tavily_v1.json"
    calls: list[str] = []

    def fake_fetch(query: str, api_key: str, *, timeout_s: float = 5.0) -> str | None:
        calls.append(query)
        return "https://example.org/vde-ar-n-4100-guide"

    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(rules_mod, "_fetch_tavily_url", fake_fetch)
    monkeypatch.setattr(rules_mod, "TAVILY_CACHE_PATH", cache_file)
    monkeypatch.setattr(rules_mod, "_TAVILY_MEM_CACHE", None)

    url1 = rules_mod.lookup_rule_source("meter_cabinet")
    assert url1 == "https://example.org/vde-ar-n-4100-guide"
    assert len(calls) == 1

    # Second call hits cache with zero extra HTTP requests
    url2 = rules_mod.lookup_rule_source("meter_cabinet")
    assert url2 == url1
    assert len(calls) == 1

    # Risk flags produced by evaluate_domain_rules include Flag.source
    visit = _sample_visit_result("v-flag")
    flags = rules_mod.evaluate_domain_rules(visit["checklist"], [], [])
    cab_flags = [f for f in flags if f["level"] == "risk" and "meter cabinet" in f["text"].lower()]
    assert len(cab_flags) == 1
    assert cab_flags[0]["source"] == "https://example.org/vde-ar-n-4100-guide"


def test_fallback_rows_deque_caps_at_5000(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections import deque

    bounded: deque[dict[str, Any]] = deque(maxlen=store_mod.MAX_FALLBACK_ROWS)
    monkeypatch.setattr(store_mod, "_FALLBACK_ROWS", bounded)
    monkeypatch.setattr(store_mod, "_UNREACHABLE_UNTIL", float("inf"))
    monkeypatch.setattr(store_mod, "is_trusted_checklist", lambda checklist: True)

    assert store_mod.MAX_FALLBACK_ROWS == 5000
    assert isinstance(store_mod._FALLBACK_ROWS, deque)
    assert store_mod._FALLBACK_ROWS.maxlen == 5000

    # Each sample visit produces 2 rows; 2600 visits = 5200 rows (> 5000 cap).
    for idx in range(2600):
        res = store_mod.record_visit(_sample_visit_result(f"v-cap-{idx}"))
        assert res == {"backend": "fallback", "rows": 2}

    assert len(bounded) == 5000
    # Oldest visits were evicted; newest visit remains.
    assert bounded[0]["visit_id"] == "v-cap-100"
    assert bounded[-1]["visit_id"] == "v-cap-2599"


def test_uploaded_checklist_visits_never_reach_analytics(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(store_mod, "_ch_request", lambda sql, **kw: calls.append(sql) or "")
    res = store_mod.record_visit(_sample_visit_result("v-custom-1"))
    assert res == {"backend": "skipped", "rows": 0}
    assert calls == []
