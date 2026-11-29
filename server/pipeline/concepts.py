import argparse
import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from google import genai
from pydantic import BaseModel, Field

from server.pipeline.photos import (
    DEFAULT_MODEL,
    FALLBACK_MODEL,
    REPO_ROOT,
    _load_dotenv_if_needed,
    extract_image_slots,
)
from server.pipeline.transcript import canonical_checklist, extract_checklist_questions

logger = logging.getLogger("pipeline.concepts")

DEFAULT_CACHE_DIR = REPO_ROOT / "data" / ".cache" / "checklist_concepts"
CONCEPT_PROMPT_VERSION = "v2"

# In-memory cache keyed by (fingerprint, model) so PATCH / repeated resolves cost 0 ms and 0 API calls.
_MEMORY_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
# At most this many new (uncached) concept maps per hour; beyond that the offline heuristic is used.
FRESH_MAPS_PER_HOUR = 12
_FRESH_MAP_TIMES: deque[float] = deque()
_FRESH_MAP_LOCK = threading.Lock()


def _take_fresh_map_budget() -> bool:
    now = time.monotonic()
    with _FRESH_MAP_LOCK:
        while _FRESH_MAP_TIMES and now - _FRESH_MAP_TIMES[0] > 3600:
            _FRESH_MAP_TIMES.popleft()
        if len(_FRESH_MAP_TIMES) >= FRESH_MAPS_PER_HOUR:
            return False
        _FRESH_MAP_TIMES.append(now)
        return True


class _BinaryConceptCodes(BaseModel):
    item_codes: list[str] = Field(default_factory=list, description="Matching Q-codes (e.g. ['Q12']).")
    yes_options: list[str] = Field(default_factory=list, description="Affirmative / positive option codes as 'Q#:O#'.")
    no_options: list[str] = Field(default_factory=list, description="Negative option codes as 'Q#:O#'.")
    unsure_options: list[str] = Field(default_factory=list, description="Uncertain / 'Not sure' option codes as 'Q#:O#'.")


class _TileTypeConceptCodes(BaseModel):
    item_codes: list[str] = Field(default_factory=list, description="Matching roof tile type Q-codes.")
    beaver_tail: list[str] = Field(default_factory=list, description="'Q#:O#' for beaver tail / Biberschwanz.")
    flat_tile: list[str] = Field(default_factory=list, description="'Q#:O#' for flat interlocking tile / Flachziegel.")
    pantile: list[str] = Field(default_factory=list, description="'Q#:O#' for pantile / hollow pan / Hohlpfanne.")
    frankfurt_pan: list[str] = Field(default_factory=list, description="'Q#:O#' for Frankfurt concrete pan / Frankfurter Pfanne.")
    other: list[str] = Field(default_factory=list, description="'Q#:O#' for Other / corrugated / flat roof.")


class _NeighbourDistanceCodes(BaseModel):
    item_codes: list[str] = Field(default_factory=list, description="Matching outdoor heat pump neighbour distance Q-codes.")
    under_5m_options: list[str] = Field(default_factory=list, description="'Q#:O#' for < 5 m / very close distance.")
    close_risk_options: list[str] = Field(default_factory=list, description="'Q#:O#' for all close distance options under 10 m (e.g. < 5 m and 5-10 m).")
    unsure_options: list[str] = Field(default_factory=list, description="'Q#:O#' for uncertain / 'Not sure' option.")


class _HotWaterCodes(BaseModel):
    item_codes: list[str] = Field(default_factory=list, description="Matching hot water supply Q-codes.")
    tank_options: list[str] = Field(default_factory=list, description="'Q#:O#' for storage tank / hot water cylinder.")
    instantaneous_options: list[str] = Field(default_factory=list, description="'Q#:O#' for instantaneous electric heater / Durchlauferhitzer.")
    unsure_options: list[str] = Field(default_factory=list, description="'Q#:O#' for uncertain option.")


