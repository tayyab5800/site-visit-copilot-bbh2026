import copy
import json
from pathlib import Path

from server.pipeline.resolve import _pick_example_photos, resolve_visit, run_visit_pipeline

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
REONIC = REPO_ROOT / "data" / "reonic"
CHECKLIST_PATH = REONIC / "checklist.example.en.json"
TRANSCRIPT1_PATH = REONIC / "transcript-1.json"


def _checklist() -> dict:
    return json.loads(CHECKLIST_PATH.read_text(encoding="utf-8"))


def _find_item(checklist: dict, title_needle: str, item_type: str | None = None) -> dict:
    needle = title_needle.lower()
    for block in checklist["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if item_type and item["type"] != item_type:
                    continue
                if needle in item.get("title", "").lower():
                    return item
    raise KeyError(f"Item not found: {title_needle!r} ({item_type})")


def _find_part_id(item: dict, needle: str) -> str:
    low = needle.lower()
    for part in item.get("parts", []):
        label = (part.get("text") or part.get("title") or "").lower()
        if low in label:
            return part["id"]
    raise KeyError(f"Part not found on {item['title']!r}: {needle!r}")


def _item_by_id(result: dict, item_id: str) -> dict:
    for block in result["checklist"]["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if item["id"] == item_id:
                    return item
    raise KeyError(item_id)


def test_flags_old_meter_cabinet_and_asbestos_only_when_present() -> None:
    checklist = _checklist()
    cab_photo_item = _find_item(checklist, "photos of the meter cabinet", "Image")
    cab_slot = _find_part_id(cab_photo_item, "open meter cabinet")
    roof_photo_item = _find_item(checklist, "photos of the roof surfaces", "Image")
    roof_exclude_slot = _find_part_id(roof_photo_item, "not to cover")
    tile_photo_item = _find_item(checklist, "photo of a roof tile", "Image")
    tile_slot = _find_part_id(tile_photo_item, "roof tile")

    cab_radio = _find_item(checklist, "meter cabinet replacement", "Radio")
    cab_yes = _find_part_id(cab_radio, "yes")
    cab_no = _find_part_id(cab_radio, "no")

    # Case 1: Present -> both flagged as risk
    risky_photos = [
        {
            "file": "old_cab.jpeg",
            "shows": "Old open meter cabinet on wooden board with four screw-in fuses.",
            "quality": "ok",
            "slots": [cab_slot],
            "facts": [
                "Very old meter installation on a wooden backplate",
                "Four ceramic Diazed screw-in fuses",
                "Complete replacement of meter cabinet required",
            ],
        },
        {
            "file": "asbestos.jpeg",
            "shows": "Weathered corrugated fibre cement shed roof covered in moss.",
            "quality": "ok",
            "slots": [roof_exclude_slot],
            "facts": ["Corrugated fibre cement roofing (high probability of asbestos / Welleternit)"],
        },
    ]
    res_risky = resolve_visit(checklist, risky_photos, [], visit_id="risk-case")
    risk_texts = [f["text"].lower() for f in res_risky["flags"] if f["level"] == "risk"]
    assert any("meter cabinet" in t for t in risk_texts)
    assert any("asbestos" in t for t in risk_texts)

    cab_item = _item_by_id(res_risky, cab_radio["id"])
    assert cab_item["result"]["value"] == cab_yes
    assert cab_item["result"]["status"] == "filled"

    # Case 2: Clean modern cabinet + clean concrete roof -> neither flagged
    clean_photos = [
        {
            "file": "modern_cab.jpeg",
            "shows": "Modern white open meter cabinet with digital meter and spare DIN rail.",
            "quality": "ok",
            "slots": [cab_slot],
            "facts": ["Modern meter cabinet with spare meter bay and spare DIN rail", "Replacement not needed"],
        },
        {
            "file": "clean_tiles.jpeg",
            "shows": "Concrete interlocking Frankfurt pan tiles in good condition.",
            "quality": "ok",
            "slots": [tile_slot],
            "facts": ["Interlocking concrete roof tiles (Frankfurter Pfanne profile)"],
        },
    ]
    res_clean = resolve_visit(checklist, clean_photos, [], visit_id="clean-case")
    clean_risk_texts = [f["text"].lower() for f in res_clean["flags"] if f["level"] == "risk"]
    assert not any("meter cabinet" in t for t in clean_risk_texts)
    assert not any("asbestos" in t for t in clean_risk_texts)

    cab_clean = _item_by_id(res_clean, cab_radio["id"])
    assert cab_clean["result"]["value"] == cab_no


def test_excluded_asbestos_roof_does_not_overwrite_covered_roof_tile_type() -> None:
    checklist = _checklist()
    roof_photo_item = _find_item(checklist, "photos of the roof surfaces", "Image")
    roof_cover_slot = _find_part_id(roof_photo_item, "surfaces to cover")
    roof_exclude_slot = _find_part_id(roof_photo_item, "not to cover")
    tile_radio = _find_item(checklist, "tile type", "Radio")
    frankfurt_id = _find_part_id(tile_radio, "frankfurt")

    photos = [
        {
            "file": "main_roof.jpeg",
            "shows": "Main pitched roof with dark interlocking pan tiles and tree shading.",
            "quality": "ok",
            "slots": [roof_cover_slot],
            "facts": ["Pitched gable roof with dark interlocking tiles", "Large tree causing shading"],
        },
        {
            "file": "shed_asbestos.jpeg",
            "shows": "Weathered corrugated fibre cement shed roof covered in moss.",
            "quality": "ok",
            "slots": [roof_exclude_slot],
            "facts": ["Corrugated fibre cement roofing (high probability of asbestos / Welleternit)"],
        },
    ]
    transcript_facts = [
        {
            "item_id": tile_radio["id"],
            "item_type": "Radio",
            "proposed_part_ids": [frankfurt_id],
            "proposed_text": None,
            "fact": "Roof tiles are concrete Frankfurt pan tiles.",
            "speaker_role": "consultant",
            "confidence": 0.95,
            "evidence": [{"kind": "transcript", "segment": 10, "time": 100.0, "quote": "Frankfurt pan tiles"}],
        }
    ]

    res = resolve_visit(checklist, photos, transcript_facts, visit_id="no-false-tile-conflict")
    tile_res = _item_by_id(res, tile_radio["id"])["result"]
    assert tile_res["value"] == frankfurt_id
    assert tile_res["status"] == "filled"
    assert any(f["level"] == "risk" and "asbestos" in f["text"].lower() for f in res["flags"])


def test_photo_vs_transcript_conflict_and_hot_water_disagreement() -> None:
    checklist = _checklist()
    heating_item = _find_item(checklist, "photos of the current heating system", "Image")
    heating_slot = _find_part_id(heating_item, "current heating system")
    st_photo_item = _find_item(checklist, "photos of the solar thermal system", "Image")
    st_slot = _find_part_id(st_photo_item, "solar thermal")

    hw_item = _find_item(checklist, "how is hot water supplied", "Checkbox")
    hw_tank = _find_part_id(hw_item, "tank")
    hw_inst = _find_part_id(hw_item, "instantaneous")

    st_radio = _find_item(checklist, "is there a solar thermal system", "Radio")
    st_yes = _find_part_id(st_radio, "yes")
    st_no = _find_part_id(st_radio, "no")

    photos = [
        {
            "file": "boiler_tank.jpeg",
            "shows": "Gas boiler with floor-standing hot water storage cylinder.",
            "quality": "ok",
            "slots": [heating_slot],
            "facts": ["Wall-mounted gas boiler", "Floor-standing hot water storage cylinder"],
        },
        {
            "file": "solar_therm.jpeg",
            "shows": "Two flat-plate solar thermal collectors on roof.",
            "quality": "ok",
            "slots": [st_slot],
            "facts": ["Existing solar thermal collectors with copper pipes"],
        },
    ]
    transcript_facts = [
        {
            "item_id": hw_item["id"],
            "item_type": "Checkbox",
            "proposed_part_ids": [hw_inst],
            "proposed_text": None,
            "fact": "Homeowner says hot water is only from a small under-sink instantaneous heater.",
            "speaker_role": "homeowner",
            "confidence": 0.8,
            "evidence": [{"kind": "transcript", "segment": 14, "time": 75.0, "quote": "small heater under the sink"}],
        },
        {
            "item_id": st_radio["id"],
            "item_type": "Radio",
            "proposed_part_ids": [st_no],
            "proposed_text": None,
            "fact": "Homeowner says there is no solar thermal on the roof.",
            "speaker_role": "homeowner",
            "confidence": 0.85,
            "evidence": [{"kind": "transcript", "segment": 20, "time": 110.0, "quote": "no solar thermal"}],
        },
    ]

    res = resolve_visit(checklist, photos, transcript_facts, visit_id="conflict-case")

    hw_res = _item_by_id(res, hw_item["id"])["result"]
    assert hw_res["status"] == "conflict"
    assert hw_tank in hw_res["value"]

    st_res = _item_by_id(res, st_radio["id"])["result"]
    assert st_res["status"] == "conflict"
    assert st_res["value"] == st_yes

    conflict_flags = [f for f in res["flags"] if f["level"] == "conflict"]
    assert len(conflict_flags) == 2


def test_conditional_action_hides_untriggered_block_from_missing_and_risk_flags() -> None:
    checklist = copy.deepcopy(_checklist())
    gate_item = _find_item(checklist, "desired system size", "Radio")
    gate_part = gate_item["parts"][0]["id"]

    # Hide Heat pump block and PV meter/building segments unless gate_part is selected
    hide_cond = {
        "action": "show",
        "condition": {
            "type": "partFilled",
            "filled": True,
            "itemId": gate_item["id"],
            "partId": gate_part,
        },
    }
    checklist["blocks"][1]["conditionalAction"] = hide_cond
    checklist["blocks"][0]["segments"][1]["conditionalAction"] = hide_cond  # Building & scaffolding
    checklist["blocks"][0]["segments"][3]["conditionalAction"] = hide_cond  # Meter cabinet

    # Populate risky user overrides inside hidden items (rules 1, 6, 7, 9, 10)
    cab_radio = _find_item(checklist, "meter cabinet replacement", "Radio")
    dist_radio = _find_item(checklist, "neighbouring buildings", "Radio")
    hw_item = _find_item(checklist, "how is hot water supplied", "Checkbox")
    heritage_radio = _find_item(checklist, "heritage protection", "Radio")
    scaff_radio = _find_item(checklist, "can scaffolding be put up", "Radio")

    overrides = {
        cab_radio["id"]: {"value": _find_part_id(cab_radio, "yes"), "status": "filled", "confidence": 1.0, "evidence": []},
        dist_radio["id"]: {"value": _find_part_id(dist_radio, "< 5"), "status": "filled", "confidence": 1.0, "evidence": []},
        hw_item["id"]: {"value": [_find_part_id(hw_item, "instantaneous")], "status": "filled", "confidence": 1.0, "evidence": []},
        heritage_radio["id"]: {"value": _find_part_id(heritage_radio, "yes"), "status": "filled", "confidence": 1.0, "evidence": []},
        scaff_radio["id"]: {"value": _find_part_id(scaff_radio, "no"), "status": "filled", "confidence": 1.0, "evidence": []},
    }

    res = resolve_visit(checklist, [], [], visit_id="cond-case", overrides=overrides)
    hp_item_ids = {
        it["id"]
        for s in checklist["blocks"][1]["segments"]
        for it in s["items"]
    }
    for fl in res["flags"]:
        if fl["level"] == "missing":
            assert not (set(fl["itemIds"]) & hp_item_ids)
    # None of the hidden-item risk flags (rules 1, 6, 7, 9, 10) should fire
    assert [fl for fl in res["flags"] if fl["level"] == "risk"] == []


def test_end_to_end_cached_pipeline_on_transcript1_and_risk_photos() -> None:
    checklist = _checklist()
    transcript = json.loads(TRANSCRIPT1_PATH.read_text(encoding="utf-8"))
    photo_files = _pick_example_photos(REONIC)
    assert len(photo_files) >= 5

    res = run_visit_pipeline(
        checklist,
        photo_files,
        transcript,
        visit_id="e2e-t10",
        use_cache=True,
    )

    assert set(res.keys()) == {"visitId", "checklist", "photos", "flags"}
    assert len(res["photos"]) == len(photo_files)

    fillable = 0
    for b in res["checklist"]["blocks"]:
        for s in b["segments"]:
            for it in s["items"]:
                if it["type"] in ("Title", "Description", "Signature"):
                    assert "result" not in it
                else:
                    fillable += 1
                    assert "result" in it
    assert fillable == 55

    # Timeline conflict from transcript-1 detected; tile type stays filled (no false conflict from excluded shed)
    timeline_item = _find_item(checklist, "when should the project be carried out", "Radio")
    tile_item = _find_item(checklist, "tile type", "Radio")
    assert _item_by_id(res, timeline_item["id"])["result"]["status"] == "conflict"
    assert _item_by_id(res, tile_item["id"])["result"]["status"] == "filled"

    risk_texts = [f["text"].lower() for f in res["flags"] if f["level"] == "risk"]
    assert any("meter cabinet" in t for t in risk_texts)
    assert any("asbestos" in t for t in risk_texts)
    assert any("35 a" in t or "main fuse" in t for t in risk_texts)
    assert any("shading" in t or "tree" in t or "dormer" in t for t in risk_texts)
    assert any(f["level"] == "conflict" for f in res["flags"])
    assert any("glare" in f["text"].lower() for f in res["flags"])
