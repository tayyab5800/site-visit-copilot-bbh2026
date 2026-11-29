import re
from typing import Any

from server.pipeline.concepts import heuristic_checklist_concepts

_GRID_BLOCK_RE = re.compile(r"\b(grid|netz|registration|anmeld\w*|evu|vnb)\b", re.IGNORECASE)
_GRID_KEY_FIELD_RE = re.compile(
    r"(meter\s+number|meter\s+location|zähler(?:nummer|standort)|§\s*14a|\b14a\b|date\s+of\s+birth|geburtsdatum)",
    re.IGNORECASE,
)
_POA_RE = re.compile(r"(power\s+of\s+attorney|vollmacht)", re.IGNORECASE)
_METER_PHOTO_RE = re.compile(r"(meter\s*(?:1\.8\.0|2\.8\.0)|zähler(?:stand|foto))", re.IGNORECASE)

_PLANNING_SEGMENT_RE = re.compile(
    r"(roof|dach|heat\s*pump|wärmepumpe|technical\s+feasibility|meter\s+cabinet|zählerschrank|building|gebäude)",
    re.IGNORECASE,
)
_PLANNING_NON_TECH_RE = re.compile(r"(competing\s+offer|wishes|when\s+should|timeline|ownership)", re.IGNORECASE)

_FLAG_CABINET_RE = re.compile(r"meter\s+cabinet|zählerschrank", re.IGNORECASE)
_FLAG_SCAFFOLDING_RE = re.compile(r"scaffolding|gerüst", re.IGNORECASE)
_FLAG_ACCESS_RE = re.compile(r"tight\s+delivery\s+access|low\s+ceiling|stairs|einbring", re.IGNORECASE)
_FLAG_HOT_WATER_RE = re.compile(r"hot[-\s]?water|warmwasser|instantaneous|durchlauferhitzer", re.IGNORECASE)
_FLAG_ASBESTOS_RE = re.compile(r"asbest|eternit|fibre\s+cement|fiber\s+cement", re.IGNORECASE)
_FLAG_NOISE_RE = re.compile(r"neighbou?r|noise|schall|abstand", re.IGNORECASE)
_FLAG_ROOF_OBSTACLE_RE = re.compile(r"roof\s+obstacles|shading|tile\s+condition|verschattung", re.IGNORECASE)
_FLAG_MAIN_FUSE_RE = re.compile(r"main\s+fuse|hausanschluss|\bhak\b", re.IGNORECASE)


def _clean_label(text: str) -> str:
    without_parens = re.sub(r"\s*\([^)]*\)", "", text)
    return re.sub(r"\s+", " ", without_parens).strip().rstrip("?:.")


def _photo_label(slot_title: str, *, retake: bool = False) -> str:
    base = _clean_label(slot_title)
    if not base:
        return "clear site photo" if retake else "site photo"
    has_photo = "photo" in base.lower() or "foto" in base.lower()
    if retake:
        return f"clear {base}" if has_photo else f"clear {base} photo"
    return base if has_photo else f"{base} photo"


def _add_entry(
    entries: list[dict[str, Any]],
    *,
    label: str,
    reason: str,
    status: str,
    item_ids: list[str] | None = None,
) -> None:
    clean_label = label.strip()
    if not clean_label:
        return
    key = clean_label.lower()
    ids = list(dict.fromkeys(iid for iid in (item_ids or []) if isinstance(iid, str) and iid))
    for existing in entries:
        if existing["label"].lower() == key:
            for iid in ids:
                if iid not in existing["itemIds"]:
                    existing["itemIds"].append(iid)
            if status == "blocked":
                existing["status"] = "blocked"
            return
    entries.append(
        {
            "label": clean_label,
            "reason": reason.strip(),
            "status": status,
            "itemIds": ids,
        }
    )


def _step_status(entries: list[dict[str, Any]]) -> str:
    if any(e["status"] == "blocked" for e in entries):
        return "blocked"
    if any(e["status"] == "warn" for e in entries):
        return "warn"
    return "ready"


