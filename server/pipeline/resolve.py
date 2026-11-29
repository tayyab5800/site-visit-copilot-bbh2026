import argparse
import copy
import json
import logging
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from server.pipeline.concepts import (
    heuristic_checklist_concepts,
    load_cached_concepts,
    map_checklist_concepts,
)
from server.pipeline.handoff import compute_handoff
from server.pipeline.photos import (
    DEFAULT_MODEL,
    REPO_ROOT,
    to_photo_info,
    triage_photos,
)
from server.pipeline.rules import (
    _ASBESTOS_RE,
    _EXISTING_PV_RE,
    _EXISTING_SOLAR_THERMAL_RE,
    _HERITAGE_RE,
    _NEIGHBOUR_CLOSE_RE,
    _OLD_CABINET_RE,
    _SCAFFOLDING_BLOCKED_RE,
    evaluate_domain_rules,
)
from server.pipeline.transcript import extract_checklist_questions, extract_transcript_facts

logger = logging.getLogger("pipeline.resolve")

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}
MAX_SINGLE_SOURCE_CONFIDENCE = 0.9
MAX_AGREED_CONFIDENCE = 0.97


def _cap_single(value: float) -> float:
    return round(max(0.0, min(MAX_SINGLE_SOURCE_CONFIDENCE, float(value))), 2)


def _cap_agreed(a: float, b: float, boost: float = 0.05) -> float:
    base = max(_cap_single(a), _cap_single(b))
    return round(min(MAX_AGREED_CONFIDENCE, base + boost), 2)


_MODERN_CABINET_RE = re.compile(
    r"\b(modern\s+[^\n]{0,20}(?:meter\s+cabinet|din[-\s]?rail)|spare\s+(?:meter\s+bay|din[-\s]?rail|space)|"
    r"replacement\s+not\s+needed)\b",
    re.IGNORECASE,
)
_GOOD_SCAFFOLDING_RE = re.compile(
    r"\b(flat\s+paved|paved\s+(?:walkway|path)|clear\s+access|scaffolding\s+area\s+good|level\s+lawn)\b",
    re.IGNORECASE,
)


def _first_valid_part(item: dict[str, Any], candidate_part_ids: list[str]) -> str | None:
    valid = {p["id"] for p in item.get("parts", [])}
    for pid in candidate_part_ids:
        if pid in valid:
            return pid
    return None


def _photo_text(photo: dict[str, Any]) -> str:
    return " ; ".join([photo.get("shows", ""), *photo.get("facts", [])])


def _photos_for_slots(photo_results: list[dict[str, Any]], slot_ids: set[str]) -> list[dict[str, Any]]:
    if not slot_ids:
        return []
    return [p for p in photo_results if any(s in slot_ids for s in p.get("slots", []))]


