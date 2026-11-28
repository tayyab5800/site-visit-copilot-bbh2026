import argparse
import copy
import json
import logging
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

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
from server.pipeline.transcript import extract_transcript_facts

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


def _part_id_by_text(item: dict[str, Any], *needles: str) -> str | None:
    for part in item.get("parts", []):
        text = part.get("text", "").lower()
        if any(n.lower() in text for n in needles):
            return part["id"]
    return None


def _exact_part_id(item: dict[str, Any], label: str) -> str | None:
    target = label.strip().lower()
    for part in item.get("parts", []):
        if part.get("text", "").strip().lower() == target:
            return part["id"]
    return None


def _photo_text(photo: dict[str, Any]) -> str:
    return " ; ".join([photo.get("shows", ""), *photo.get("facts", [])])


def _photos_for_slots(photo_results: list[dict[str, Any]], slot_ids: set[str]) -> list[dict[str, Any]]:
    return [p for p in photo_results if any(s in slot_ids for s in p.get("slots", []))]


def _infer_photo_candidate(
    item: dict[str, Any],
    photo_results: list[dict[str, Any]],
    all_image_slots_by_keyword: dict[str, set[str]],
) -> dict[str, Any] | None:
    """Derive a structured photo-based candidate value for photo-observable Radio/Checkbox items."""
    title = item.get("title", "").lower()
    itype = item.get("type")

    # 1. Roof tile type (Radio)
    if itype == "Radio" and "tile type" in title:
        roof_slots = all_image_slots_by_keyword.get("roof", set())
        roof_photos = _photos_for_slots(photo_results, roof_slots) or [
            p for p in photo_results if "tile" in _photo_text(p).lower() or "roof" in _photo_text(p).lower()
        ]
        # Prefer close-up tile photos > covered roof photos.
        # Do not fall through to excluded-only roof photos (e.g. an asbestos shed/annex
        # marked 'not to cover') when covered roof photos are present; rules.py still
        # evaluates asbestos risk across every uploaded photo.
        tile_slots = all_image_slots_by_keyword.get("roof_tile", set())
        cover_slots = all_image_slots_by_keyword.get("roof_cover", set())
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
                pid = _part_id_by_text(item, "beaver")
            elif "frankfurt" in blob or "frankfurter" in blob:
                pid = _part_id_by_text(item, "frankfurt")
            elif "flat tile" in blob or "flachziegel" in blob:
                pid = _part_id_by_text(item, "flat")
            elif "pantile" in blob or "hollow pan" in blob:
                pid = _part_id_by_text(item, "pantile", "hollow")
            elif _ASBESTOS_RE.search(blob) or "flat gravel" in blob or "flat roof" in blob:
                pid = _part_id_by_text(item, "other")
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.9,
                    "evidence": [{"kind": "photo", "file": p["file"]}],
                    "summary": p.get("shows", ""),
                }

    # 2. Meter cabinet replacement (Radio)
    if itype == "Radio" and "meter cabinet" in title and "replacement" in title:
        cab_slots = all_image_slots_by_keyword.get("meter_cabinet", set())
        cab_photos = [p for p in _photos_for_slots(photo_results, cab_slots) if p.get("quality") == "ok"]
        for p in cab_photos:
            blob = _photo_text(p)
            if _OLD_CABINET_RE.search(blob):
                pid = _exact_part_id(item, "yes")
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
                pid = _exact_part_id(item, "no")
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.88,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows modern meter cabinet with spare space.",
                    }

    # 3. Can scaffolding be put up? (Radio)
    if itype == "Radio" and "scaffolding" in title:
        scaff_slots = all_image_slots_by_keyword.get("scaffolding", set())
        scaff_photos = [p for p in _photos_for_slots(photo_results, scaff_slots) if p.get("quality") == "ok"]
        for p in scaff_photos:
            blob = _photo_text(p)
            if _SCAFFOLDING_BLOCKED_RE.search(blob):
                pid = _exact_part_id(item, "no")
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
                pid = _exact_part_id(item, "yes")
                if pid:
                    return {
                        "part_ids": [pid],
                        "confidence": 0.85,
                        "evidence": [{"kind": "photo", "file": p["file"]}],
                        "summary": "Photo shows clear ground along the facade for scaffolding.",
                    }

    # 4. Is there a solar thermal system? (Radio)
    if itype == "Radio" and "solar thermal" in title:
        st_slots = all_image_slots_by_keyword.get("solar_thermal", set())
        st_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok"
            and (any(s in st_slots for s in p.get("slots", [])) or _EXISTING_SOLAR_THERMAL_RE.search(_photo_text(p)))
        ]
        if st_photos:
            pid = _exact_part_id(item, "yes")
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.92,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in st_photos],
                    "summary": "Photo shows existing solar thermal collectors on the roof.",
                }

    # 5. Existing PV system (Radio)
    if itype == "Radio" and "existing pv" in title:
        pv_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok" and _EXISTING_PV_RE.search(_photo_text(p))
        ]
        if pv_photos:
            pid = _exact_part_id(item, "yes")
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.9,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in pv_photos],
                    "summary": "Photo shows existing PV panels mounted on the roof.",
                }

    # 6. Heritage / listed building (Radio) — strong visual cue only (Fachwerkhaus)
    if itype == "Radio" and ("listed" in title or "heritage" in title):
        heritage_photos = [
            p
            for p in photo_results
            if p.get("quality") == "ok" and _HERITAGE_RE.search(_photo_text(p))
        ]
        if heritage_photos:
            pid = _exact_part_id(item, "yes")
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.72,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in heritage_photos],
                    "summary": "Photo shows half-timbered historic building likely under heritage protection.",
                }

    # 7. Distance to neighbouring buildings (Radio) — flag obvious <5m narrow alley
    if itype == "Radio" and "neighbouring buildings" in title:
        out_slots = all_image_slots_by_keyword.get("hp_outdoor", set())
        close_photos = [
            p
            for p in _photos_for_slots(photo_results, out_slots)
            if p.get("quality") == "ok" and _NEIGHBOUR_CLOSE_RE.search(_photo_text(p))
        ]
        if close_photos:
            pid = _part_id_by_text(item, "< 5")
            if pid:
                return {
                    "part_ids": [pid],
                    "confidence": 0.85,
                    "evidence": [{"kind": "photo", "file": p["file"]} for p in close_photos],
                    "summary": "Photo shows very narrow passage (< 5 m) to neighbouring building.",
                }

    # 8. Hot water supply (Checkbox)
    if itype == "Checkbox" and "hot water" in title:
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
                pid = _part_id_by_text(item, "tank")
                if pid and pid not in found_parts:
                    found_parts.append(pid)
                ev.append({"kind": "photo", "file": p["file"]})
            if has_inst:
                pid = _part_id_by_text(item, "instantaneous")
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


