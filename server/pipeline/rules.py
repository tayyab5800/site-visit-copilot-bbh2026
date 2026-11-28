import re
from typing import Any

# Keyword patterns for Reonic domain rules (matched against photo shows/facts and transcript facts).
_ASBESTOS_RE = re.compile(
    r"\b(asbest\w*|welleternit|eternit|corrugated\s+fib(?:re|er)\s+cement|fib(?:re|er)\s+cement\s+roof)\b",
    re.IGNORECASE,
)
_OLD_CABINET_RE = re.compile(
    r"\b(wooden\s+back\w*|wooden\s+board|screw[-\s]?in\s+fus\w*|screw\s+fus\w*|diazed|"
    r"old\s+meter\s+(?:cabinet|installation)|cabinet\s+has\s+to\s+go|"
    r"replacement\s+of\s+meter\s+cabinet\s+required|completely\s+new\s+meter\s+cabinet|"
    r"no\s+(?:free|spare)\s+(?:meter\s+)?space|no\s+room\s+for\s+the\s+pv)\b",
    re.IGNORECASE,
)
_LOW_FUSE_RE = re.compile(r"\b3\s*[x×]\s*(25|32|35|40)\s*a\b|\bmain\s+fuse[^\n]{0,30}\b(25|32|35|40)\s*a\b", re.IGNORECASE)
_CLOSED_HAK_RE = re.compile(
    r"\b(closed[^\n]{0,35}(?:service\s+connection|hak|fuse\s+box)|"
    r"main\s+fuse[^\n]{0,25}(?:hidden|behind\s+a?\s*closed)|amperage\s+label\s+not\s+legible)\b",
    re.IGNORECASE,
)
_OBSTACLE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("tree shading", re.compile(r"\b(shading|heavy\s+shade|mature\s+[^\n]{0,15}tree)\b", re.IGNORECASE)),
    ("dormer", re.compile(r"\bdormer\w*\b", re.IGNORECASE)),
    ("chimney", re.compile(r"\bchimney\w*\b", re.IGNORECASE)),
    ("skylight", re.compile(r"\bskylight\w*\b", re.IGNORECASE)),
    ("satellite dish", re.compile(r"\bsatellite\s+dish\b", re.IGNORECASE)),
    ("overhead roof mast", re.compile(r"\b(roof\s+mast|dachständer)\b", re.IGNORECASE)),
    ("cracked/broken tiles", re.compile(r"\b(cracked|broken)\s+[^\n]{0,15}tiles?\b", re.IGNORECASE)),
]
_EXISTING_WALLBOX_RE = re.compile(r"\b(existing\s+[^\n]{0,15}wallbox|ev\s+wallbox|ev\s+charger)\b", re.IGNORECASE)
_EXISTING_PV_RE = re.compile(r"\b(existing\s+[^\n]{0,20}pv\s+(?:array|system|panels?|modules?)|8-panel\s+pv)\b", re.IGNORECASE)
_EXISTING_SOLAR_THERMAL_RE = re.compile(
    r"\b(solar\s+thermal\s+collector|existing\s+[^\n]{0,15}solar\s+thermal)\b",
    re.IGNORECASE,
)
_NEIGHBOUR_CLOSE_RE = re.compile(
    r"\b(narrow\s+passage|narrow\s+alley|<\s*5\s*m|under\s+5\s*m|close\s+proximity\s+to\s+adjacent\s+neighbour)\b",
    re.IGNORECASE,
)
_COMBI_NO_TANK_RE = re.compile(
    r"\b(combi\s+boiler|gastherme|no\s+hot\s+water\s+tank|without\s+a\s+hot\s+water\s+tank)\b",
    re.IGNORECASE,
)
_ACCESS_CLEARANCE_RE = re.compile(
    r"\b(low\s+(?:boiler\s+room\s+)?ceiling|ceiling\s+(?:height\s+)?(?:is\s+)?(?:1\.\d\d|2\.0[0-8])\s*m|"
    r"20[0-8]\s*cm|lower\s+(?:buffer\s+)?tank|narrow\s+door|steep\s+stairs|"
    r"(?:7[0-5]|6\d)\s*(?:cm\s+)?wide|kitchen\s+cupboard)\b",
    re.IGNORECASE,
)
_HERITAGE_RE = re.compile(
    r"\b(fachwerk\w*|half[-\s]timbered|denkmalschutz|heritage\s+protect\w*|listed\s+building)\b",
    re.IGNORECASE,
)
_SCAFFOLDING_BLOCKED_RE = re.compile(
    r"\b(conservatory|wintergarden|steep\s+[^\n]{0,20}(?:slope|embankment)|"
    r"scaffolding\s+[^\n]{0,20}(?:difficult|impossible|blocked|permit))\b",
    re.IGNORECASE,
)