def _infer_photo_candidate(
    item: dict[str, Any],
    photo_results: list[dict[str, Any]],
    concepts: dict[str, Any],
) -> dict[str, Any] | None:
    """Derive a structured photo-based candidate value using concept_map IDs instead of English titles."""
    iid = item["id"]
    itype = item.get("type")
    slots = concepts.get("photo_slots") or {}

    # 1. Roof tile type (Radio)
    tile_c = concepts.get("tile_type") or {}
    if itype == "Radio" and iid in tile_c.get("item_ids", []):
        tile_slots = set(slots.get("roof_tile", []))
        cover_slots = set(slots.get("roof_cover", []))
        exclude_slots = set(slots.get("roof_exclude", []))
        roof_slots = tile_slots | cover_slots | exclude_slots
        roof_photos = _photos_for_slots(photo_results, roof_slots) or [
            p for p in photo_results if "tile" in _photo_text(p).lower() or "roof" in _photo_text(p).lower()
        ]
        # Prefer close-up tile photos > covered roof photos; avoid excluded-only roof photos
        # (e.g. an asbestos annex marked 'not to cover') when covered roof photos are present.
        ok_roof_photos = [p for p in roof_photos if p.get("quality") == "ok"]
        primary_roof_photos = [
            p for p in ok_roof_photos if any(s in tile_slots or s in cover_slots for s in p.get("slots", []))
        ]
        candidates = primary_roof_photos if primary_roof_photos else ok_roof_photos
        ordered = sorted(
            candidates,
            key=lambda p: 0 if any(s in tile_slots for s in p.get("slots", [])) else 1,
        )
        for p in ordered:
            blob = _photo_text(p).lower()
            pid: str | None = None
            if "beaver" in blob or "biberschwanz" in blob:
                pid = _first_valid_part(item, tile_c.get("beaver_tail_part_ids", []))
            elif "frankfurt" in blob or "frankfurter" in blob:
                pid = _first_valid_part(item, tile_c.get("frankfurt_pan_part_ids", []))
            elif "flat tile" in blob or "flachziegel" in blob:
                pid = _first_valid_part(item, tile_c.get("flat_tile_part_ids", []))
            elif "pantile" in blob or "hollow pan" in blob:
                pid = _first_valid_part(item, tile_c.get("pantile_part_ids", []))
            elif _ASBESTOS_RE.search(blob) or "flat gravel" in blob or "flat roof" in blob:
                pid = _first_valid_part(item, tile_c.get("other_part_ids", []))
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.9,
                    "evidence": [{"kind": "photo", "file": p["file"]}],
                    "summary": p.get("shows", ""),
                }

    # 2. Meter cabinet replacement (Radio)
    cab_c = concepts.get("meter_cabinet_replacement") or {}
    if itype == "Radio" and iid in cab_c.get("item_ids", []):
        cab_slots = set(slots.get("meter_cabinet", []))
        cab_photos = [p for p in _photos_for_slots(photo_results, cab_slots) if p.get("quality") == "ok"]
        for p in cab_photos:
            blob = _photo_text(p)
            if _OLD_CABINET_RE.search(blob):
                pid = _first_valid_part(item, cab_c.get("yes_part_ids", []))
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.92,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows old meter cabinet requiring replacement.",
                    }
        for p in cab_photos:
            blob = _photo_text(p)
            if _MODERN_CABINET_RE.search(blob):
                pid = _first_valid_part(item, cab_c.get("no_part_ids", []))
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.88,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows modern meter cabinet with spare space.",
                    }

    # 3. Scaffolding feasibility (Radio)
    scaff_c = concepts.get("scaffolding") or {}
    if itype == "Radio" and iid in scaff_c.get("item_ids", []):
        scaff_slots = set(slots.get("scaffolding", []))
        scaff_photos = [p for p in _photos_for_slots(photo_results, scaff_slots) if p.get("quality") == "ok"]
        for p in scaff_photos:
            blob = _photo_text(p)
            if _SCAFFOLDING_BLOCKED_RE.search(blob):
                pid = _first_valid_part(item, scaff_c.get("no_part_ids", []))
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.85,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows scaffolding obstacle along the facade.",
                    }
        for p in scaff_photos:
            blob = _photo_text(p)
            if _GOOD_SCAFFOLDING_RE.search(blob):
                pid = _first_valid_part(item, scaff_c.get("yes_part_ids", []))
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.85,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows clear ground along the facade for scaffolding.",
                    }

    # 4. Existing solar thermal system (Radio)
    st_c = concepts.get("solar_thermal") or {}
    if itype == "Radio" and iid in st_c.get("item_ids", []):
        st_slots = set(slots.get("solar_thermal", []))
        st_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok"
            and (any(s in st_slots for s in p.get("slots", [])) or _EXISTING_SOLAR_THERMAL_RE.search(_photo_text(p)))
        ]
        if st_photos:
            pid = _first_valid_part(item, st_c.get("yes_part_ids", []))
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.92,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in st_photos],
                    "summary": "Photo shows existing solar thermal collectors on the roof.",
                }

    # 5. Existing PV system (Radio)
    pv_c = concepts.get("existing_pv") or {}
    if itype == "Radio" and iid in pv_c.get("item_ids", []):
        pv_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok" and _EXISTING_PV_RE.search(_photo_text(p))
        ]
        if pv_photos:
            pid = _first_valid_part(item, pv_c.get("yes_part_ids", []))
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.9,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in pv_photos],
                    "summary": "Photo shows existing PV panels mounted on the roof.",
                }

    # 6. Heritage / listed building (Radio) — strong visual cue only (Fachwerkhaus)
    her_c = concepts.get("heritage") or {}
    if itype == "Radio" and iid in her_c.get("item_ids", []):
        heritage_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok" and _HERITAGE_RE.search(_photo_text(p))
        ]
        if heritage_photos:
            pid = _first_valid_part(item, her_c.get("yes_part_ids", []))
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.72,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in heritage_photos],
                    "summary": "Photo shows half-timbered historic building likely under heritage protection.",
                }

    # 7. Distance to neighbouring buildings (Radio) — flag obvious <5m narrow alley
    nd_c = concepts.get("neighbour_distance") or {}
    if itype == "Radio" and iid in nd_c.get("item_ids", []):
        out_slots = set(slots.get("hp_outdoor", []))
        close_photos = [
            p
            for p in _photos_for_slots(photo_results, out_slots)
            if p.get("quality") == "ok" and _NEIGHBOUR_CLOSE_RE.search(_photo_text(p))
        ]
        if close_photos:
            pid = _first_valid_part(item, nd_c.get("under_5m_part_ids", [])) or _first_valid_part(
                item, nd_c.get("close_risk_part_ids", [])
            )
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.85,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in close_photos],
                    "summary": "Photo shows very narrow passage (< 5 m) to neighbouring building.",
                }

    # 8. Hot water supply (Checkbox / Radio)
    hw_c = concepts.get("hot_water") or {}
    if itype in ("Checkbox", "Radio") and iid in hw_c.get("item_ids", []):
        found_parts: list[str] = []
        ev: list[dict[str, Any]] = []
        for p in photo_results:
            if p.get("quality") != "ok":
                continue
            blob = _photo_text(p).lower()
            has_tank = (
                any(k in blob for k in ("hot water storage", "storage cylinder", "hot water tank"))
                and "no hot water tank" not in blob
                and "without a hot water tank" not in blob
            )
            has_inst = any(k in blob for k in ("instantaneous", "durchlauferhitzer", "kleinspeicher", "under-sink"))
            if has_tank:
                pid = _first_valid_part(item, hw_c.get("tank_part_ids", []))
                if pid and pid not in found_parts:
                    found_parts.append(pid)
                ev.append({"kind": "photo", "file": p["file"]})
            if has_inst:
                pid = _first_valid_part(item, hw_c.get("instantaneous_part_ids", []))
                if pid and pid not in found_parts:
                    found_parts.append(pid)
                if {"kind": "photo", "file": p["file"]} not in ev:
                    ev.append({"kind": "photo", "file": p["file"]})
        if found_parts:
            return {
                "part_ids": found_parts,
                "confidence": 0.88,
                "evidence": ev,
                "summary": "Observed hot water equipment directly in site-visit photo(s).",
            }

    return None