def _build_slot_keyword_index(checklist: dict[str, Any]) -> dict[str, set[str]]:
    index: dict[str, set[str]] = {
        "roof": set(),
        "roof_cover": set(),
        "roof_tile": set(),
        "meter_cabinet": set(),
        "scaffolding": set(),
        "solar_thermal": set(),
        "hp_outdoor": set(),
    }
    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                if item.get("type") != "Image":
                    continue
                for part in item.get("parts", []):
                    pid = part["id"]
                    txt = f"{item.get('title', '')} {part.get('title', '')}".lower()
                    if "roof" in txt:
                        index["roof"].add(pid)
                    if "to cover" in txt and "not to cover" not in txt:
                        index["roof_cover"].add(pid)
                    if "roof tile" in txt or "tile" in txt:
                        index["roof_tile"].add(pid)
                    if "meter cabinet" in txt:
                        index["meter_cabinet"].add(pid)
                    if "scaffolding" in txt:
                        index["scaffolding"].add(pid)
                    if "solar thermal" in txt:
                        index["solar_thermal"].add(pid)
                    if "outdoors" in txt or "outdoor" in txt:
                        index["hp_outdoor"].add(pid)
    return index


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
) -> dict[str, Any]:
    if not photo_results:
        return {"value": [], "status": "missing", "confidence": 0.0, "evidence": []}

    qualities = {p.get("quality", "ok") for p in photo_results}
    checked: list[str] = []
    bad_photos = [p for p in photo_results if p.get("quality") != "ok"]

    for part in item.get("parts", []):
        txt = part.get("text", "").lower()
        if "reflection" in txt or "glare" in txt:
            if "glare" not in qualities:
                checked.append(part["id"])
        elif "brightness" in txt or "dark" in txt:
            if "dark" not in qualities:
                checked.append(part["id"])
        elif "finger" in txt or "shadow" in txt:
            if "finger" not in qualities:
                checked.append(part["id"])
        elif "different angles" in txt or "important areas" in txt:
            if not bad_photos and len(photo_results) >= 4:
                checked.append(part["id"])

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
            # Check whether consultant explicitly corrected a homeowner guess vs. genuine contradiction.
            consultant_facts = [f for f in valid_t if f.get("speaker_role") == "consultant"]
            homeowner_facts = [f for f in valid_t if f.get("speaker_role") == "homeowner"]
            consultant_pids = list(dict.fromkeys(f["proposed_part_ids"][0] for f in consultant_facts))
            if len(consultant_pids) == 1 and homeowner_facts and len(distinct_pids) == 2:
                # Consultant directly corrected homeowner's guess.
                t_pid = consultant_pids[0]
                t_conf = max(float(f.get("confidence", 0.85)) for f in consultant_facts)
                homeowner_label = part_text[homeowner_facts[0]["proposed_part_ids"][0]]
                t_note = (
                    f"Homeowner guessed '{homeowner_label}', corrected by consultant to "
                    f"'{part_text[t_pid]}'."
                )
            else:
                # True contradiction / changed mind during visit (e.g. revised schedule or scope).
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

    # Merge photo candidate and transcript candidate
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
            # Photo vs. transcript disagreement: photo takes tentative value, flagged as conflict!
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
        # Same choice as latest transcript, but transcript had internal conflict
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
) -> dict[str, Any]:
    if "photo quality" in item.get("title", "").lower():
        return _resolve_photo_quality_checkbox(item, photo_results)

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
        # If photo shows an option missing from transcript (e.g. photo shows tank, homeowner said only instantaneous)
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
    # Parts of a hidden item count as not filled (checklist.types.ts)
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