def _iter_items(checklist: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    items: list[tuple[str, str, dict[str, Any]]] = []
    for block in checklist.get("blocks", []):
        bname = block.get("name", "")
        for segment in block.get("segments", []):
            sname = segment.get("name", "")
            for item in segment.get("items", []):
                items.append((bname, sname, item))
    return items


def _iter_visible_items(
    checklist: dict[str, Any],
    hidden: set[str],
) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (b, s, item)
        for b, s, item in _iter_items(checklist)
        if item["id"] not in hidden
    ]


def _find_item_ids(
    checklist: dict[str, Any],
    *keywords: str,
    item_types: set[str] | None = None,
    hidden: set[str] | None = None,
) -> list[str]:
    skip = hidden or set()
    matched: list[str] = []
    for _b, _s, item in _iter_items(checklist):
        if item["id"] in skip:
            continue
        if item_types and item.get("type") not in item_types:
            continue
        haystack = f"{item.get('title', '')} {item.get('description', '')}".lower()
        if any(k.lower() in haystack for k in keywords):
            matched.append(item["id"])
    return matched


def _selected_option_texts(item: dict[str, Any]) -> list[str]:
    res = item.get("result")
    if not res:
        return []
    val = res.get("value")
    part_text = {p["id"]: p.get("text", "") for p in item.get("parts", [])}
    if isinstance(val, str):
        return [part_text[val]] if val in part_text else []
    if isinstance(val, list):
        return [part_text[v] for v in val if v in part_text]
    return []


def _item_id_for_slot(checklist: dict[str, Any], part_id: str) -> str | None:
    for _b, _s, item in _iter_items(checklist):
        if item.get("type") == "Image":
            for part in item.get("parts", []):
                if part["id"] == part_id:
                    return item["id"]
    return None