def _dedupe_evidence(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for ev in items:
        if ev.get("kind") == "photo":
            key: tuple[Any, ...] = ("photo", ev.get("file"))
        else:
            key = ("transcript", ev.get("segment"), ev.get("quote"))
        if key not in seen:
            seen.add(key)
            out.append(ev)
    return out


def _resolve_photo_quality_checkbox(
    item: dict[str, Any],
    photo_results: list[dict[str, Any]],
    pq_concept: dict[str, Any],
) -> dict[str, Any]:
    if not photo_results:
        return {"value": [], "status": "missing", "confidence": 0.0, "evidence": []}

    qualities = {p.get("quality", "ok") for p in photo_results}
    checked: list[str] = []
    bad_photos = [p for p in photo_results if p.get("quality") != "ok"]

    no_glare = set(pq_concept.get("no_glare_part_ids", []))
    good_bright = set(pq_concept.get("good_brightness_part_ids", []))
    no_finger = set(pq_concept.get("no_finger_part_ids", []))
    multi_angles = set(pq_concept.get("multiple_angles_part_ids", []))

    for part in item.get("parts", []):
        pid = part["id"]
        if pid in no_glare:
            if "glare" not in qualities:
                checked.append(pid)
        elif pid in good_bright:
            if "dark" not in qualities:
                checked.append(pid)
        elif pid in no_finger:
            if "finger" not in qualities:
                checked.append(pid)
        elif pid in multi_angles:
            if not bad_photos and len(photo_results) >= 4:
                checked.append(pid)

    if bad_photos:
        desc = ", ".join(f"{p['file']} ({p['quality']})" for p in bad_photos)
        return {
            "value": checked,
            "status": "needs_human",
            "confidence": 0.85,
            "evidence": [{"kind": "photo", "file": p["file"]} for p in bad_photos],
            "note": f"Photo quality check flagged: {desc}.",
        }
    return {
        "value": checked,
        "status": "filled",
        "confidence": 0.85,
        "evidence": [{"kind": "photo", "file": p["file"]} for p in photo_results[:3]],
    }


def _resolve_image_item(
    item: dict[str, Any],
    photo_results: list[dict[str, Any]],
) -> dict[str, Any]:
    value: dict[str, list[str]] = {}
    matched_photos: list[dict[str, Any]] = []
    seen_files: set[str] = set()

    for part in item.get("parts", []):
        pid = part["id"]
        files: list[str] = []
        for p in photo_results:
            if pid in p.get("slots", []):
                files.append(p["file"])
                if p["file"] not in seen_files:
                    seen_files.add(p["file"])
                    matched_photos.append(p)
        value[pid] = files

    if not matched_photos:
        return {
            "value": value,
            "status": "missing",
            "confidence": 0.0,
            "evidence": [],
            "note": f"No photo matched '{item.get('title', 'photo slot')}'.",
        }

    evidence = [{"kind": "photo", "file": p["file"]} for p in matched_photos]
    bad = [p for p in matched_photos if p.get("quality") != "ok"]
    missing_req_parts = [
        p.get("title", p["id"])
        for p in item.get("parts", [])
        if p.get("required") and not value.get(p["id"])
    ]

    if bad:
        desc = ", ".join(f"{p['file']} ({p['quality']})" for p in bad)
        return {
            "value": value,
            "status": "needs_human",
            "confidence": 0.45,
            "evidence": evidence,
            "note": f"Attached photo has quality issue: {desc}; retake recommended.",
        }
    if missing_req_parts:
        return {
            "value": value,
            "status": "needs_human",
            "confidence": 0.7,
            "evidence": evidence,
            "note": f"Missing required photo slot(s): {', '.join(missing_req_parts)}.",
        }
    return {
        "value": value,
        "status": "filled",
        "confidence": MAX_SINGLE_SOURCE_CONFIDENCE,
        "evidence": evidence,
    }


def _resolve_radio_item(
    item: dict[str, Any],
    t_facts: list[dict[str, Any]],
    p_cand: dict[str, Any] | None,
) -> dict[str, Any]:
    part_text = {p["id"]: p.get("text", p["id"]) for p in item.get("parts", [])}
    valid_t = [f for f in t_facts if f.get("proposed_part_ids") and f["proposed_part_ids"][0] in part_text]

    t_pid: str | None = None
    t_conf = 0.0
    t_ev: list[dict[str, Any]] = []
    t_conflict = False
    t_note: str | None = None

    if valid_t:
        distinct_pids = list(dict.fromkeys(f["proposed_part_ids"][0] for f in valid_t))
        t_ev = _dedupe_evidence([ev for f in valid_t for ev in f.get("evidence", [])])

        if len(distinct_pids) == 1:
            t_pid = distinct_pids[0]
            t_conf = max(float(f.get("confidence", 0.8)) for f in valid_t)
            notes = [f["note"] for f in valid_t if f.get("note")]
            t_note = notes[0] if notes else None
        else:
            consultant_facts = [f for f in valid_t if f.get("speaker_role") == "consultant"]
            homeowner_facts = [f for f in valid_t if f.get("speaker_role") == "homeowner"]
            consultant_pids = list(dict.fromkeys(f["proposed_part_ids"][0] for f in consultant_facts))
            if len(consultant_pids) == 1 and homeowner_facts and len(distinct_pids) == 2:
                t_pid = consultant_pids[0]
                t_conf = max(float(f.get("confidence", 0.85)) for f in consultant_facts)
                homeowner_label = part_text[homeowner_facts[0]["proposed_part_ids"][0]]
                t_note = (
                    f"Homeowner guessed '{homeowner_label}', corrected by consultant to "
                    f"'{part_text[t_pid]}'."
                )
            else:
                latest = max(
                    valid_t,
                    key=lambda f: max((ev.get("segment", -1) for ev in f.get("evidence", [])), default=-1),
                )
                t_pid = latest["proposed_part_ids"][0]
                t_conf = min(0.6, max(float(f.get("confidence", 0.6)) for f in valid_t))
                t_conflict = True
                labels = " vs. ".join(f"'{part_text[p]}'" for p in distinct_pids)
                t_note = f"Conflicting statements in transcript ({labels}); confirm final choice."

    p_pid = p_cand["part_ids"][0] if p_cand and p_cand["part_ids"] else None

    if p_pid and t_pid:
        combined_ev = _dedupe_evidence(p_cand["evidence"] + t_ev)
        if p_pid == t_pid and not t_conflict:
            res: dict[str, Any] = {
                "value": p_pid,
                "status": "filled",
                "confidence": _cap_agreed(p_cand["confidence"], t_conf),
                "evidence": combined_ev,
            }
            if t_note:
                res["note"] = t_note
            return res
        if p_pid != t_pid:
            return {
                "value": p_pid,
                "status": "conflict",
                "confidence": 0.6,
                "evidence": combined_ev,
                "note": (
                    f"Photo suggests '{part_text[p_pid]}', while transcript states "
                    f"'{part_text[t_pid]}'. Photo kept tentatively; verify."
                ),
            }
        return {
            "value": p_pid,
            "status": "conflict",
            "confidence": 0.6,
            "evidence": combined_ev,
            "note": t_note or "Conflicting statements in transcript.",
        }

    if p_pid:
        return {
            "value": p_pid,
            "status": "filled",
            "confidence": _cap_single(p_cand["confidence"]),
            "evidence": p_cand["evidence"],
        }

    if t_pid:
        res = {
            "value": t_pid,
            "status": "conflict" if t_conflict else "filled",
            "confidence": _cap_single(t_conf),
            "evidence": t_ev,
        }
        if t_note:
            res["note"] = t_note
        return res

    return {"value": None, "status": "missing", "confidence": 0.0, "evidence": []}


def _resolve_checkbox_item(
    item: dict[str, Any],
    t_facts: list[dict[str, Any]],
    p_cand: dict[str, Any] | None,
    photo_results: list[dict[str, Any]],
    concepts: dict[str, Any],
) -> dict[str, Any]:
    pq_c = concepts.get("photo_quality_check") or {}
    if item["id"] in pq_c.get("item_ids", []):
        return _resolve_photo_quality_checkbox(item, photo_results, pq_c)

    part_text = {p["id"]: p.get("text", p["id"]) for p in item.get("parts", [])}
    t_pids: list[str] = []
    t_ev: list[dict[str, Any]] = []
    t_conf = 0.0
    for f in t_facts:
        for pid in f.get("proposed_part_ids", []):
            if pid in part_text and pid not in t_pids:
                t_pids.append(pid)
        t_ev.extend(f.get("evidence", []))
        t_conf = max(t_conf, float(f.get("confidence", 0.8)))
    t_ev = _dedupe_evidence(t_ev)

    p_pids = [pid for pid in (p_cand["part_ids"] if p_cand else []) if pid in part_text]

    if p_pids and t_pids:
        combined_ev = _dedupe_evidence(p_cand["evidence"] + t_ev)
        unmentioned_by_transcript = [pid for pid in p_pids if pid not in t_pids]
        if unmentioned_by_transcript:
            merged = list(dict.fromkeys(p_pids + t_pids))
            photo_labels = ", ".join(part_text[pid] for pid in p_pids)
            spoken_labels = ", ".join(part_text[pid] for pid in t_pids)
            return {
                "value": merged,
                "status": "conflict",
                "confidence": 0.6,
                "evidence": combined_ev,
                "note": f"Photo shows {photo_labels}, but transcript only mentions {spoken_labels}. Confirm.",
            }
        return {
            "value": t_pids,
            "status": "filled",
            "confidence": _cap_agreed(p_cand["confidence"], t_conf, boost=0.05),
            "evidence": combined_ev,
        }

    if p_pids:
        return {
            "value": p_pids,
            "status": "filled",
            "confidence": _cap_single(p_cand["confidence"]),
            "evidence": p_cand["evidence"],
        }

    if t_pids:
        return {
            "value": t_pids,
            "status": "filled",
            "confidence": _cap_single(t_conf),
            "evidence": t_ev,
        }

    return {"value": [], "status": "missing", "confidence": 0.0, "evidence": []}


def _resolve_freetext_item(
    t_facts: list[dict[str, Any]],
) -> dict[str, Any]:
    texts: list[str] = []
    ev: list[dict[str, Any]] = []
    conf = 0.0
    for f in t_facts:
        txt = (f.get("proposed_text") or f.get("fact") or "").strip()
        if txt and txt not in texts:
            texts.append(txt)
        ev.extend(f.get("evidence", []))
        conf = max(conf, float(f.get("confidence", 0.8)))

    if not texts:
        return {"value": None, "status": "missing", "confidence": 0.0, "evidence": []}

    return {
        "value": "; ".join(texts),
        "status": "filled",
        "confidence": _cap_single(conf),
        "evidence": _dedupe_evidence(ev),
    }


def _part_is_filled(item_result: dict[str, Any] | None, part_id: str) -> bool:
    if not item_result:
        return False
    val = item_result.get("value")
    if isinstance(val, str):
        return val == part_id
    if isinstance(val, list):
        return part_id in val
    if isinstance(val, dict):
        return bool(val.get(part_id))
    return False


def _is_hidden_by_condition(
    conditional_action: dict[str, Any] | None,
    results_by_item: dict[str, dict[str, Any]],
    hidden_items: set[str],
) -> bool:
    if not conditional_action:
        return False
    cond = conditional_action.get("condition") or {}
    if cond.get("type") != "partFilled":
        return False
    target_item_id = cond.get("itemId")
    target_part_id = cond.get("partId")
    if not target_item_id or not target_part_id:
        return False
    actual_filled = (
        False
        if target_item_id in hidden_items
        else _part_is_filled(results_by_item.get(target_item_id), target_part_id)
    )
    holds = actual_filled == bool(cond.get("filled"))
    action = conditional_action.get("action")
    if action == "show":
        return not holds
    if action == "hide":
        return holds
    return False


def compute_hidden_item_ids(checklist: dict[str, Any]) -> set[str]:
    """Evaluate Reonic conditionalAction rules across blocks, segments, and items."""
    results_by_item: dict[str, dict[str, Any]] = {}
    hidden: set[str] = set()
    for block in checklist.get("blocks", []):
        block_hidden = _is_hidden_by_condition(block.get("conditionalAction"), results_by_item, hidden)
        for seg in block.get("segments", []):
            seg_hidden = block_hidden or _is_hidden_by_condition(
                seg.get("conditionalAction"), results_by_item, hidden
            )
            for item in seg.get("items", []):
                item_hidden = seg_hidden or _is_hidden_by_condition(
                    item.get("conditionalAction"), results_by_item, hidden
                )
                if item_hidden:
                    hidden.add(item["id"])
                elif "result" in item:
                    results_by_item[item["id"]] = item["result"]
    return hidden


def _resolve_concepts(checklist: dict[str, Any], concept_map: dict[str, Any] | None) -> dict[str, Any]:
    if concept_map is not None:
        return concept_map
    cached = load_cached_concepts(checklist)
    if cached is not None:
        return cached
    # Use the cached Gemini mapper for real checklists (and fall back offline); skip LLM for tiny test stubs.
    if len(extract_checklist_questions(checklist)) >= 6:
        return map_checklist_concepts(checklist, use_cache=True, fallback_on_error=True)
    return heuristic_checklist_concepts(checklist)


def _signature_result(item: dict[str, Any]) -> dict[str, Any]:
    """The copilot never captures signatures, so a signature item always waits for a person."""
    signer = "homeowner" if item.get("signingPersonType") == "Customer" else "consultant"
    return {
        "value": None,
        "status": "needs_human",
        "confidence": 0.0,
        "evidence": [],
        "note": f"Not signed yet: the {signer} signs in Reonic's app before the visit is closed.",
    }


def resolve_visit(
    checklist_template: dict[str, Any],
    photo_results: list[dict[str, Any]],
    transcript_facts: list[dict[str, Any]],
    *,
    visit_id: str | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    concept_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge photo triage + transcript facts into a BRIEF.md VisitResult and evaluate domain flags."""
    checklist = copy.deepcopy(checklist_template)
    concepts = _resolve_concepts(checklist, concept_map)
    user_overrides = overrides or {}

    facts_by_item: dict[str, list[dict[str, Any]]] = {}
    for fact in transcript_facts:
        iid = fact.get("item_id")
        if iid:
            facts_by_item.setdefault(iid, []).append(fact)

    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                itype = item.get("type")
                if itype == "Signature":
                    item["result"] = _signature_result(item)
                    continue
                if itype not in FILLABLE_TYPES:
                    item.pop("result", None)
                    continue

                iid = item["id"]
                if iid in user_overrides:
                    item["result"] = copy.deepcopy(user_overrides[iid])
                    continue

                if itype == "Image":
                    item["result"] = _resolve_image_item(item, photo_results)
                elif itype == "Radio":
                    p_cand = _infer_photo_candidate(item, photo_results, concepts)
                    item["result"] = _resolve_radio_item(item, facts_by_item.get(iid, []), p_cand)
                elif itype == "Checkbox":
                    p_cand = _infer_photo_candidate(item, photo_results, concepts)
                    item["result"] = _resolve_checkbox_item(
                        item, facts_by_item.get(iid, []), p_cand, photo_results, concepts
                    )
                elif itype == "Freetext":
                    item["result"] = _resolve_freetext_item(facts_by_item.get(iid, []))

    hidden_ids = compute_hidden_item_ids(checklist)
    flags = evaluate_domain_rules(
        checklist,
        photo_results,
        transcript_facts,
        hidden_item_ids=hidden_ids,
        concept_map=concepts,
    )
    handoff = compute_handoff(
        checklist,
        photo_results,
        flags,
        concept_map=concepts,
        hidden_item_ids=hidden_ids,
    )

    return {
        "visitId": visit_id or str(uuid4()),
        "checklist": checklist,
        "photos": [to_photo_info(p) for p in photo_results],
        "flags": flags,
        "handoff": handoff,
    }


def run_visit_pipeline(
    checklist_template: dict[str, Any],
    photo_paths: list[Path],
    transcript: dict[str, Any] | list[dict[str, Any]] | None = None,
    *,
    visit_id: str | None = None,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """End-to-end pipeline: cached concept map → photo triage → transcript facts → resolve + domain flags."""
    concept_map = map_checklist_concepts(
        checklist_template,
        model=model,
        use_cache=use_cache,
        fallback_on_error=False,
    )
    photo_results = (
        triage_photos(photo_paths, checklist_template, model=model, use_cache=use_cache)
        if photo_paths
        else []
    )
    transcript_facts = (
        extract_transcript_facts(transcript, checklist_template, model=model, use_cache=use_cache)
        if transcript
        else []
    )
    return resolve_visit(
        checklist_template,
        photo_results,
        transcript_facts,
        visit_id=visit_id,
        overrides=overrides,
        concept_map=concept_map,
    )


def _pick_example_photos(reonic_dir: Path) -> list[Path]:
    """Select representative example photos at runtime from local photo_labels.json (no hardcoded filenames)."""
    labels_path = reonic_dir / "photo_labels.json"
    images_dir = reonic_dir / "images"
    if not labels_path.is_file():
        return sorted(images_dir.glob("*.jpeg"))[:7]

    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    picked: list[Path] = []
    seen: set[str] = set()

    def pick_first(predicate) -> None:
        for entry in labels:
            fname = entry.get("file", "")
            if fname in seen:
                continue
            if predicate(entry):
                path = images_dir / fname
                if path.is_file():
                    seen.add(fname)
                    picked.append(path)
                    return

    pick_first(lambda e: "old_meter_cabinet" in e.get("notes", "").lower())
    pick_first(lambda e: "asbestos" in e.get("notes", "").lower())
    pick_first(lambda e: "shading" in e.get("notes", "").lower() and e.get("quality") == "ok")
    pick_first(lambda e: "indoor_unit" in e.get("notes", "").lower())
    pick_first(lambda e: "outdoor_hp" in e.get("notes", "").lower())
    pick_first(lambda e: e.get("quality") == "glare")
    pick_first(lambda e: "3x35a" in e.get("notes", "").lower())
    return picked


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    reonic = REPO_ROOT / "data" / "reonic"
    parser = argparse.ArgumentParser(description="Run end-to-end visit resolution and domain rules.")
    parser.add_argument(
        "--checklist",
        type=Path,
        default=reonic / "checklist.example.en.json",
    )
    parser.add_argument(
        "--transcript",
        type=Path,
        default=reonic / "transcript-1.json",
    )
    parser.add_argument(
        "--photos",
        nargs="*",
        default=None,
        help="Photo filenames under data/reonic/images/ or full paths (default: picked at runtime from photo_labels.json)",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    checklist = json.loads(args.checklist.read_text(encoding="utf-8"))
    transcript = json.loads(args.transcript.read_text(encoding="utf-8")) if args.transcript else None
    photo_paths = (
        [Path(p) if Path(p).is_file() else reonic / "images" / p for p in args.photos]
        if args.photos is not None
        else _pick_example_photos(reonic)
    )

    result = run_visit_pipeline(
        checklist,
        photo_paths,
        transcript,
        visit_id="example-visit",
        model=args.model,
        use_cache=not args.no_cache,
    )

    counts: dict[str, int] = {}
    max_conf = 0.0
    for block in result["checklist"]["blocks"]:
        for seg in block["segments"]:
            for item in seg["items"]:
                if "result" in item:
                    st = item["result"]["status"]
                    counts[st] = counts.get(st, 0) + 1
                    max_conf = max(max_conf, float(item["result"].get("confidence", 0.0)))

    print(
        f"RESOLVE visitId={result['visitId']} photos={len(result['photos'])} "
        f"statuses={counts} flags={len(result['flags'])} max_confidence={max_conf:.2f}"
    )
    for fl in result["flags"]:
        ev_count = len(fl.get("evidence", []))
        print(f"  [{fl['level'].upper()}] {fl['text']} (items={len(fl['itemIds'])}, evidence={ev_count})")

    has_old_cabinet = any(
        fl["level"] == "risk" and "meter cabinet" in fl["text"].lower() for fl in result["flags"]
    )
    has_asbestos = any(
        fl["level"] == "risk" and "asbestos" in fl["text"].lower() for fl in result["flags"]
    )
    print(
        f"CHECK old_meter_cabinet_flagged={has_old_cabinet} asbestos_roof_flagged={has_asbestos} "
        f"max_confidence={max_conf:.2f}"
    )
    if args.photos is None:
        return 0 if (has_old_cabinet and has_asbestos and max_conf <= MAX_AGREED_CONFIDENCE) else 1
    return 0 if max_conf <= MAX_AGREED_CONFIDENCE else 1


if __name__ == "__main__":
    raise SystemExit(_main())