class _PhotoQualityCodes(BaseModel):
    item_codes: list[str] = Field(default_factory=list, description="Matching photo quality check Checkbox Q-codes.")
    no_glare_options: list[str] = Field(default_factory=list, description="'Q#:O#' for no reflections/glare.")
    good_brightness_options: list[str] = Field(default_factory=list, description="'Q#:O#' for proper brightness / not dark.")
    no_finger_options: list[str] = Field(default_factory=list, description="'Q#:O#' for no fingers/shadows/obstructions.")
    multiple_angles_options: list[str] = Field(default_factory=list, description="'Q#:O#' for multiple angles / important areas.")


class _PhotoSlotCodes(BaseModel):
    roof_cover: list[str] = Field(default_factory=list, description="S-codes for roof surfaces to cover with PV.")
    roof_exclude: list[str] = Field(default_factory=list, description="S-codes for roof surfaces NOT to cover / excluded annex.")
    roof_tile: list[str] = Field(default_factory=list, description="S-codes for close-up roof tile photo.")
    meter_cabinet: list[str] = Field(default_factory=list, description="S-codes for open meter cabinet / distribution panel.")
    service_connection_box: list[str] = Field(default_factory=list, description="S-codes for house service connection box / HAK.")
    scaffolding: list[str] = Field(default_factory=list, description="S-codes for facade scaffolding ground area.")
    solar_thermal: list[str] = Field(default_factory=list, description="S-codes for existing solar thermal collectors.")
    heating_system: list[str] = Field(default_factory=list, description="S-codes for current heating system / boiler room.")
    hp_indoor: list[str] = Field(default_factory=list, description="S-codes for planned heat pump indoor unit location.")
    hp_outdoor: list[str] = Field(default_factory=list, description="S-codes for planned heat pump outdoor unit location.")
    meter_reading: list[str] = Field(default_factory=list, description="S-codes for electricity meter 1.8.0 / 2.8.0 reading.")
    power_of_attorney: list[str] = Field(default_factory=list, description="S-codes for signed power of attorney / Vollmacht document or photo.")


class _ConceptMapOutput(BaseModel):
    meter_cabinet_replacement: _BinaryConceptCodes = Field(default_factory=_BinaryConceptCodes)
    tile_type: _TileTypeConceptCodes = Field(default_factory=_TileTypeConceptCodes)
    scaffolding: _BinaryConceptCodes = Field(default_factory=_BinaryConceptCodes)
    hot_water: _HotWaterCodes = Field(default_factory=_HotWaterCodes)
    neighbour_distance: _NeighbourDistanceCodes = Field(default_factory=_NeighbourDistanceCodes)
    access_passage_items: list[str] = Field(
        default_factory=list,
        description="Freetext Q-codes asking for narrowest/lowest passage, corridor, doorway, or stair dimensions.",
    )
    boiler_room_notes_items: list[str] = Field(
        default_factory=list,
        description="Freetext Q-codes asking for boiler room remarks / anything else noticeable for indoor heat pump unit.",
    )
    heritage: _BinaryConceptCodes = Field(default_factory=_BinaryConceptCodes)
    existing_pv: _BinaryConceptCodes = Field(default_factory=_BinaryConceptCodes)
    solar_thermal: _BinaryConceptCodes = Field(default_factory=_BinaryConceptCodes)
    meter_number_items: list[str] = Field(
        default_factory=list,
        description="Freetext Q-codes asking for electricity meter number or meter serial number (not meter cabinet number).",
    )
    meter_location_items: list[str] = Field(
        default_factory=list,
        description="Freetext Q-codes asking for electricity meter location / Zählerstandort.",
    )
    grid_14a_items: list[str] = Field(
        default_factory=list,
        description="Radio/Checkbox/Freetext Q-codes asking for § 14a EnWG reduced grid fee option / module.",
    )
    date_of_birth_items: list[str] = Field(
        default_factory=list,
        description="Freetext Q-codes asking for the customer's date of birth / Geburtsdatum for grid registration.",
    )
    power_of_attorney_items: list[str] = Field(
        default_factory=list,
        description="Non-Image Q-codes asking about power of attorney / Vollmacht (Image slots go under photo_slots.power_of_attorney).",
    )
    photo_quality_check: _PhotoQualityCodes = Field(default_factory=_PhotoQualityCodes)
    photo_slots: _PhotoSlotCodes = Field(default_factory=_PhotoSlotCodes)


