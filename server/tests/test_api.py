import copy
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as server_main
from server.main import CHECKLIST_PATH, DEMO_VISIT_PATH, IMAGES_DIR, app

client = TestClient(app)

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}
NON_FILLABLE_TYPES = {"Title", "Description", "Signature"}
HAS_REONIC_IMAGES = IMAGES_DIR.is_dir() and any(IMAGES_DIR.glob("*.jpeg"))


def _synthetic_checklist() -> dict[str, Any]:
    return {
        "blocks": [
            {
                "id": "b-pv",
                "name": "PV",
                "segments": [
                    {
                        "id": "s-cab",
                        "name": "Meter cabinet",
                        "items": [
                            {
                                "id": "i-cab-photo",
                                "type": "Image",
                                "title": "Photos of the meter cabinet",
                                "parts": [
                                    {"id": "p-cab-open", "title": "Open meter cabinet", "required": True},
                                ],
                            },
                            {
                                "id": "i-cab-replace",
                                "type": "Radio",
                                "title": "Meter cabinet replacement",
                                "required": True,
                                "parts": [
                                    {"id": "p-yes", "text": "Yes"},
                                    {"id": "p-no", "text": "No"},
                                    {"id": "p-unsure", "text": "Not sure"},
                                ],
                            },
                            {
                                "id": "i-notes",
                                "type": "Freetext",
                                "title": "Additional notes",
                                "required": True,
                                "parts": [],
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _find_item(checklist: dict[str, Any], title_needle: str, item_type: str | None = None) -> dict[str, Any]:
    needle = title_needle.lower()
    for block in checklist["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if item_type and item["type"] != item_type:
                    continue
                if needle in item.get("title", "").lower():
                    return item
    raise KeyError(f"Item not found: {title_needle!r} ({item_type})")


def _find_part_id(item: dict[str, Any], needle: str) -> str:
    low = needle.lower()
    for part in item.get("parts", []):
        label = (part.get("text") or part.get("title") or "").lower()
        if low in label:
            return part["id"]
    raise KeyError(f"Part not found on {item['title']!r}: {needle!r}")


def _item_by_id(visit: dict[str, Any], item_id: str) -> dict[str, Any]:
    for block in visit["checklist"]["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if item["id"] == item_id:
                    return item
    raise KeyError(item_id)


def _poll_visit(visit_id: str, timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = client.get(f"/visits/{visit_id}")
        if res.status_code == 200:
            return res.json()
        assert res.status_code == 202, f"Unexpected status {res.status_code}: {res.text}"
        time.sleep(0.02)
    raise AssertionError(f"Visit {visit_id} did not finish within {timeout_s}s")


def test_health_is_public_and_has_no_cors() -> None:
    res = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    # The browser reaches the API only through the web app's same-origin proxy, so no CORS headers.
    assert "access-control-allow-origin" not in res.headers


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

    empty_res = client.post("/visits")
    assert empty_res.status_code == 200
    assert empty_res.json()["visitId"] != body["visitId"]

    fetched = client.get(f"/visits/{body['visitId']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


def test_multipart_post_202_polling_uploads_patch_and_add_photo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Runs without data/reonic/: covers POST multipart → 202 → 200, upload photo, PATCH, POST /photos."""
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")

    gate = threading.Event()
    triage_calls: list[list[str]] = []
    transcript_calls: list[int] = []

    def fake_triage(photo_paths: list[Path], checklist: dict[str, Any], **kwargs: Any) -> list[dict[str, Any]]:
        gate.wait(timeout=3.0)
        triage_calls.append([p.name for p in photo_paths])
        out = []
        for p in photo_paths:
            if "asbestos" in p.name:
                out.append(
                    {
                        "file": p.name,
                        "shows": "Weathered corrugated fibre cement garage roof.",
                        "quality": "ok",
                        "slots": [],
                        "facts": ["Corrugated fibre cement roof (possible asbestos)"],
                    }
                )
            else:
                out.append(
                    {
                        "file": p.name,
                        "shows": "Old open meter cabinet on wooden board with screw-in fuses.",
                        "quality": "ok",
                        "slots": ["p-cab-open"],
                        "facts": ["Old meter cabinet on wooden board", "Complete replacement of meter cabinet required"],
                    }
                )
        return out

    def fake_transcript(transcript: Any, checklist: dict[str, Any], **kwargs: Any) -> list[dict[str, Any]]:
        transcript_calls.append(1)
        return [
            {
                "item_id": "i-cab-replace",
                "item_type": "Radio",
                "proposed_part_ids": ["p-yes"],
                "proposed_text": None,
                "fact": "Old meter cabinet needs replacement.",
                "speaker_role": "consultant",
                "confidence": 0.9,
                "evidence": [{"kind": "transcript", "segment": 0, "time": 5.0, "quote": "cabinet has to go"}],
            }
        ]

    monkeypatch.setattr(server_main, "triage_photos", fake_triage)
    monkeypatch.setattr(server_main, "extract_transcript_facts", fake_transcript)

    checklist_json = json.dumps(_synthetic_checklist())
    transcript_json = json.dumps(
        {"segments": [{"timeSeconds": 5.0, "speaker": "Consultant", "text": "This cabinet has to go."}]}
    )

    # 1. POST /visits (multipart) returns visitId at once while pipeline runs in background
    post_res = client.post(
        "/visits",
        data={"checklist": checklist_json},
        files=[
            ("transcript", ("visit.json", transcript_json.encode("utf-8"), "application/json")),
            ("photos", ("old_cabinet.jpeg", b"\xff\xd8\xffFAKEJPEG1", "image/jpeg")),
        ],
    )
    assert post_res.status_code == 202
    visit_id = post_res.json()["visitId"]
    assert post_res.json()["status"] == "running"

    # Files saved under data/uploads/<visitId>/
    upload_dir = tmp_path / "uploads" / visit_id
    assert (upload_dir / "transcript.json").is_file()
    assert (upload_dir / "old_cabinet.jpeg").is_file()

    # 2. GET /visits/{id} answers 202 while pipeline is still running
    running_res = client.get(f"/visits/{visit_id}")
    assert running_res.status_code == 202
    assert running_res.json() == {"visitId": visit_id, "status": "running"}

    # Release pipeline and poll until 200 VisitResult
    gate.set()
    visit = _poll_visit(visit_id)
    assert visit["visitId"] == visit_id
    assert len(visit["photos"]) == 1
    assert len(triage_calls) == 1 and triage_calls[0] == ["old_cabinet.jpeg"]
    assert len(transcript_calls) == 1

    # Old meter cabinet risk flag present and Additional notes is missing
    assert any(f["level"] == "risk" and "meter cabinet" in f["text"].lower() for f in visit["flags"])
    assert any(f["level"] == "missing" and "additional notes" in f["text"].lower() for f in visit["flags"])

    # 3. GET /visits/{id}/photos/{file} serves the uploaded photo and guards traversal
    photo_res = client.get(f"/visits/{visit_id}/photos/old_cabinet.jpeg")
    assert photo_res.status_code == 200
    assert photo_res.content == b"\xff\xd8\xffFAKEJPEG1"
    assert client.get(f"/visits/{visit_id}/photos/..%2Ftranscript.json").status_code in (400, 404)

    # 4. PATCH /visits/{id}/items/{itemId} sets installer override and re-runs rules WITHOUT Gemini
    patch_cab = client.patch(f"/visits/{visit_id}/items/i-cab-replace", json={"value": "p-no"})
    assert patch_cab.status_code == 200
    patched_visit = patch_cab.json()
    cab_res = _item_by_id(patched_visit, "i-cab-replace")["result"]
    assert cab_res == {
        "value": "p-no",
        "status": "filled",
        "confidence": 1.0,
        "evidence": [],
        "note": "Set by installer",
    }
    assert not any(f["level"] == "risk" and "meter cabinet" in f["text"].lower() for f in patched_visit["flags"])
    assert len(triage_calls) == 1
    assert len(transcript_calls) == 1

    # Answering the missing Freetext item clears the missing-answer flag
    patch_notes = client.patch(f"/visits/{visit_id}/items/i-notes", json={"value": "Customer wants autumn install."})
    assert patch_notes.status_code == 200
    notes_visit = patch_notes.json()
    assert _item_by_id(notes_visit, "i-notes")["result"]["status"] == "filled"
    assert not any(f["level"] == "missing" and "additional notes" in f["text"].lower() for f in notes_visit["flags"])

    # 5. POST /visits/{id}/photos triages ONLY the new photo, preserves overrides, updates flags
    add_res = client.post(
        f"/visits/{visit_id}/photos",
        files=[("photos", ("garage_asbestos.jpeg", b"\xff\xd8\xffFAKEJPEG2", "image/jpeg"))],
    )
    assert add_res.status_code == 200
    updated_visit = add_res.json()
    assert len(triage_calls) == 2
    assert triage_calls[1] == ["garage_asbestos.jpeg"]  # Only the new photo was triaged!
    assert len(transcript_calls) == 1  # Transcript was NOT re-extracted!
    assert len(updated_visit["photos"]) == 2
    assert any(f["level"] == "risk" and "asbestos" in f["text"].lower() for f in updated_visit["flags"])
    # Installer override stayed in place so meter cabinet remains cleared
    assert not any(f["level"] == "risk" and "meter cabinet" in f["text"].lower() for f in updated_visit["flags"])
    assert client.get(f"/visits/{visit_id}/photos/garage_asbestos.jpeg").status_code == 200


@pytest.mark.skipif(not DEMO_VISIT_PATH.is_file(), reason="data/reonic/demo_visit.json not present")
def test_get_sample_visit_runs_cached_pipeline_under_2s_and_supports_patch() -> None:
    t0 = time.perf_counter()
    res = client.get("/visits/sample")
    elapsed = time.perf_counter() - t0
    assert res.status_code == 200
    assert elapsed < 2.0, f"GET /visits/sample took {elapsed:.2f}s (must be < 2.0s from cache)"

    visit = res.json()
    assert set(visit.keys()) == {"visitId", "checklist", "photos", "flags", "handoff"}
    assert len(visit["photos"]) >= 5
    risk_texts = [f["text"].lower() for f in visit["flags"] if f["level"] == "risk"]
    assert any("meter cabinet" in t for t in risk_texts)
    assert any("asbestos" in t for t in risk_texts)

    # PATCHing Meter cabinet replacement to No on the sample visit clears the cabinet risk flag
    cab_item = _find_item(visit["checklist"], "meter cabinet replacement", "Radio")
    cab_no = _find_part_id(cab_item, "no")
    patch_res = client.patch(f"/visits/{visit['visitId']}/items/{cab_item['id']}", json={"value": cab_no})
    assert patch_res.status_code == 200
    after = patch_res.json()
    assert _item_by_id(after, cab_item["id"])["result"]["note"] == "Set by installer"
    assert not any(
        f["level"] == "risk" and "meter cabinet" in f["text"].lower() for f in after["flags"]
    )


@pytest.mark.skipif(not HAS_REONIC_IMAGES, reason="data/reonic/ images not present")
def test_get_visit_photo_and_traversal_guard() -> None:
    sample = client.get("/visits/sample").json()
    sample_photo = sample["photos"][0]["file"]
    res = client.get(f"/visits/sample/photos/{sample_photo}")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/")
    assert len(res.content) > 0

    # Only the visit's own photos are served, not every image in the folder.
    other = next(p.name for p in IMAGES_DIR.glob("*.jpeg") if p.name not in {ph["file"] for ph in sample["photos"]})
    assert client.get(f"/visits/sample/photos/{other}").status_code == 404

    missing = client.get("/visits/sample/photos/does_not_exist.jpeg")
    assert missing.status_code == 404

    traversal = client.get("/visits/sample/photos/..%2Fchecklist.example.en.json")
    assert traversal.status_code in (400, 404)