def _all_photo_text(photo_results: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    out = []
    for p in photo_results:
        blob = " ; ".join([p.get("shows", ""), *p.get("facts", [])])
        out.append((p, blob))
    return out


def _all_transcript_text(transcript_facts: list[dict[str, Any]]) -> str:
    chunks = []
    for f in transcript_facts:
        chunks.append(f.get("fact", ""))
        if f.get("proposed_text"):
            chunks.append(str(f["proposed_text"]))
        if f.get("note"):
            chunks.append(str(f["note"]))
    return " ; ".join(chunks)


def _fallback_item_id(checklist: dict[str, Any]) -> list[str]:
    for _b, _s, item in _iter_items(checklist):
        if "result" in item:
            return [item["id"]]
    return []


def evaluate_domain_rules(
    checklist: dict[str, Any],
    photo_results: list[dict[str, Any]],
    transcript_facts: list[dict[str, Any]],
    *,
    hidden_item_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate Reonic site-visit domain rules, conflicts, photo quality, and missing items."""
    hidden = hidden_item_ids or set()
    flags: list[dict[str, Any]] = []
    valid_ids = {item["id"] for _b, _s, item in _iter_items(checklist)}

    photo_blobs = _all_photo_text(photo_results)
    transcript_blob = _all_transcript_text(transcript_facts)

    def add_flag(level: str, text: str, item_ids: list[str]) -> None:
        cleaned = [iid for iid in dict.fromkeys(item_ids) if iid in valid_ids]
        if not cleaned:
            cleaned = _fallback_item_id(checklist)
        if not cleaned:
            return
        flags.append({"level": level, "text": text, "itemIds": cleaned})

    # 1. Old meter cabinet (highest-cost surprise)
    cabinet_item_ids = _find_item_ids(checklist, "meter cabinet", hidden=hidden)
    cabinet_yes = False
    for _b, _s, item in _iter_visible_items(checklist, hidden):
        if item["id"] in cabinet_item_ids and item.get("type") == "Radio":
            if any(t.lower() == "yes" for t in _selected_option_texts(item)):
                cabinet_yes = True
    old_cab_photos = [p["file"] for p, blob in photo_blobs if _OLD_CABINET_RE.search(blob)]
    old_cab_spoken = bool(_OLD_CABINET_RE.search(transcript_blob))
    if cabinet_yes or old_cab_photos or old_cab_spoken:
        sources = []
        if old_cab_photos:
            sources.append(f"photo {', '.join(old_cab_photos)}")
        if old_cab_spoken:
            sources.append("visit transcript")
        src_hint = f" ({'; '.join(sources)})" if sources else ""
        add_flag(
            "risk",
            f"Old meter cabinet detected{src_hint}: full cabinet replacement is likely required before PV or heat pump connection.",
            cabinet_item_ids,
        )

    # 2. Possible asbestos corrugated fibre cement roof (always flag!)
    asbestos_photos = [p["file"] for p, blob in photo_blobs if _ASBESTOS_RE.search(blob)]
    asbestos_spoken = bool(_ASBESTOS_RE.search(transcript_blob))
    if asbestos_photos or asbestos_spoken:
        roof_ids = _find_item_ids(checklist, "roof surface", "tile type", "roof tile", hidden=hidden)
        src = f"photo {', '.join(asbestos_photos)}" if asbestos_photos else "visit transcript"
        add_flag(
            "risk",
            f"Possible asbestos roof detected ({src}): weathered corrugated fibre cement (Eternit) must be inspected and remediated before PV installation.",
            roof_ids,
        )

    # 3. Main fuse rating / closed service connection box (HAK)
    hak_ids = _find_item_ids(checklist, "service connection box", "meter cabinet", hidden=hidden)
    low_fuse_matches = [
        (p["file"], m.group(0))
        for p, blob in photo_blobs
        if (m := _LOW_FUSE_RE.search(blob))
    ]
    if low_fuse_matches:
        details = ", ".join(f"{rating} ({fname})" for fname, rating in low_fuse_matches)
        add_flag(
            "risk",
            f"Low main fuse rating visible in service connection box ({details}): verify grid load capacity for heat pump and/or wallbox.",
            hak_ids,
        )
    else:
        closed_hak_photos = [p["file"] for p, blob in photo_blobs if _CLOSED_HAK_RE.search(blob)]
        if closed_hak_photos:
            add_flag(
                "risk",
                f"Service connection box main fuse rating is hidden behind a closed cover ({', '.join(closed_hak_photos)}): verify main fuse amperage before sizing.",
                hak_ids,
            )

    # 4. Roof obstacles, shading, or damaged tiles
    obstacle_hits: list[str] = []
    for _p, blob in photo_blobs:
        if any(
            kw in blob.lower()
            for kw in ("roof", "tile", "dormer", "chimney", "skylight", "shading", "tree")
        ):
            for label, pattern in _OBSTACLE_PATTERNS:
                if pattern.search(blob) and label not in obstacle_hits:
                    obstacle_hits.append(label)
    if obstacle_hits:
        roof_ids = _find_item_ids(checklist, "roof surface", "tile type", hidden=hidden)
        summary = ", ".join(obstacle_hits[:5])
        add_flag(
            "risk",
            f"Roof obstacles, shading, or tile condition noted ({summary}): check usable PV area, yield impact, and roof repairs.",
            roof_ids,
        )

    # 5. Existing systems (PV, solar thermal, EV wallbox)
    existing_items: list[str] = []
    existing_refs: list[str] = []
    if any(_EXISTING_WALLBOX_RE.search(blob) for _p, blob in photo_blobs):
        existing_items.append("EV wallbox")
        existing_refs.extend(_find_item_ids(checklist, "other customer wishes", "meter cabinet", hidden=hidden))
    if any(_EXISTING_PV_RE.search(blob) for _p, blob in photo_blobs):
        existing_items.append("existing PV array")
        existing_refs.extend(_find_item_ids(checklist, "existing pv", "roof surface", hidden=hidden))
    if any(_EXISTING_SOLAR_THERMAL_RE.search(blob) for _p, blob in photo_blobs):
        existing_items.append("solar thermal collectors")
        existing_refs.extend(_find_item_ids(checklist, "solar thermal", hidden=hidden))
    if existing_items:
        add_flag(
            "risk",
            f"Existing energy hardware detected ({', '.join(existing_items)}): account for roof space, grid registration, and main fuse load in system design.",
            existing_refs,
        )

    # 6. Heat pump outdoor distance / neighbour noise risk
    dist_ids = _find_item_ids(checklist, "neighbouring buildings", hidden=hidden)
    close_dist = False
    for _b, _s, item in _iter_visible_items(checklist, hidden):
        if item["id"] in dist_ids and any(
            "< 5" in t or "5-10" in t for t in _selected_option_texts(item)
        ):
            close_dist = True
    close_photo = any(_NEIGHBOUR_CLOSE_RE.search(blob) for _p, blob in photo_blobs)
    if close_dist or close_photo:
        outdoor_ids = dist_ids + _find_item_ids(checklist, "heat pump location outdoors", hidden=hidden)
        add_flag(
            "risk",
            "Close distance to neighbouring building (< 10 m / narrow passage): verify heat pump acoustic/noise compliance and airflow clearance.",
            outdoor_ids,
        )

    # 7. Hot water without storage tank (combi boiler / instantaneous only)
    hw_ids = _find_item_ids(checklist, "how is hot water supplied", hidden=hidden)
    hw_no_tank = False
    for _b, _s, item in _iter_visible_items(checklist, hidden):
        if item["id"] in hw_ids:
            opts = [t.lower() for t in _selected_option_texts(item)]
            if opts and any("instantaneous" in o for o in opts) and not any("tank" in o for o in opts):
                hw_no_tank = True
    combi_photo = any(_COMBI_NO_TANK_RE.search(blob) for _p, blob in photo_blobs)
    if hw_no_tank or combi_photo:
        add_flag(
            "risk",
            "No existing hot-water storage tank (combi boiler / instantaneous heater only): heat pump installation will likely require a new hot water tank.",
            hw_ids + _find_item_ids(checklist, "current heating system", "more information about the hot water", hidden=hidden),
        )

    # 8. Narrow access or low ceiling for heat pump indoor unit
    access_text = transcript_blob + " ; " + " ; ".join(blob for _p, blob in photo_blobs)
    if _ACCESS_CLEARANCE_RE.search(access_text):
        access_ids = _find_item_ids(checklist, "narrowest and lowest passage", "anything else noticeable", hidden=hidden)
        add_flag(
            "risk",
            "Tight delivery access or low boiler-room ceiling detected: verify clearance for indoor unit and buffer tank (a lower-height tank may be required).",
            access_ids,
        )

    # 9. Heritage / listed building risk
    heritage_ids = _find_item_ids(checklist, "heritage protection", "listed", hidden=hidden)
    heritage_yes = any(
        any(t.lower() == "yes" for t in _selected_option_texts(item))
        for _b, _s, item in _iter_visible_items(checklist, hidden)
        if item["id"] in heritage_ids
    )
    if heritage_yes or any(_HERITAGE_RE.search(blob) for _p, blob in photo_blobs):
        add_flag(
            "risk",
            "Potential heritage-listed building (Denkmalschutz / half-timbered facade): check local monument-protection approval before planning PV.",
            heritage_ids + _find_item_ids(checklist, "roof surface", hidden=hidden),
        )

    # 10. Scaffolding obstruction
    scaff_ids = _find_item_ids(checklist, "scaffolding", hidden=hidden)
    scaff_no = any(
        any(t.lower() == "no" for t in _selected_option_texts(item))
        for _b, _s, item in _iter_visible_items(checklist, hidden)
        if item["id"] in scaff_ids and item.get("type") == "Radio"
    )
    if scaff_no or any(_SCAFFOLDING_BLOCKED_RE.search(blob) for _p, blob in photo_blobs):
        add_flag(
            "risk",
            "Scaffolding access constraint detected (conservatory, slope, or street permit needed): review scaffolding plan before installation.",
            scaff_ids,
        )

    # 11. Conflict flags (one per item with status == "conflict")
    for _b, _s, item in _iter_visible_items(checklist, hidden):
        res = item.get("result")
        if res and res.get("status") == "conflict":
            note = res.get("note") or f"Conflicting evidence for '{item.get('title')}'."
            add_flag("conflict", f"{item.get('title')}: {note}", [item["id"]])

    # 12. Unusable photo quality flags
    bad_photos = [p for p in photo_results if p.get("quality") and p["quality"] != "ok"]
    if bad_photos:
        affected_ids: list[str] = []
        descriptions = []
        for p in bad_photos:
            descriptions.append(f"{p['file']} ({p['quality']})")
            for slot_id in p.get("slots", []):
                iid = _item_id_for_slot(checklist, slot_id)
                if iid and iid not in hidden:
                    affected_ids.append(iid)
        affected_ids.extend(_find_item_ids(checklist, "photo quality check", hidden=hidden))
        add_flag(
            "missing",
            f"Unusable photo quality detected ({', '.join(descriptions)}): retake required.",
            affected_ids,
        )

    # 13. Missing required answers & missing required photos (skip hidden conditional items)
    solar_thermal_no = any(
        item.get("type") == "Radio"
        and "solar thermal" in item.get("title", "").lower()
        and any(t.lower() == "no" for t in _selected_option_texts(item))
        for _b, _s, item in _iter_visible_items(checklist, hidden)
    )
    missing_field_titles: list[str] = []
    missing_field_ids: list[str] = []
    missing_photo_titles: list[str] = []
    missing_photo_ids: list[str] = []

    for _b, _s, item in _iter_items(checklist):
        if item["id"] in hidden:
            continue
        res = item.get("result")
        if not res:
            continue
        itype = item.get("type")
        if itype == "Image":
            if solar_thermal_no and "solar thermal" in item.get("title", "").lower():
                continue
            req_parts = [p for p in item.get("parts", []) if p.get("required")]
            val = res.get("value") or {}
            empty_req = [p for p in req_parts if not val.get(p["id"])]
            if empty_req:
                missing_photo_ids.append(item["id"])
                missing_photo_titles.extend(p.get("title") or item.get("title", "") for p in empty_req)
        elif itype in ("Radio", "Freetext") and item.get("required") and res.get("status") == "missing":
            missing_field_ids.append(item["id"])
            missing_field_titles.append(item.get("title", item["id"]))
        elif itype == "Checkbox" and res.get("status") == "missing":
            if any(p.get("required") for p in item.get("parts", [])):
                missing_field_ids.append(item["id"])
                missing_field_titles.append(item.get("title", item["id"]))

    if missing_field_ids:
        preview = ", ".join(missing_field_titles[:5])
        suffix = f" (+{len(missing_field_titles) - 5} more)" if len(missing_field_titles) > 5 else ""
        add_flag(
            "missing",
            f"Missing required checklist answers: {preview}{suffix}.",
            missing_field_ids,
        )

    if missing_photo_ids:
        preview = ", ".join(missing_photo_titles[:5])
        suffix = f" (+{len(missing_photo_titles) - 5} more)" if len(missing_photo_titles) > 5 else ""
        add_flag(
            "missing",
            f"Missing required site-visit photos: {preview}{suffix}.",
            missing_photo_ids,
        )

    return flags