def checklist_structure_fingerprint(checklist: dict[str, Any]) -> str:
    """SHA-256 over the whole checklist (minus runtime results): the concept prompt's only input."""
    blob = json.dumps(canonical_checklist(checklist), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _checklist_ids(checklist: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                ids.add(str(item.get("id")))
                ids.update(str(part.get("id")) for part in item.get("parts", []) or [])
    return ids


def _sanitize_cached_map(data: Any, checklist: dict[str, Any]) -> dict[str, Any] | None:
    """A cached map may only point at ids that exist in this checklist."""
    if not isinstance(data, dict):
        return None
    known = _checklist_ids(checklist)

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            return {str(k): clean(v) for k, v in node.items()}
        if isinstance(node, list):
            return [v for v in node if isinstance(v, str) and v in known]
        return node

    return clean(data)


def _cache_file_path(cache_dir: Path, fingerprint: str, model: str) -> Path:
    safe_model = model.replace("/", "_").replace(":", "_")
    return cache_dir / f"{fingerprint}_{safe_model}_{CONCEPT_PROMPT_VERSION}.json"


def _build_prompt(checklist: dict[str, Any]) -> str:
    questions = extract_checklist_questions(checklist)
    slots = extract_image_slots(checklist)

    q_lines = []
    for q in questions:
        desc = f" — {q.description}" if q.description else ""
        if q.options:
            opts = ", ".join(f"{q.code}:{o.code}={o.text}" for o in q.options)
            q_lines.append(f"- {q.code} ({q.item_type}) [{q.block} > {q.segment}] {q.title}{desc} | Options: {opts}")
        else:
            q_lines.append(f"- {q.code} ({q.item_type}) [{q.block} > {q.segment}] {q.title}{desc}")

    s_lines = [
        f"- {s.code} [{s.block} > {s.segment}] {s.item_title} — {s.slot_title}"
        + (f" ({s.slot_description or s.item_description})" if (s.slot_description or s.item_description) else "")
        for s in slots
    ]

    return (
        "You are mapping an arbitrary solar PV / heat pump site-visit checklist (in any language or wording) "
        "to a fixed set of domain rule concepts.\n"
        "Use ONLY the exact Q-codes, 'Q#:O#' option codes, and S-codes listed below. "
        "Leave a list empty if the checklist has no matching item or slot. Never invent codes.\n\n"
        "Concept guidance:\n"
        "- meter_cabinet_replacement: question asking whether the meter cabinet / electrical distribution panel needs replacement or upgrading.\n"
        "- tile_type: question asking the roof tile / roof covering profile.\n"
        "- scaffolding: question asking whether facade scaffolding can be put up (yes_options = possible/yes, no_options = not possible/no).\n"
        "- hot_water: question asking how domestic hot water is supplied (tank/cylinder vs instantaneous electric heater).\n"
        "- neighbour_distance: question asking distance/clearance from the outdoor heat pump to neighbouring buildings/property "
        "(under_5m_options = <5 m; close_risk_options = all options under 10 m, including both <5 m and 5-10 m).\n"
        "- access_passage_items: freetext item(s) for narrowest/lowest doorway, corridor, or stair passage dimensions to the indoor unit room.\n"
        "- boiler_room_notes_items: freetext item(s) for boiler room remarks / anything else noticeable about indoor installation.\n"
        "- heritage: question asking whether the building is listed / under heritage or monument protection.\n"
        "- existing_pv: question asking whether an existing PV / solar generation system (incl. balcony solar) is already present.\n"
        "- solar_thermal: question asking whether an existing solar thermal collector system is installed.\n"
        "- meter_number_items: freetext item(s) asking for electricity meter number or meter serial number (NOT meter cabinet number).\n"
        "- meter_location_items: freetext item(s) asking where the electricity meter is located (meter location / Zählerstandort).\n"
        "- grid_14a_items: question(s) asking for the § 14a EnWG reduced grid fee option / module.\n"
        "- date_of_birth_items: freetext item(s) asking for the customer's date of birth / Geburtsdatum for grid registration.\n"
        "- power_of_attorney_items: non-Image question item(s) asking for power of attorney / Vollmacht (photo/file slots go under photo_slots.power_of_attorney).\n"
        "- photo_quality_check: checkbox verifying photo quality (no glare, brightness, no fingers, multiple angles).\n"
        "- photo_slots: map each S-code to its matching photo category, including power_of_attorney (a slot may appear only where it truly fits).\n\n"
        "Checklist questions:\n"
        + ("\n".join(q_lines) if q_lines else "(none)")
        + "\n\nChecklist photo slots:\n"
        + ("\n".join(s_lines) if s_lines else "(none)")
    )


def _decode_concept_output(
    parsed: _ConceptMapOutput,
    checklist: dict[str, Any],
) -> dict[str, Any]:
    questions = extract_checklist_questions(checklist)
    slots = extract_image_slots(checklist)

    q_id_by_code = {q.code: q.item_id for q in questions}
    opt_id_by_code: dict[str, str] = {}
    for q in questions:
        for o in q.options:
            opt_id_by_code[f"{q.code}:{o.code}"] = o.part_id
    s_part_by_code = {s.code: s.part_id for s in slots}
    slot_to_item = {s.part_id: s.item_id for s in slots}

    def q_ids(codes: list[str]) -> list[str]:
        return list(dict.fromkeys(q_id_by_code[c.strip()] for c in codes if c.strip() in q_id_by_code))

    def o_ids(codes: list[str]) -> list[str]:
        return list(dict.fromkeys(opt_id_by_code[c.strip()] for c in codes if c.strip() in opt_id_by_code))

    def s_ids(codes: list[str]) -> list[str]:
        return list(dict.fromkeys(s_part_by_code[c.strip()] for c in codes if c.strip() in s_part_by_code))

    def binary(b: _BinaryConceptCodes) -> dict[str, list[str]]:
        return {
            "item_ids": q_ids(b.item_codes),
            "yes_part_ids": o_ids(b.yes_options),
            "no_part_ids": o_ids(b.no_options),
            "unsure_part_ids": o_ids(b.unsure_options),
        }

    photo_slots = {
        "roof_cover": s_ids(parsed.photo_slots.roof_cover),
        "roof_exclude": s_ids(parsed.photo_slots.roof_exclude),
        "roof_tile": s_ids(parsed.photo_slots.roof_tile),
        "meter_cabinet": s_ids(parsed.photo_slots.meter_cabinet),
        "service_connection_box": s_ids(parsed.photo_slots.service_connection_box),
        "scaffolding": s_ids(parsed.photo_slots.scaffolding),
        "solar_thermal": s_ids(parsed.photo_slots.solar_thermal),
        "heating_system": s_ids(parsed.photo_slots.heating_system),
        "hp_indoor": s_ids(parsed.photo_slots.hp_indoor),
        "hp_outdoor": s_ids(parsed.photo_slots.hp_outdoor),
        "meter_reading": s_ids(parsed.photo_slots.meter_reading),
        "power_of_attorney": s_ids(parsed.photo_slots.power_of_attorney),
    }

    photo_slot_items = {
        k: list(dict.fromkeys(slot_to_item[pid] for pid in pids if pid in slot_to_item))
        for k, pids in photo_slots.items()
    }

    return {
        "meter_cabinet_replacement": binary(parsed.meter_cabinet_replacement),
        "tile_type": {
            "item_ids": q_ids(parsed.tile_type.item_codes),
            "beaver_tail_part_ids": o_ids(parsed.tile_type.beaver_tail),
            "flat_tile_part_ids": o_ids(parsed.tile_type.flat_tile),
            "pantile_part_ids": o_ids(parsed.tile_type.pantile),
            "frankfurt_pan_part_ids": o_ids(parsed.tile_type.frankfurt_pan),
            "other_part_ids": o_ids(parsed.tile_type.other),
        },
        "scaffolding": binary(parsed.scaffolding),
        "hot_water": {
            "item_ids": q_ids(parsed.hot_water.item_codes),
            "tank_part_ids": o_ids(parsed.hot_water.tank_options),
            "instantaneous_part_ids": o_ids(parsed.hot_water.instantaneous_options),
            "unsure_part_ids": o_ids(parsed.hot_water.unsure_options),
        },
        "neighbour_distance": {
            "item_ids": q_ids(parsed.neighbour_distance.item_codes),
            "under_5m_part_ids": o_ids(parsed.neighbour_distance.under_5m_options),
            "close_risk_part_ids": o_ids(parsed.neighbour_distance.close_risk_options),
            "unsure_part_ids": o_ids(parsed.neighbour_distance.unsure_options),
        },
        "access_passage": {"item_ids": q_ids(parsed.access_passage_items)},
        "boiler_room_notes": {"item_ids": q_ids(parsed.boiler_room_notes_items)},
        "heritage": binary(parsed.heritage),
        "existing_pv": binary(parsed.existing_pv),
        "solar_thermal": binary(parsed.solar_thermal),
        "meter_number": {"item_ids": q_ids(parsed.meter_number_items)},
        "meter_location": {"item_ids": q_ids(parsed.meter_location_items)},
        "grid_14a": {"item_ids": q_ids(parsed.grid_14a_items)},
        "date_of_birth": {"item_ids": q_ids(parsed.date_of_birth_items)},
        "power_of_attorney": {"item_ids": q_ids(parsed.power_of_attorney_items)},
        "photo_quality_check": {
            "item_ids": q_ids(parsed.photo_quality_check.item_codes),
            "no_glare_part_ids": o_ids(parsed.photo_quality_check.no_glare_options),
            "good_brightness_part_ids": o_ids(parsed.photo_quality_check.good_brightness_options),
            "no_finger_part_ids": o_ids(parsed.photo_quality_check.no_finger_options),
            "multiple_angles_part_ids": o_ids(parsed.photo_quality_check.multiple_angles_options),
        },
        "photo_slots": photo_slots,
        "photo_slot_items": photo_slot_items,
    }


def heuristic_checklist_concepts(checklist: dict[str, Any]) -> dict[str, Any]:
    """Offline fallback mapper for unit tests or environments without Gemini connectivity."""
    questions = extract_checklist_questions(checklist)
    slots = extract_image_slots(checklist)
    slot_to_item = {s.part_id: s.item_id for s in slots}

    def match_binary(q_pred) -> dict[str, list[str]]:
        items = [q for q in questions if q.item_type == "Radio" and q_pred(q)]
        yes_p, no_p, unsure_p = [], [], []
        for q in items:
            for o in q.options:
                t = o.text.strip().lower()
                if t in ("yes", "ja", "possible", "wanted"):
                    yes_p.append(o.part_id)
                elif t in ("no", "nein", "not possible", "not wanted"):
                    no_p.append(o.part_id)
                elif any(k in t for k in ("not sure", "unsure", "unsicher", "unknown")):
                    unsure_p.append(o.part_id)
        return {
            "item_ids": [q.item_id for q in items],
            "yes_part_ids": yes_p,
            "no_part_ids": no_p,
            "unsure_part_ids": unsure_p,
        }

    def low(q) -> str:
        return f"{q.title} {q.description}".lower()

    tile_qs = [q for q in questions if q.item_type == "Radio" and any(k in low(q) for k in ("tile type", "roof covering", "dachziegel"))]
    tile_map: dict[str, list[str]] = {
        "item_ids": [q.item_id for q in tile_qs],
        "beaver_tail_part_ids": [],
        "flat_tile_part_ids": [],
        "pantile_part_ids": [],
        "frankfurt_pan_part_ids": [],
        "other_part_ids": [],
    }
    for q in tile_qs:
        for o in q.options:
            t = o.text.lower()
            if "beaver" in t or "biberschwanz" in t:
                tile_map["beaver_tail_part_ids"].append(o.part_id)
            elif "frankfurt" in t:
                tile_map["frankfurt_pan_part_ids"].append(o.part_id)
            elif "flat" in t or "flach" in t:
                tile_map["flat_tile_part_ids"].append(o.part_id)
            elif "pantile" in t or "hollow" in t:
                tile_map["pantile_part_ids"].append(o.part_id)
            elif "other" in t or "sonst" in t:
                tile_map["other_part_ids"].append(o.part_id)

    hw_qs = [q for q in questions if q.item_type in ("Checkbox", "Radio") and any(k in low(q) for k in ("hot water", "warmwasser"))]
    hw_tank, hw_inst, hw_unsure = [], [], []
    for q in hw_qs:
        for o in q.options:
            t = o.text.lower()
            if any(k in t for k in ("tank", "cylinder", "speicher")):
                hw_tank.append(o.part_id)
            elif any(k in t for k in ("instantaneous", "durchlauferhitzer")):
                hw_inst.append(o.part_id)
            elif "not sure" in t:
                hw_unsure.append(o.part_id)

    nd_qs = [q for q in questions if q.item_type == "Radio" and any(k in low(q) for k in ("neighbour", "neighbor", "nachbar"))]
    nd_u5, nd_close, nd_unsure = [], [], []
    for q in nd_qs:
        for o in q.options:
            t = o.text.lower()
            if "< 5" in t or "under 5" in t:
                nd_u5.append(o.part_id)
                nd_close.append(o.part_id)
            elif "5-10" in t or "5–10" in t:
                nd_close.append(o.part_id)
            elif "not sure" in t:
                nd_unsure.append(o.part_id)

    pq_qs = [q for q in questions if q.item_type == "Checkbox" and "photo quality" in low(q)]
    pq_glare, pq_bright, pq_finger, pq_angles = [], [], [], []
    for q in pq_qs:
        for o in q.options:
            t = o.text.lower()
            if "reflection" in t or "glare" in t:
                pq_glare.append(o.part_id)
            elif "brightness" in t or "dark" in t:
                pq_bright.append(o.part_id)
            elif "finger" in t or "shadow" in t:
                pq_finger.append(o.part_id)
            elif "different angles" in t or "important areas" in t:
                pq_angles.append(o.part_id)

    photo_slots: dict[str, list[str]] = {
        "roof_cover": [],
        "roof_exclude": [],
        "roof_tile": [],
        "meter_cabinet": [],
        "service_connection_box": [],
        "scaffolding": [],
        "solar_thermal": [],
        "heating_system": [],
        "hp_indoor": [],
        "hp_outdoor": [],
        "meter_reading": [],
        "power_of_attorney": [],
    }
    for s in slots:
        txt = f"{s.item_title} {s.slot_title}".lower()
        if "not to cover" in txt or "excluded" in txt:
            photo_slots["roof_exclude"].append(s.part_id)
        elif "roof tile" in txt or "tile profile" in txt:
            photo_slots["roof_tile"].append(s.part_id)
        elif "roof" in txt and ("to cover" in txt or "target" in txt or "slope" in txt):
            photo_slots["roof_cover"].append(s.part_id)
        if "meter cabinet" in txt or "distribution panel" in txt:
            photo_slots["meter_cabinet"].append(s.part_id)
        if "service connection" in txt or "hak" in txt or "fuse box" in txt:
            photo_slots["service_connection_box"].append(s.part_id)
        if "scaffolding" in txt:
            photo_slots["scaffolding"].append(s.part_id)
        if "solar thermal" in txt:
            photo_slots["solar_thermal"].append(s.part_id)
        if "heating system" in txt or "boiler" in txt:
            photo_slots["heating_system"].append(s.part_id)
        if "indoor unit" in txt:
            photo_slots["hp_indoor"].append(s.part_id)
        if "outdoor" in txt:
            photo_slots["hp_outdoor"].append(s.part_id)
        if "1.8.0" in txt or "2.8.0" in txt or "meter readout" in txt:
            photo_slots["meter_reading"].append(s.part_id)
        if "power of attorney" in txt or "vollmacht" in txt:
            photo_slots["power_of_attorney"].append(s.part_id)

    photo_slot_items = {
        k: list(dict.fromkeys(slot_to_item[pid] for pid in pids if pid in slot_to_item))
        for k, pids in photo_slots.items()
    }

    return {
        "meter_cabinet_replacement": match_binary(
            lambda q: any(k in low(q) for k in ("meter cabinet", "distribution panel", "zählerschrank"))
            and any(k in low(q) for k in ("replace", "upgrad", "tausch"))
        ),
        "tile_type": tile_map,
        "scaffolding": match_binary(lambda q: "scaffolding" in low(q) or "gerüst" in low(q)),
        "hot_water": {
            "item_ids": [q.item_id for q in hw_qs],
            "tank_part_ids": hw_tank,
            "instantaneous_part_ids": hw_inst,
            "unsure_part_ids": hw_unsure,
        },
        "neighbour_distance": {
            "item_ids": [q.item_id for q in nd_qs],
            "under_5m_part_ids": nd_u5,
            "close_risk_part_ids": nd_close,
            "unsure_part_ids": nd_unsure,
        },
        "access_passage": {
            "item_ids": [
                q.item_id
                for q in questions
                if q.item_type == "Freetext"
                and any(k in low(q) for k in ("narrowest", "lowest passage", "tightest corridor", "stair dimensions"))
            ]
        },
        "boiler_room_notes": {
            "item_ids": [
                q.item_id
                for q in questions
                if q.item_type == "Freetext"
                and any(k in low(q) for k in ("anything else noticeable", "boiler room remarks"))
            ]
        },
        "heritage": match_binary(lambda q: any(k in low(q) for k in ("heritage", "listed", "monument", "denkmal"))),
        "existing_pv": match_binary(lambda q: any(k in low(q) for k in ("existing pv", "current solar generation", "bestehende pv"))),
        "solar_thermal": match_binary(lambda q: "solar thermal" in low(q) or "solarthermie" in low(q)),
        "meter_number": {
            "item_ids": [
                q.item_id
                for q in questions
                if q.item_type == "Freetext"
                and any(k in low(q) for k in ("meter number", "meter serial", "zählernummer", "zähler-nr"))
                and not any(ex in low(q) for ex in ("cabinet", "schrank"))
            ]
        },
        "meter_location": {
            "item_ids": [
                q.item_id
                for q in questions
                if q.item_type == "Freetext"
                and any(k in low(q) for k in ("meter location", "zählerstandort", "zählerort"))
            ]
        },
        "grid_14a": {
            "item_ids": [
                q.item_id
                for q in questions
                if any(k in low(q) for k in ("14a", "reduced grid fee", "grid fee reduction"))
            ]
        },
        "date_of_birth": {
            "item_ids": [
                q.item_id
                for q in questions
                if q.item_type == "Freetext"
                and any(k in low(q) for k in ("date of birth", "geburtsdatum", "birth date"))
            ]
        },
        "power_of_attorney": {
            "item_ids": [
                q.item_id
                for q in questions
                if any(k in low(q) for k in ("power of attorney", "vollmacht"))
            ]
        },
        "photo_quality_check": {
            "item_ids": [q.item_id for q in pq_qs],
            "no_glare_part_ids": pq_glare,
            "good_brightness_part_ids": pq_bright,
            "no_finger_part_ids": pq_finger,
            "multiple_angles_part_ids": pq_angles,
        },
        "photo_slots": photo_slots,
        "photo_slot_items": photo_slot_items,
    }


def _call_gemini_concepts(
    client: genai.Client,
    prompt: str,
    model: str,
) -> _ConceptMapOutput:
    schema = _ConceptMapOutput.model_json_schema()
    last_err: Exception | None = None
    models = [model, model, FALLBACK_MODEL if model != FALLBACK_MODEL else model]
    for attempt, current in enumerate(models):
        try:
            interaction = client.interactions.create(
                model=current,
                store=False,
                input=prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            if not interaction.output_text:
                raise RuntimeError(f"Empty output_text from {current}")
            return _ConceptMapOutput.model_validate_json(interaction.output_text)
        except Exception as exc:
            last_err = exc
            err_text = str(exc)
            transient = any(code in err_text for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED"))
            if not transient or attempt == len(models) - 1:
                break
            time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"Gemini concept mapping failed: {last_err}") from last_err


def load_cached_concepts(
    checklist: dict[str, Any],
    *,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
) -> dict[str, Any] | None:
    fp = checklist_structure_fingerprint(checklist)
    mem_key = (fp, model)
    if mem_key in _MEMORY_CACHE:
        return _MEMORY_CACHE[mem_key]
    if cache_dir is not None:
        cpath = _cache_file_path(cache_dir, fp, model)
        if cpath.is_file():
            data = _sanitize_cached_map(json.loads(cpath.read_text(encoding="utf-8")), checklist)
            if data is not None:
                _MEMORY_CACHE[mem_key] = data
            return data
    return None


def map_checklist_concepts(
    checklist: dict[str, Any],
    *,
    client: genai.Client | None = None,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
    fallback_on_error: bool = False,
) -> dict[str, Any]:
    """Map an arbitrary checklist to rule concepts via one cached Gemini call per checklist."""
    fp = checklist_structure_fingerprint(checklist)
    mem_key = (fp, model)
    if use_cache:
        cached = load_cached_concepts(checklist, cache_dir=cache_dir, model=model)
        if cached is not None:
            return cached

    if not extract_checklist_questions(checklist) and not extract_image_slots(checklist):
        return heuristic_checklist_concepts(checklist)
    if not _take_fresh_map_budget():
        logger.warning("concept map budget used up (%d per hour); using the offline heuristic", FRESH_MAPS_PER_HOUR)
        return heuristic_checklist_concepts(checklist)

    try:
        if client is None:
            _load_dotenv_if_needed()
            if not os.environ.get("GEMINI_API_KEY"):
                raise RuntimeError("GEMINI_API_KEY is not set.")
            client = genai.Client()

        prompt = _build_prompt(checklist)
        parsed = _call_gemini_concepts(client, prompt, model)
        mapped = _decode_concept_output(parsed, checklist)
    except Exception as exc:
        if not fallback_on_error:
            raise
        logger.warning("concept mapping fell back to offline heuristic (%s)", type(exc).__name__)
        return heuristic_checklist_concepts(checklist)

    if use_cache:
        _MEMORY_CACHE[mem_key] = mapped
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            _cache_file_path(cache_dir, fp, model).write_text(
                json.dumps(mapped, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
    return mapped


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Map any Reonic-format checklist to rule concepts (cached).")
    parser.add_argument(
        "--checklist",
        type=Path,
        default=REPO_ROOT / "data" / "reonic" / "checklist.example.en.json",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    cl = json.loads(args.checklist.read_text(encoding="utf-8"))
    concepts = map_checklist_concepts(cl, model=args.model, use_cache=not args.no_cache)
    print(f"CONCEPTS checklist={args.checklist.name} fingerprint={checklist_structure_fingerprint(cl)}")
    for k, v in concepts.items():
        if k == "photo_slot_items":
            continue
        if k == "photo_slots":
            counts = {sk: len(sv) for sk, sv in v.items() if sv}
            print(f"  photo_slots: {counts}")
        else:
            print(f"  {k}: items={len(v.get('item_ids', []))} keys={ {kk: len(vv) for kk, vv in v.items() if kk != 'item_ids' and vv} }")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
