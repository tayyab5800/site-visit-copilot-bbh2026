import copy
import json

import pytest
from fastapi.testclient import TestClient

from server.main import CHECKLIST_PATH, IMAGES_DIR, SAMPLE_PATH, app

client = TestClient(app)

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}
NON_FILLABLE_TYPES = {"Title", "Description", "Signature"}
HAS_REONIC_IMAGES = IMAGES_DIR.is_dir() and any(IMAGES_DIR.glob("*.jpeg"))


def test_health_and_cors() -> None:
    res = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"

    blocked = client.get("/health", headers={"Origin": "http://example.com"})
    assert blocked.status_code == 200
    assert "access-control-allow-origin" not in blocked.headers


@pytest.mark.skipif(not CHECKLIST_PATH.is_file(), reason="data/reonic/ checklist not present")
def test_post_visits_returns_empty_missing_checklist() -> None:
    res = client.post("/visits", json={})
    assert res.status_code == 200
    body = res.json()

    assert set(body.keys()) == {"visitId", "checklist", "photos", "flags"}
    assert isinstance(body["visitId"], str) and body["visitId"]
    assert body["photos"] == []
    assert body["flags"] == []

    template = json.loads(CHECKLIST_PATH.read_text(encoding="utf-8"))
    fillable_count = 0
    non_fillable_count = 0
    photo_slot_count = 0

    for block in body["checklist"]["blocks"]:
        for segment in block["segments"]:
            for item in segment["items"]:
                itype = item["type"]
                if itype in FILLABLE_TYPES:
                    fillable_count += 1
                    result = item["result"]
                    assert result["status"] == "missing"
                    assert result["confidence"] == 0.0
                    assert result["evidence"] == []
                    if itype == "Image":
                        expected_slots = {part["id"]: [] for part in item["parts"]}
                        assert result["value"] == expected_slots
                        photo_slot_count += len(expected_slots)
                    elif itype == "Checkbox":
                        assert result["value"] == []
                    else:
                        assert result["value"] is None
                elif itype in NON_FILLABLE_TYPES:
                    non_fillable_count += 1
                    assert "result" not in item

    assert fillable_count == 55
    assert non_fillable_count == 21
    assert photo_slot_count == 18

    stripped = copy.deepcopy(body["checklist"])
    for block in stripped["blocks"]:
        for segment in block["segments"]:
            for item in segment["items"]:
                item.pop("result", None)
    assert stripped == template

    # Empty POST body also works
    empty_res = client.post("/visits")
    assert empty_res.status_code == 200
    assert empty_res.json()["visitId"] != body["visitId"]

    # Stored visit can be retrieved via GET /visits/{id}
    fetched = client.get(f"/visits/{body['visitId']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


@pytest.mark.skipif(not SAMPLE_PATH.is_file(), reason="data/reonic/ sample visit not present")
def test_get_sample_visit() -> None:
    res = client.get("/visits/sample")
    assert res.status_code == 200
    expected = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    assert res.json() == expected


@pytest.mark.skipif(not HAS_REONIC_IMAGES, reason="data/reonic/ images not present")
def test_get_visit_photo_and_traversal_guard() -> None:
    sample_photo = next(IMAGES_DIR.glob("*.jpeg")).name
    res = client.get(f"/visits/sample/photos/{sample_photo}")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/")
    assert len(res.content) > 0

    missing = client.get("/visits/sample/photos/does_not_exist.jpeg")
    assert missing.status_code == 404

    traversal = client.get("/visits/sample/photos/..%2Fchecklist.example.en.json")
    assert traversal.status_code in (400, 404)