def _step_summary(team_label: str, status: str, entries: list[dict[str, Any]]) -> str:
    n = len(entries)
    if n == 0:
        return "Ready to start"
    blockers = sum(1 for e in entries if e["status"] == "blocked")
    warnings = sum(1 for e in entries if e["status"] == "warn")
    if team_label == "Offer":
        return f"{n} cost/scope item{'s' if n != 1 else ''} to include"
    if team_label == "Homeowner":
        return f"{n} item{'s' if n != 1 else ''} to request"
    if blockers and warnings:
        return f"{blockers} blocker{'s' if blockers != 1 else ''}, {warnings} warning{'s' if warnings != 1 else ''}"
    if blockers:
        return f"{blockers} blocker{'s' if blockers != 1 else ''}"
    return f"{warnings} warning{'s' if warnings != 1 else ''}"


def _choice_selected_parts(item: dict[str, Any]) -> set[str]:
    res = item.get("result") or {}
    val = res.get("value")
    if isinstance(val, str) and val:
        return {val}
    if isinstance(val, list):
        return {v for v in val if isinstance(v, str) and v}
    return set()


def compute_handoff(
    checklist: dict[str, Any],
    photo_results: list[dict[str, Any]],
    flags: list[dict[str, Any]],
    *,
    concept_map: dict[str, Any] | None = None,
    hidden_item_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Compute the 5-team 'Who can start now' handoff rows from resolved checklist, flags, and concept map."""
    concepts = concept_map if concept_map is not None else heuristic_checklist_concepts(checklist)
    hidden = hidden_item_ids or set()

    visible_rows: list[tuple[str, str, dict[str, Any]]] = []
    items_by_id: dict[str, dict[str, Any]] = {}
    slot_info: dict[str, tuple[str, str]] = {}  # part_id -> (item_id, part_title)
    for block in checklist.get("blocks", []):
        bname = str(block.get("name") or "")
        for seg in block.get("segments", []):
            sname = str(seg.get("name") or "")
            for item in seg.get("items", []):
                iid = str(item.get("id") or "")
                if not iid or iid in hidden:
                    continue
                visible_rows.append((bname, sname, item))
                items_by_id[iid] = item
                if item.get("type") == "Image":
                    for part in item.get("parts", []):
                        pid = str(part.get("id") or "")
                        if pid:
                            slot_info[pid] = (iid, str(part.get("title") or item.get("title") or ""))

    # Determine whether solar thermal is explicitly answered "No" so its photo slot is skipped.
    st_c = concepts.get("solar_thermal") or {}
    st_no = False
    for iid in st_c.get("item_ids", []):
        it = items_by_id.get(iid)
        if it and _choice_selected_parts(it) & set(st_c.get("no_part_ids", [])):
            st_no = True
    st_photo_ids = set((concepts.get("photo_slot_items") or {}).get("solar_thermal", []))

    # Map bad quality photos to their affected slot/item IDs.
    bad_photos_by_item: dict[str, list[tuple[str, str]]] = {}  # item_id -> [(slot_title, quality)]
    bad_photos = [p for p in photo_results if p.get("quality") and p["quality"] != "ok"]
    for p in bad_photos:
        q = str(p["quality"])
        for sid in p.get("slots", []):
            if sid in slot_info:
                iid, stitle = slot_info[sid]
                bad_photos_by_item.setdefault(iid, []).append((stitle, q))

    # --- 1. PLANNING ---
    planning_entries: list[dict[str, Any]] = []
    planning_concept_ids: set[str] = set()
    for key in (
        "tile_type",
        "heritage",
        "existing_pv",
        "solar_thermal",
        "hot_water",
        "neighbour_distance",
        "access_passage",
        "boiler_room_notes",
        "meter_cabinet_replacement",
    ):
        planning_concept_ids.update((concepts.get(key) or {}).get("item_ids", []))
    slot_items = concepts.get("photo_slot_items") or {}
    for skey in ("roof_cover", "roof_exclude", "roof_tile", "hp_indoor", "hp_outdoor", "meter_cabinet", "heating_system"):
        planning_concept_ids.update(slot_items.get(skey, []))
    if not st_no:
        planning_concept_ids.update(st_photo_ids)

    for bname, sname, item in visible_rows:
        iid = item["id"]
        res = item.get("result")
        if not res:
            continue
        if _GRID_BLOCK_RE.search(bname):
            # Keep existing_pv in Planning if mapped, otherwise grid block items belong to Grid registration.
            if iid not in set((concepts.get("existing_pv") or {}).get("item_ids", [])):
                continue
        itype = item.get("type")
        title = str(item.get("title") or iid)
        in_planning_scope = iid in planning_concept_ids or (
            bool(_PLANNING_SEGMENT_RE.search(f"{bname} {sname}"))
            and not _PLANNING_NON_TECH_RE.search(title)
            and itype in ("Image", "Radio", "Freetext", "Checkbox")
        )
        if not in_planning_scope:
            continue

        if itype == "Image":
            if st_no and iid in st_photo_ids:
                continue
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            for part in item.get("parts", []):
                if part.get("required") and not val.get(part.get("id")):
                    _add_entry(
                        planning_entries,
                        label=_photo_label(str(part.get("title") or title)),
                        reason="Missing required planning photo",
                        status="blocked",
                        item_ids=[iid],
                    )
            for stitle, q in bad_photos_by_item.get(iid, []):
                _add_entry(
                    planning_entries,
                    label=f"{_photo_label(stitle)} ({q})",
                    reason=f"Photo has {q} — retake required",
                    status="blocked",
                    item_ids=[iid],
                )
        else:
            status = res.get("status")
            is_req = bool(item.get("required")) or any(bool(p.get("required")) for p in item.get("parts", []))
            if status == "missing" and is_req:
                _add_entry(
                    planning_entries,
                    label=_clean_label(title),
                    reason="Missing required planning answer",
                    status="blocked",
                    item_ids=[iid],
                )
            elif status == "conflict":
                _add_entry(
                    planning_entries,
                    label=_clean_label(title),
                    reason="Conflicting evidence — confirm before planning",
                    status="blocked",
                    item_ids=[iid],
                )

    for fl in flags:
        if fl.get("level") == "risk" and _FLAG_ROOF_OBSTACLE_RE.search(str(fl.get("text") or "")):
            _add_entry(
                planning_entries,
                label="Roof obstacles / shading",
                reason=str(fl.get("text") or ""),
                status="warn",
                item_ids=list(fl.get("itemIds") or []),
            )

    # --- 2. OFFER ---
    offer_entries: list[dict[str, Any]] = []
    cab_c = concepts.get("meter_cabinet_replacement") or {}
    cab_yes_ids = [
        iid
        for iid in cab_c.get("item_ids", [])
        if iid in items_by_id and (_choice_selected_parts(items_by_id[iid]) & set(cab_c.get("yes_part_ids", [])))
    ]
    cab_risk_flags = [fl for fl in flags if fl.get("level") == "risk" and _FLAG_CABINET_RE.search(str(fl.get("text") or ""))]
    if cab_yes_ids or cab_risk_flags:
        ref_ids = cab_yes_ids + [iid for fl in cab_risk_flags for iid in (fl.get("itemIds") or [])]
        _add_entry(
            offer_entries,
            label="Meter cabinet replacement",
            reason="Extra cost: include new meter cabinet in offer",
            status="warn",
            item_ids=ref_ids,
        )

    scaff_c = concepts.get("scaffolding") or {}
    scaff_no_ids = [
        iid
        for iid in scaff_c.get("item_ids", [])
        if iid in items_by_id and (_choice_selected_parts(items_by_id[iid]) & set(scaff_c.get("no_part_ids", [])))
    ]
    scaff_flags = [fl for fl in flags if fl.get("level") == "risk" and _FLAG_SCAFFOLDING_RE.search(str(fl.get("text") or ""))]
    if scaff_no_ids or scaff_flags:
        ref_ids = scaff_no_ids + [iid for fl in scaff_flags for iid in (fl.get("itemIds") or [])]
        _add_entry(
            offer_entries,
            label="Scaffolding constraint",
            reason="Extra cost: special scaffolding or permit needed",
            status="warn",
            item_ids=ref_ids,
        )

    for fl in flags:
        lvl = fl.get("level")
        txt = str(fl.get("text") or "")
        iids = list(fl.get("itemIds") or [])
        if lvl == "risk":
            if _FLAG_ACCESS_RE.search(txt):
                _add_entry(
                    offer_entries,
                    label="Compact indoor unit / lower buffer tank",
                    reason="Tight delivery clearance — price compact unit or tank",
                    status="warn",
                    item_ids=iids,
                )
            elif _FLAG_HOT_WATER_RE.search(txt):
                _add_entry(
                    offer_entries,
                    label="New hot-water storage tank",
                    reason="Instantaneous heater only — include storage tank in offer",
                    status="warn",
                    item_ids=iids,
                )
            elif _FLAG_ASBESTOS_RE.search(txt):
                _add_entry(
                    offer_entries,
                    label="Asbestos roof remediation / exclusion",
                    reason="Corrugated fibre cement roof — exclude area or add remediation cost",
                    status="warn",
                    item_ids=iids,
                )

    # --- 3. GRID REGISTRATION ---
    grid_entries: list[dict[str, Any]] = []
    grid_field_item_ids: set[str] = set()
    for gkey in ("meter_number", "meter_location", "grid_14a", "date_of_birth", "power_of_attorney"):
        grid_field_item_ids.update((concepts.get(gkey) or {}).get("item_ids", []))
    photo_slots = concepts.get("photo_slots") or {}
    poa_slot_ids = set(photo_slots.get("power_of_attorney", []))
    poa_slot_item_ids = set(slot_items.get("power_of_attorney", []))
    meter_slot_ids = set(photo_slots.get("meter_reading", []))
    meter_slot_item_ids = set(slot_items.get("meter_reading", []))
    hak_slot_item_ids = set(slot_items.get("service_connection_box", []))

    for bname, sname, item in visible_rows:
        iid = item["id"]
        res = item.get("result")
        if not res:
            continue
        in_grid = (
            bool(_GRID_BLOCK_RE.search(bname))
            or iid in grid_field_item_ids
            or iid in poa_slot_item_ids
            or iid in meter_slot_item_ids
            or iid in hak_slot_item_ids
        )
        if not in_grid:
            continue

        itype = item.get("type")
        title = str(item.get("title") or iid)
        if itype == "Image":
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            title_is_poa = bool(_POA_RE.search(title))
            title_is_meter = bool(_METER_PHOTO_RE.search(title))
            for part in item.get("parts", []):
                ptitle = str(part.get("title") or title)
                pid = str(part.get("id") or "")
                part_files = val.get(pid) or []
                part_is_poa = pid in poa_slot_ids or title_is_poa or bool(_POA_RE.search(ptitle))
                part_is_meter = pid in meter_slot_ids or title_is_meter or bool(_METER_PHOTO_RE.search(ptitle))

                if part_is_poa and not part_files:
                    _add_entry(
                        grid_entries,
                        label="Power of attorney",
                        reason="Missing signed power of attorney document/photo",
                        status="blocked",
                        item_ids=[iid],
                    )
                elif part_is_meter and not part_files:
                    _add_entry(
                        grid_entries,
                        label=_photo_label(ptitle),
                        reason="Missing meter photo",
                        status="blocked",
                        item_ids=[iid],
                    )
            for stitle, q in bad_photos_by_item.get(iid, []):
                _add_entry(
                    grid_entries,
                    label=f"{_photo_label(stitle)} ({q})",
                    reason=f"Meter photo has {q} — retake required",
                    status="blocked",
                    item_ids=[iid],
                )
        else:
            status = res.get("status")
            is_grid_key = iid in grid_field_item_ids or bool(_GRID_KEY_FIELD_RE.search(title))
            if status == "missing" and is_grid_key:
                _add_entry(
                    grid_entries,
                    label=_clean_label(title),
                    reason="Missing grid registration field",
                    status="blocked",
                    item_ids=[iid],
                )
            elif status == "conflict" and is_grid_key:
                _add_entry(
                    grid_entries,
                    label=_clean_label(title),
                    reason="Conflicting grid registration value",
                    status="blocked",
                    item_ids=[iid],
                )

    for fl in flags:
        if fl.get("level") == "risk" and _FLAG_MAIN_FUSE_RE.search(str(fl.get("text") or "")):
            _add_entry(
                grid_entries,
                label="Main fuse / grid load capacity",
                reason=str(fl.get("text") or ""),
                status="warn",
                item_ids=list(fl.get("itemIds") or []),
            )

    # --- 4. INSTALL CREW ---
    crew_entries: list[dict[str, Any]] = []
    for fl in flags:
        if fl.get("level") != "risk":
            continue
        txt = str(fl.get("text") or "")
        iids = list(fl.get("itemIds") or [])
        if _FLAG_ASBESTOS_RE.search(txt):
            _add_entry(
                crew_entries,
                label="Asbestos roof hazard",
                reason=txt,
                status="blocked",
                item_ids=iids,
            )
        elif _FLAG_ACCESS_RE.search(txt):
            _add_entry(
                crew_entries,
                label="Tight delivery access / clearance",
                reason=txt,
                status="warn",
                item_ids=iids,
            )
        elif _FLAG_SCAFFOLDING_RE.search(txt):
            _add_entry(
                crew_entries,
                label="Scaffolding setup hazard",
                reason=txt,
                status="warn",
                item_ids=iids,
            )
        elif _FLAG_NOISE_RE.search(txt):
            _add_entry(
                crew_entries,
                label="Neighbour noise / clearance",
                reason=txt,
                status="warn",
                item_ids=iids,
            )

    # --- 5. HOMEOWNER (exact items Ask-the-homeowner SMS requests) ---
    homeowner_entries: list[dict[str, Any]] = []
    for p in bad_photos:
        q = str(p["quality"])
        slots = [s for s in (p.get("slots") or []) if isinstance(s, str)]
        matched = [(slot_info[s][0], slot_info[s][1]) for s in slots if s in slot_info]
        if matched:
            stitle = matched[0][1]
            ref_ids = [iid for iid, _ in matched]
        else:
            stitle = ""
            ref_ids = []
        _add_entry(
            homeowner_entries,
            label=_photo_label(stitle, retake=True),
            reason=f"Photo has {q} — ask homeowner for a clear retake",
            status="blocked",
            item_ids=ref_ids,
        )

    for _b, _s, item in visible_rows:
        iid = item["id"]
        res = item.get("result")
        if not res:
            continue
        itype = item.get("type")
        title = str(item.get("title") or iid)
        if itype == "Image":
            if st_no and iid in st_photo_ids:
                continue
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            for part in item.get("parts", []):
                if part.get("required") and not val.get(part.get("id")):
                    _add_entry(
                        homeowner_entries,
                        label=_photo_label(str(part.get("title") or title)),
                        reason="Missing required photo",
                        status="blocked",
                        item_ids=[iid],
                    )
        elif itype in ("Radio", "Freetext") and item.get("required") and res.get("status") == "missing":
            _add_entry(
                homeowner_entries,
                label=_clean_label(title),
                reason="Missing required answer",
                status="blocked",
                item_ids=[iid],
            )
        elif itype == "Checkbox" and res.get("status") == "missing":
            if any(p.get("required") for p in item.get("parts", [])):
                _add_entry(
                    homeowner_entries,
                    label=_clean_label(title),
                    reason="Missing required answer",
                    status="blocked",
                    item_ids=[iid],
                )

    raw_steps = [
        ("planning", 1, "Planning", planning_entries),
        ("offer", 2, "Offer", offer_entries),
        ("grid", 3, "Grid registration", grid_entries),
        ("crew", 4, "Install crew", crew_entries),
        ("homeowner", 5, "Homeowner", homeowner_entries),
    ]
    rows: list[dict[str, Any]] = []
    for team_key, num, label, entries in raw_steps:
        st = _step_status(entries)
        all_item_ids = list(
            dict.fromkeys(iid for e in entries for iid in (e.get("itemIds") or []) if iid)
        )
        notes = [f"{e['label']}: {e['reason']}" if e.get("reason") else e["label"] for e in entries]
        rows.append(
            {
                "team": team_key,
                "label": label,
                "step": num,
                "status": st,
                "count": len(entries),
                "summary": _step_summary(label, st, entries),
                "itemIds": all_item_ids,
                "notes": notes,
                "items": entries,
            }
        )
    return rows
