from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.eval.second_checklist import build_second_checklist
from server.main import DEMO_VISIT_PATH, app
from server.pipeline.concepts import CONCEPT_PROMPT_VERSION, heuristic_checklist_concepts
from server.pipeline.handoff import _FLAG_MAIN_FUSE_RE, compute_handoff

client = TestClient(app)


def _row_by_team(visit: dict[str, Any], team: str) -> dict[str, Any]:
    for row in visit["handoff"]:
        if row["team"] == team:
            return row
    raise KeyError(f"Handoff row not found: {team}")


def _find_item(checklist: dict[str, Any], title_needle: str) -> dict[str, Any]:
    needle = title_needle.lower()
    for block in checklist["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if needle in str(item.get("title") or "").lower():
                    return item
    raise KeyError(title_needle)


def test_compute_handoff_synthetic_all_five_teams_and_ready_transitions() -> None:
    checklist = {
        "type": "PV",
        "blocks": [
            {
                "name": "PV",
                "segments": [
                    {
                        "name": "Building and roof",
                        "items": [
                            {
                                "id": "i-heritage",
                                "type": "Radio",
                                "title": "Is the building listed (heritage protection)?",
                                "required": True,
                                "parts": [
                                    {"id": "p-her-yes", "text": "Yes"},
                                    {"id": "p-her-no", "text": "No"},
                                ],
                                "result": {"value": None, "status": "missing", "confidence": 0.0, "evidence": []},
                            },
                            {
                                "id": "i-cab",
                                "type": "Radio",
                                "title": "Meter cabinet replacement",
                                "required": True,
                                "parts": [
                                    {"id": "p-cab-yes", "text": "Yes"},
                                    {"id": "p-cab-no", "text": "No"},
                                ],
                                "result": {"value": "p-cab-yes", "status": "filled", "confidence": 0.9, "evidence": []},
                            },
                        ],
                    }
                ],
            },
            {
                "name": "Grid operator registration",
                "segments": [
                    {
                        "name": "PV system",
                        "items": [
                            {
                                "id": "i-poa",
                                "type": "Image",
                                "title": "Photo or file of the power of attorney",
                                "parts": [{"id": "s-poa", "title": "Power of attorney", "required": False}],
                                "result": {"value": {"s-poa": []}, "status": "missing", "confidence": 0.0, "evidence": []},
                            },
                            {
                                "id": "i-m180",
                                "type": "Image",
                                "title": "Photo of meter 1.8.0",
                                "parts": [{"id": "s-180", "title": "Meter 1.8.0", "required": False}],
                                "result": {"value": {"s-180": ["glare.jpeg"]}, "status": "needs_human", "confidence": 0.6, "evidence": []},
                            },
                            {
                                "id": "i-m280",
                                "type": "Image",
                                "title": "Photo of meter 2.8.0",
                                "parts": [{"id": "s-280", "title": "Meter 2.8.0", "required": False}],
                                "result": {"value": {"s-280": []}, "status": "missing", "confidence": 0.0, "evidence": []},
                            },
                        ],
                    }
                ],
            },
        ],
    }
    photos = [{"file": "glare.jpeg", "shows": "Glare on meter", "quality": "glare", "slots": ["s-180"]}]
    flags = [
        {"level": "risk", "text": "Old meter cabinet requires replacement.", "itemIds": ["i-cab"]},
        {"level": "risk", "text": "Possible asbestos roof detected.", "itemIds": []},
        {"level": "risk", "text": "Tight delivery access or clearance (72 cm width).", "itemIds": []},
    ]

    rows = compute_handoff(checklist, photos, flags)
    assert [r["team"] for r in rows] == ["planning", "offer", "grid", "crew", "homeowner"]
    assert [r["step"] for r in rows] == [1, 2, 3, 4, 5]

    by_team = {r["team"]: r for r in rows}
    assert by_team["planning"]["status"] == "blocked"
    assert by_team["planning"]["count"] == 1
    assert "i-heritage" in by_team["planning"]["itemIds"]

    assert by_team["offer"]["status"] == "warn"
    offer_notes = " ".join(by_team["offer"]["notes"]).lower()
    assert "meter cabinet" in offer_notes
    assert "asbestos" in offer_notes
    assert "buffer tank" in offer_notes

    assert by_team["grid"]["status"] == "blocked"
    grid_notes = " ".join(by_team["grid"]["notes"]).lower()
    assert "power of attorney" in grid_notes
    assert "2.8.0" in grid_notes
    assert "1.8.0" in grid_notes and "glare" in grid_notes

    crew_notes = " ".join(by_team["crew"]["notes"]).lower()
    assert "asbestos" in crew_notes
    assert "access" in crew_notes

    assert by_team["homeowner"]["status"] == "blocked"
    assert by_team["homeowner"]["count"] == 2  # heritage answer + glare retake


@pytest.mark.skipif(not DEMO_VISIT_PATH.is_file(), reason="data/reonic/demo_visit.json not present")
def test_demo_visit_handoff_rows_and_patch_updates_planning_count() -> None:
    res = client.get("/visits/sample")
    assert res.status_code == 200
    visit = res.json()

    assert "handoff" in visit
    assert len(visit["handoff"]) == 5
    assert [r["team"] for r in visit["handoff"]] == [
        "planning",
        "offer",
        "grid",
        "crew",
        "homeowner",
    ]

    grid = _row_by_team(visit, "grid")
    assert grid["status"] == "blocked"
    grid_notes = " ".join(grid["notes"]).lower()
    assert "power of attorney" in grid_notes
    assert "2.8.0" in grid_notes
    assert "1.8.0" in grid_notes and "glare" in grid_notes

    offer = _row_by_team(visit, "offer")
    assert offer["count"] == 3
    assert any("meter cabinet replacement" in n.lower() for n in offer["notes"])
    assert not any("when should the project" in n.lower() for n in offer["notes"])

    planning_before = _row_by_team(visit, "planning")
    assert planning_before["status"] == "blocked"
    count_before = planning_before["count"]

    # Answer a missing Planning item ("Is the building listed (heritage protection)?") via PATCH
    heritage = _find_item(visit["checklist"], "is the building listed")
    no_part = next(p["id"] for p in heritage["parts"] if p["text"].strip().lower() == "no")
    patch_res = client.patch(f"/visits/{visit['visitId']}/items/{heritage['id']}", json={"value": no_part})
    assert patch_res.status_code == 200
    updated = patch_res.json()

    planning_after = _row_by_team(updated, "planning")
    assert planning_after["count"] == count_before - 1


def test_neighbour_flag_maps_to_crew_noise_only_and_offer_excludes_conflicts() -> None:
    checklist = {
        "type": "PV",
        "blocks": [
            {
                "name": "PV",
                "segments": [
                    {
                        "name": "Basics",
                        "items": [
                            {
                                "id": "i-time",
                                "type": "Radio",
                                "title": "When should the project be carried out?",
                                "required": True,
                                "parts": [{"id": "p-now", "text": "ASAP"}, {"id": "p-later", "text": "In 4-6 months"}],
                                "result": {"value": "p-later", "status": "conflict", "confidence": 0.6, "evidence": []},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    flags = [
        {
            "level": "risk",
            "text": "Close distance to neighbouring building (narrow passage): verify heat pump acoustic/noise compliance and airflow clearance.",
            "itemIds": [],
        },
        {
            "level": "conflict",
            "text": "Conflicting timeline statements in transcript.",
            "itemIds": ["i-time"],
        },
    ]

    rows = compute_handoff(checklist, [], flags)
    by_team = {r["team"]: r for r in rows}

    assert by_team["offer"]["count"] == 0
    assert by_team["offer"]["status"] == "ready"

    crew_labels = [e["label"] for e in by_team["crew"]["items"]]
    assert crew_labels == ["Neighbour noise / clearance"]

    # Word-boundary guard on 'hak' in _FLAG_MAIN_FUSE_RE
    assert _FLAG_MAIN_FUSE_RE.search("Inspect HAK amperage") is not None
    assert _FLAG_MAIN_FUSE_RE.search("Roof tile shaken loose") is None


def test_second_checklist_missing_meter_serial_shows_in_grid() -> None:
    assert CONCEPT_PROMPT_VERSION == "v2"
    checklist = build_second_checklist()
    for block in checklist["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                itype = item.get("type")
                if itype == "Image":
                    item["result"] = {
                        "value": {p["id"]: [] for p in item.get("parts", [])},
                        "status": "missing",
                        "confidence": 0.0,
                        "evidence": [],
                    }
                elif itype in ("Radio", "Checkbox", "Freetext"):
                    item["result"] = {
                        "value": [] if itype == "Checkbox" else None,
                        "status": "missing",
                        "confidence": 0.0,
                        "evidence": [],
                    }

    concepts = heuristic_checklist_concepts(checklist)
    assert concepts["meter_number"]["item_ids"], "meter_number concept must match Primary electricity meter serial"
    assert concepts["grid_14a"]["item_ids"], "grid_14a concept must match § 14a EnWG item"

    rows = compute_handoff(checklist, [], [], concept_map=concepts)
    grid = next(r for r in rows if r["team"] == "grid")
    grid_labels = [e["label"] for e in grid["items"]]

    assert grid["status"] == "blocked"
    assert "Primary electricity meter serial" in grid_labels
    assert "Grid fee reduction" in grid_labels
    assert any("1.8.0" in lbl for lbl in grid_labels)
    # Sibling non-meter slot in same Image item must not be misclassified as a meter photo
    assert not any("open main meter cabinet" in lbl.lower() for lbl in grid_labels)

    # Also verify concept_map alone routes an arbitrarily named item in a non-grid block to Grid
    custom_cl = {
        "type": "Custom",
        "blocks": [
            {
                "name": "Allgemein",
                "segments": [
                    {
                        "name": "Technik",
                        "items": [
                            {
                                "id": "item-x-serial",
                                "type": "Freetext",
                                "title": "Identifikationsnummer Strom",
                                "required": True,
                                "parts": [],
                                "result": {"value": None, "status": "missing", "confidence": 0.0, "evidence": []},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    custom_concepts = heuristic_checklist_concepts(custom_cl)
    custom_concepts["meter_number"] = {"item_ids": ["item-x-serial"]}
    custom_rows = compute_handoff(custom_cl, [], [], concept_map=custom_concepts)
    custom_grid = next(r for r in custom_rows if r["team"] == "grid")
    assert "item-x-serial" in custom_grid["itemIds"]