def resolve_visit(
    checklist_template: dict[str, Any],
    photo_results: list[dict[str, Any]],
    transcript_facts: list[dict[str, Any]],
    *,
    visit_id: str | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge photo triage + transcript facts into a BRIEF.md VisitResult and evaluate domain flags."""
    checklist = copy.deepcopy(checklist_template)
    slot_index = _build_slot_keyword_index(checklist)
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
                    p_cand = _infer_photo_candidate(item, photo_results, slot_index)
                    item["result"] = _resolve_radio_item(item, facts_by_item.get(iid, []), p_cand)
                elif itype == "Checkbox":
                    p_cand = _infer_photo_candidate(item, photo_results, slot_index)
                    item["result"] = _resolve_checkbox_item(
                        item, facts_by_item.get(iid, []), p_cand, photo_results
                    )
                elif itype == "Freetext":
                    item["result"] = _resolve_freetext_item(facts_by_item.get(iid, []))

    hidden_ids = compute_hidden_item_ids(checklist)
    flags = evaluate_domain_rules(
        checklist,
        photo_results,
        transcript_facts,
        hidden_item_ids=hidden_ids,
    )

    return {
        "visitId": visit_id or str(uuid4()),
        "checklist": checklist,
        "photos": [to_photo_info(p) for p in photo_results],
        "flags": flags,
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
    """End-to-end M1 pipeline: photo triage → transcript facts → resolve items + domain flags."""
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
