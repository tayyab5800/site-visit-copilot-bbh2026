import argparse
import json
import time
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from server.pipeline.concepts import heuristic_checklist_concepts, load_cached_concepts
from server.pipeline.photos import REPO_ROOT, _load_dotenv_if_needed

logger = logging.getLogger("pipeline.rules")

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_CACHE_PATH = REPO_ROOT / "data" / ".cache" / "tavily_sources" / "v1.json"

RULE_SOURCE_QUERIES: dict[str, str] = {
    "meter_cabinet": "VDE-AR-N 4100 Zählerschrank Photovoltaik Wärmepumpe Nachrüstung",
    "asbestos": "TRGS 519 Asbest Wellzementdach Photovoltaik Montage Verbot",
    "main_fuse": "Hausanschlusskasten 35 A Absicherung Wärmepumpe Wallbox Leistungserhöhung",
    "roof_obstacles": "Photovoltaik Verschattung Dachgaube Baum Ertragsminderung",
    "existing_systems": "Bestandsanlage Photovoltaik Solarthermie Erweiterung Wärmepumpe",
    "neighbour_distance": "TA Lärm Wärmepumpe Schallschutz Abstand Nachbar Aufstellung",
    "hot_water": "Wärmepumpe Warmwasserspeicher Durchlauferhitzer Umstellung",
    "access_clearance": "Wärmepumpe Inneneinheit Aufstellraum Türbreite Deckenhöhe Einbringung",
    "heritage": "Denkmalschutz Photovoltaik Genehmigung Solarpflicht",
    "scaffolding": "Photovoltaik Montage Gerüst Pflicht Arbeitsschutz",
}

_TAVILY_MEM_CACHE: dict[str, str] | None = None
# Topics whose live lookup just failed are not retried for a while, so an offline venue never slows resolve.
_TAVILY_RETRY_AFTER_S = 600.0
_TAVILY_FAILED_UNTIL: dict[str, float] = {}


def _load_tavily_cache() -> dict[str, str]:
    """Cached source URLs; the cache always lives at the fixed TAVILY_CACHE_PATH."""
    global _TAVILY_MEM_CACHE
    if _TAVILY_MEM_CACHE is not None:
        return _TAVILY_MEM_CACHE
    data: dict[str, str] = {}
    if TAVILY_CACHE_PATH.is_file():
        try:
            raw = json.loads(TAVILY_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {
                    str(k): str(v)
                    for k, v in raw.items()
                    if isinstance(v, str) and v.startswith("https://")
                }
        except (OSError, json.JSONDecodeError):
            data = {}
    _TAVILY_MEM_CACHE = data
    return data


def _save_tavily_cache(data: dict[str, str]) -> None:
    global _TAVILY_MEM_CACHE
    TAVILY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TAVILY_CACHE_PATH.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _TAVILY_MEM_CACHE = dict(data)


def _fetch_tavily_url(query: str, api_key: str, *, timeout_s: float = 5.0) -> str | None:
    payload = json.dumps(
        {
            "query": query,
            "search_depth": "basic",
            "max_results": 3,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TAVILY_SEARCH_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    for item in parsed.get("results", []):
        url = str(item.get("url") or "").strip()
        if url.startswith("https://"):
            return url
    return None


def lookup_rule_source(
    topic: str,
    *,
    allow_live: bool = True,
) -> str | None:
    """Return a cached Tavily reference URL for a domain risk rule topic."""
    query = RULE_SOURCE_QUERIES.get(topic)
    if not query:
        return None
    cache = _load_tavily_cache()
    if topic in cache:
        return cache[topic]
    if not allow_live or time.monotonic() < _TAVILY_FAILED_UNTIL.get(topic, 0.0):
        return None

    _load_dotenv_if_needed()
    api_key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        url = _fetch_tavily_url(query, api_key)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        _TAVILY_FAILED_UNTIL[topic] = time.monotonic() + _TAVILY_RETRY_AFTER_S
        logger.debug("tavily lookup skipped for %s (%s)", topic, type(exc).__name__)
        return None
    if url:
        cache[topic] = url
        _save_tavily_cache(cache)
        logger.info("tavily cached source for %s -> %s", topic, url)
    return url


def warm_tavily_sources(*, force: bool = False) -> dict[str, str]:
    """Populate the local Tavily source URL cache for all domain risk rule topics."""
    _load_dotenv_if_needed()
    api_key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is not set; add it to .env or environment.")
    cache = {} if force else dict(_load_tavily_cache())
    for topic, query in RULE_SOURCE_QUERIES.items():
        if topic in cache and not force:
            continue
        url = _fetch_tavily_url(query, api_key)
        if url:
            cache[topic] = url
            logger.info("tavily %s -> %s", topic, url)
    _save_tavily_cache(cache)
    return cache

# Keyword patterns for Reonic domain rules (matched against photo shows/facts and transcript facts).
_ASBESTOS_RE = re.compile(
    r"\b(asbest\w*|welleternit|eternit|corrugated\s+fib(?:re|er)\s+cement|fib(?:re|er)\s+cement\s+roof)\b",
    re.IGNORECASE,
)
_OLD_CABINET_RE = re.compile(
    r"\b(wooden\s+back\w*|wooden\s+board|holzplatte|screw[-\s]?in\s+fus\w*|screw\s+fus\w*|schraubsicherung\w*|diazed|"
    r"old\s+meter\s+(?:cabinet|installation)|old\s+(?:wooden\s+)?(?:electrical\s+)?distribution\s+panel|"
    r"cabinet\s+has\s+to\s+go|zählerschrank[^\n]{0,30}(?:neu|erneuert|getauscht)|"
    r"replacement\s+of\s+meter\s+cabinet\s+required|completely\s+new\s+meter\s+cabinet|"
    r"no\s+(?:free|spare)\s+(?:meter\s+)?space|no\s+room\s+for\s+the\s+pv)\b",
    re.IGNORECASE,
)
_LOW_FUSE_THREE_PHASE_RE = re.compile(r"\b3\s*[x×]\s*(25|32|35|40)\s*a\b", re.IGNORECASE)
_LOW_FUSE_SINGLE_RE = re.compile(r"\bmain\s+fuse[^\n]{0,30}\b(25|32|35|40)\s*a\b", re.IGNORECASE)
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
_LOW_CEILING_RE = re.compile(
    r"\b(low\s+(?:boiler\s+room\s+)?ceiling|ceiling\s+(?:height\s+)?(?:is\s+)?(?:1\.\d\d|2\.0[0-8])\s*m|"
    r"20[0-8]\s*cm|lower\s+(?:buffer\s+)?tank|steep\s+stairs|kitchen\s+cupboard)\b",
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

# Passage measurement extraction patterns (EN + DE; width < 80 cm or height < 2.00 m).
_PAIR_DIM_RE = re.compile(
    r"(?P<w>\d+(?:[.,]\d+)?)\s*(?P<wu>cm|m)?\s*(?:(?:wide|breit)\s*)?(?:x|×|\bby\b|\bmal\b)\s*"
    r"(?P<h>\d+(?:[.,]\d+)?)\s*(?P<hu>cm|m)(?:\s*(?:high|hoch))?",
    re.IGNORECASE,
)
_WIDTH_BEFORE_RE = re.compile(
    r"(?P<val>\d+(?:[.,]\d+)?)\s*(?P<unit>cm|m)\s*(?:(?:clear|lichte)\s+)?(?:wide|width|breit\w*)\b",
    re.IGNORECASE,
)
_WIDTH_AFTER_RE = re.compile(
    r"\b(?:(?:clear|lichte)\s+)?(?:width|breite|narrow(?:est)?\s+(?:door|passage|stair\w*)|(?:keller)?tür|durchgang)\b"
    r"[^.;,\n]{0,30}?(?P<val>\d+(?:[.,]\d+)?)\s*(?P<unit>cm|m)\b",
    re.IGNORECASE,
)
_HEIGHT_BEFORE_RE = re.compile(
    r"(?P<val>\d+(?:[.,]\d+)?)\s*(?P<unit>cm|m)\s*(?:(?:clear|lichte)\s+)?(?:high|height|clearance|headroom|hoch|höhe|durchgangshöhe)\b",
    re.IGNORECASE,
)
_HEIGHT_AFTER_RE = re.compile(
    r"\b(?:height|clearance|headroom|lowest(?:\s+\w+){0,2}|underside|vault|beam|ceiling|archway|lintel|"
    r"höhe|durchgangshöhe|niedrigst\w*|unterkante|balken|decke|gewölbe)\b"
    r"[^.;,\n]{0,45}?(?P<val>\d+(?:[.,]\d+)?)\s*(?P<unit>cm|m)\b",
    re.IGNORECASE,
)


def _to_cm(val_str: str, unit: str | None) -> float:
    num = float(val_str.replace(",", "."))
    u = (unit or "").lower()
    if u == "m":
        return num * 100.0
    if u == "cm":
        return num
    # Infer unit when omitted on the first value of a pair (e.g. "72 x 192 cm" vs "0.72 x 1.92 m")
    return num * 100.0 if num < 4.0 else num


def extract_tight_passage_measurements(text: str) -> list[str]:
    """Return formatted tight passage measurements (width < 80 cm or height < 2.00 m)."""
    widths_cm: list[float] = []
    heights_cm: list[float] = []

    for m in _PAIR_DIM_RE.finditer(text):
        w_cm = _to_cm(
            m.group("w"),
            m.group("wu") or (m.group("hu") if float(m.group("w").replace(",", ".")) >= 10 else None),
        )
        h_cm = _to_cm(m.group("h"), m.group("hu"))
        if 30.0 <= w_cm < 80.0:
            widths_cm.append(w_cm)
        if 100.0 <= h_cm < 200.0:
            heights_cm.append(h_cm)

    for pattern in (_WIDTH_BEFORE_RE, _WIDTH_AFTER_RE):
        for m in pattern.finditer(text):
            w_cm = _to_cm(m.group("val"), m.group("unit"))
            if 30.0 <= w_cm < 80.0:
                widths_cm.append(w_cm)

    for pattern in (_HEIGHT_BEFORE_RE, _HEIGHT_AFTER_RE):
        for m in pattern.finditer(text):
            h_cm = _to_cm(m.group("val"), m.group("unit"))
            if 100.0 <= h_cm < 200.0:
                heights_cm.append(h_cm)

    findings: list[str] = []
    for w in sorted(set(round(x, 1) for x in widths_cm)):
        label = f"{int(w)} cm" if w.is_integer() else f"{w:g} cm"
        findings.append(f"{label} width")
    for h in sorted(set(round(x, 1) for x in heights_cm)):
        findings.append(f"{h / 100.0:.2f} m clearance")
    return findings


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


def _visible_concept_items(
    visible_items: list[tuple[str, str, dict[str, Any]]],
    concept_item_ids: list[str],
) -> list[dict[str, Any]]:
    wanted = set(concept_item_ids)
    return [item for _b, _s, item in visible_items if item["id"] in wanted]


def _visible_slot_items(
    concepts: dict[str, Any],
    slot_keys: tuple[str, ...],
    hidden: set[str],
) -> list[str]:
    slot_items = concepts.get("photo_slot_items") or {}
    out: list[str] = []
    for key in slot_keys:
        for iid in slot_items.get(key, []):
            if iid not in hidden and iid not in out:
                out.append(iid)
    return out


def _selected_part_ids(item: dict[str, Any]) -> list[str]:
    res = item.get("result")
    if not res:
        return []
    val = res.get("value")
    valid = {p["id"] for p in item.get("parts", [])}
    if isinstance(val, str):
        return [val] if val in valid else []
    if isinstance(val, list):
        return [v for v in val if isinstance(v, str) and v in valid]
    return []


def _choice_answer_state(
    items: list[dict[str, Any]],
    unsure_part_ids: set[str],
) -> tuple[bool, set[str], list[dict[str, Any]]]:
    """Return (is_answered, selected_part_ids, evidence). Uncertain/'Not sure' options count as unanswered."""
    selected: set[str] = set()
    ev: list[dict[str, Any]] = []
    for item in items:
        res = item.get("result")
        if not res or res.get("status") == "missing":
            continue
        decisive = [pid for pid in _selected_part_ids(item) if pid not in unsure_part_ids]
        if decisive:
            selected.update(decisive)
            ev.extend(res.get("evidence", []))
    return (bool(selected), selected, ev)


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


def _matching_transcript_evidence(
    transcript_facts: list[dict[str, Any]],
    pattern: re.Pattern[str],
) -> list[dict[str, Any]]:
    ev: list[dict[str, Any]] = []
    for f in transcript_facts:
        blob = " ; ".join(
            str(x) for x in (f.get("fact", ""), f.get("proposed_text") or "", f.get("note") or "")
        )
        if pattern.search(blob):
            ev.extend(f.get("evidence", []))
    return ev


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


def evaluate_domain_rules(
    checklist: dict[str, Any],
    photo_results: list[dict[str, Any]],
    transcript_facts: list[dict[str, Any]],
    *,
    hidden_item_ids: set[str] | None = None,
    concept_map: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate site-visit domain rules, conflicts, photo quality, and missing items using concept_map."""
    hidden = hidden_item_ids or set()
    concepts = concept_map or load_cached_concepts(checklist) or heuristic_checklist_concepts(checklist)
    flags: list[dict[str, Any]] = []
    valid_ids = {item["id"] for _b, _s, item in _iter_items(checklist)}
    visible_items = _iter_visible_items(checklist, hidden)

    photo_blobs = _all_photo_text(photo_results)

    def add_flag(
        level: str,
        text: str,
        item_ids: list[str],
        evidence: list[dict[str, Any]] | None = None,
        *,
        topic: str | None = None,
    ) -> None:
        cleaned_ids = [iid for iid in dict.fromkeys(item_ids) if iid in valid_ids and iid not in hidden]
        flag: dict[str, Any] = {
            "level": level,
            "text": text,
            "itemIds": cleaned_ids,
        }
        deduped_ev = _dedupe_evidence(evidence or [])
        if deduped_ev:
            flag["evidence"] = deduped_ev
        if topic:
            src = lookup_rule_source(topic)
            if src:
                flag["source"] = src
        flags.append(flag)

    # 1. Old meter cabinet (highest-cost surprise)
    # Answer decides when set (uncertain options count as unanswered); photo/transcript apply only while unanswered.
    cab_c = concepts.get("meter_cabinet_replacement") or {}
    cab_radios = _visible_concept_items(visible_items, cab_c.get("item_ids", []))
    cab_ref_ids = [it["id"] for it in cab_radios] + _visible_slot_items(concepts, ("meter_cabinet",), hidden)
    cab_answered, cab_parts, cab_ev = _choice_answer_state(cab_radios, set(cab_c.get("unsure_part_ids", [])))
    old_cab_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _OLD_CABINET_RE.search(blob)]
    old_cab_tx_ev = _matching_transcript_evidence(transcript_facts, _OLD_CABINET_RE)

    if cab_answered:
        if cab_parts & set(cab_c.get("yes_part_ids", [])):
            add_flag(
                "risk",
                "Old meter cabinet requires replacement before PV or heat pump connection.",
                cab_ref_ids,
                cab_ev + old_cab_photo_ev + old_cab_tx_ev,
                topic="meter_cabinet",
            )
    elif old_cab_photo_ev or old_cab_tx_ev:
        add_flag(
            "risk",
            "Old meter cabinet detected: full cabinet replacement is likely required before PV or heat pump connection.",
            cab_ref_ids,
            old_cab_photo_ev + old_cab_tx_ev,
            topic="meter_cabinet",
        )

    # 2. Possible asbestos corrugated fibre cement roof (always flag when observed)
    asbestos_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _ASBESTOS_RE.search(blob)]
    asbestos_tx_ev = _matching_transcript_evidence(transcript_facts, _ASBESTOS_RE)
    tile_ids = [iid for iid in (concepts.get("tile_type") or {}).get("item_ids", []) if iid not in hidden]
    if asbestos_photo_ev or asbestos_tx_ev:
        roof_ids = _visible_slot_items(concepts, ("roof_cover", "roof_exclude", "roof_tile"), hidden) + tile_ids
        add_flag(
            "risk",
            "Possible asbestos roof detected: weathered corrugated fibre cement (Eternit) must be inspected and remediated before PV installation.",
            roof_ids,
            asbestos_photo_ev + asbestos_tx_ev,
            topic="asbestos",
        )

    # 3. Main fuse rating / closed service connection box (HAK)
    hak_ids = _visible_slot_items(concepts, ("service_connection_box", "meter_cabinet"), hidden) + [
        it["id"] for it in cab_radios
    ]
    low_fuse_ratings: list[str] = []
    low_fuse_ev: list[dict[str, Any]] = []
    for p, blob in photo_blobs:
        m3 = _LOW_FUSE_THREE_PHASE_RE.search(blob)
        m1 = None if m3 else _LOW_FUSE_SINGLE_RE.search(blob)
        if m3 or m1:
            rating = f"3 x {m3.group(1)} A" if m3 else f"{m1.group(1)} A"
            if rating not in low_fuse_ratings:
                low_fuse_ratings.append(rating)
            low_fuse_ev.append({"kind": "photo", "file": p["file"]})
    if low_fuse_ratings:
        add_flag(
            "risk",
            f"Low main fuse rating visible in service connection box ({', '.join(low_fuse_ratings)}): verify grid load capacity for heat pump and/or wallbox.",
            hak_ids,
            low_fuse_ev,
            topic="main_fuse",
        )
    else:
        closed_hak_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _CLOSED_HAK_RE.search(blob)]
        if closed_hak_ev:
            add_flag(
                "risk",
                "Service connection box main fuse rating is hidden behind a closed cover: verify main fuse amperage before sizing.",
                hak_ids,
                closed_hak_ev,
                topic="main_fuse",
            )

    # 4. Roof obstacles, shading, or damaged tiles
    obstacle_hits: list[str] = []
    obstacle_ev: list[dict[str, Any]] = []
    for p, blob in photo_blobs:
        if any(
            kw in blob.lower()
            for kw in ("roof", "tile", "dormer", "chimney", "skylight", "shading", "tree")
        ):
            matched_here = False
            for label, pattern in _OBSTACLE_PATTERNS:
                if pattern.search(blob):
                    matched_here = True
                    if label not in obstacle_hits:
                        obstacle_hits.append(label)
            if matched_here:
                obstacle_ev.append({"kind": "photo", "file": p["file"]})
    if obstacle_hits:
        roof_ids = _visible_slot_items(concepts, ("roof_cover", "roof_tile"), hidden) + tile_ids
        summary = ", ".join(obstacle_hits[:5])
        add_flag(
            "risk",
            f"Roof obstacles, shading, or tile condition noted ({summary}): check usable PV area, yield impact, and roof repairs.",
            roof_ids,
            obstacle_ev,
            topic="roof_obstacles",
        )

    # 5. Existing systems (Existing PV, solar thermal, EV wallbox)
    existing_items: list[str] = []
    existing_refs: list[str] = []
    existing_ev: list[dict[str, Any]] = []

    pv_c = concepts.get("existing_pv") or {}
    pv_radios = _visible_concept_items(visible_items, pv_c.get("item_ids", []))
    pv_answered, pv_parts, pv_ans_ev = _choice_answer_state(pv_radios, set(pv_c.get("unsure_part_ids", [])))
    pv_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _EXISTING_PV_RE.search(blob)]
    if pv_answered:
        if pv_parts & set(pv_c.get("yes_part_ids", [])):
            existing_items.append("existing PV system")
            existing_refs.extend(it["id"] for it in pv_radios)
            existing_ev.extend(pv_ans_ev + pv_photo_ev)
    elif pv_photo_ev:
        existing_items.append("existing PV array")
        existing_refs.extend([it["id"] for it in pv_radios] + _visible_slot_items(concepts, ("roof_cover",), hidden))
        existing_ev.extend(pv_photo_ev)

    st_c = concepts.get("solar_thermal") or {}
    st_radios = _visible_concept_items(visible_items, st_c.get("item_ids", []))
    st_answered, st_parts, st_ans_ev = _choice_answer_state(st_radios, set(st_c.get("unsure_part_ids", [])))
    st_photo_ev = [
        {"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _EXISTING_SOLAR_THERMAL_RE.search(blob)
    ]
    if st_answered:
        if st_parts & set(st_c.get("yes_part_ids", [])):
            existing_items.append("solar thermal system")
            existing_refs.extend(it["id"] for it in st_radios)
            existing_ev.extend(st_ans_ev + st_photo_ev)
    elif st_photo_ev:
        existing_items.append("solar thermal collectors")
        existing_refs.extend(
            [it["id"] for it in st_radios] + _visible_slot_items(concepts, ("solar_thermal",), hidden)
        )
        existing_ev.extend(st_photo_ev)

    wb_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _EXISTING_WALLBOX_RE.search(blob)]
    if wb_photo_ev:
        existing_items.append("EV wallbox")
        existing_refs.extend(cab_ref_ids)
        existing_ev.extend(wb_photo_ev)

    if existing_items:
        add_flag(
            "risk",
            f"Existing energy hardware detected ({', '.join(existing_items)}): account for roof space, grid registration, and main fuse load in system design.",
            existing_refs,
            existing_ev,
            topic="existing_systems",
        )

    # 6. Heat pump outdoor distance / neighbour noise risk (answer decides when set)
    nd_c = concepts.get("neighbour_distance") or {}
    nd_radios = _visible_concept_items(visible_items, nd_c.get("item_ids", []))
    dist_answered, dist_parts, dist_ev = _choice_answer_state(nd_radios, set(nd_c.get("unsure_part_ids", [])))
    close_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _NEIGHBOUR_CLOSE_RE.search(blob)]
    outdoor_ids = [it["id"] for it in nd_radios] + _visible_slot_items(concepts, ("hp_outdoor",), hidden)
    if dist_answered:
        if dist_parts & set(nd_c.get("close_risk_part_ids", [])):
            add_flag(
                "risk",
                "Close distance to neighbouring building (< 10 m): verify heat pump acoustic/noise compliance and airflow clearance.",
                outdoor_ids,
                dist_ev + close_photo_ev,
                topic="neighbour_distance",
            )
    elif close_photo_ev:
        add_flag(
            "risk",
            "Close distance to neighbouring building (narrow passage): verify heat pump acoustic/noise compliance and airflow clearance.",
            outdoor_ids,
            close_photo_ev,
            topic="neighbour_distance",
        )

    # 7. Hot water without storage tank (answer decides when set)
    hw_c = concepts.get("hot_water") or {}
    hw_items = _visible_concept_items(visible_items, hw_c.get("item_ids", []))
    hw_answered, hw_parts, hw_ev = _choice_answer_state(hw_items, set(hw_c.get("unsure_part_ids", [])))
    combi_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _COMBI_NO_TANK_RE.search(blob)]
    hw_ref_ids = [it["id"] for it in hw_items] + _visible_slot_items(concepts, ("heating_system",), hidden)
    if hw_answered:
        has_inst = bool(hw_parts & set(hw_c.get("instantaneous_part_ids", [])))
        has_tank = bool(hw_parts & set(hw_c.get("tank_part_ids", [])))
        if has_inst and not has_tank:
            add_flag(
                "risk",
                "No existing hot-water storage tank (instantaneous heater only): heat pump installation will likely require a new hot water tank.",
                hw_ref_ids,
                hw_ev + combi_photo_ev,
                topic="hot_water",
            )
    elif combi_photo_ev:
        add_flag(
            "risk",
            "No existing hot-water storage tank (combi boiler / instantaneous heater only): heat pump installation will likely require a new hot water tank.",
            hw_ref_ids,
            combi_photo_ev,
            topic="hot_water",
        )

    # 8. Narrow access or low ceiling for heat pump indoor unit
    passage_ids = [iid for iid in (concepts.get("access_passage") or {}).get("item_ids", []) if iid not in hidden]
    noticeable_ids = [iid for iid in (concepts.get("boiler_room_notes") or {}).get("item_ids", []) if iid not in hidden]
    passage_items = _visible_concept_items(visible_items, passage_ids)
    noticeable_items = _visible_concept_items(visible_items, noticeable_ids)

    passage_values = [
        str(it["result"]["value"]).strip()
        for it in passage_items
        if it.get("result")
        and it["result"].get("status") != "missing"
        and it["result"].get("value")
        and str(it["result"]["value"]).strip().lower() not in ("not sure", "unsicher")
    ]
    passage_ev = [
        ev
        for it in passage_items
        if it.get("result")
        for ev in it["result"].get("evidence", [])
    ]
    noticeable_values = [
        str(it["result"]["value"]).strip()
        for it in noticeable_items
        if it.get("result")
        and it["result"].get("status") != "missing"
        and it["result"].get("value")
        and str(it["result"]["value"]).strip().lower() not in ("not sure", "unsicher")
    ]
    noticeable_ev = [
        ev
        for it in noticeable_items
        if it.get("result")
        for ev in it["result"].get("evidence", [])
    ]

    tight_measurements: list[str] = []
    access_ev: list[dict[str, Any]] = []
    low_ceiling_hit = False

    if passage_values:
        tight_measurements = extract_tight_passage_measurements(" ; ".join(passage_values))
        if tight_measurements:
            access_ev.extend(passage_ev)
    else:
        all_tx = " ; ".join(
            str(x)
            for f in transcript_facts
            for x in (f.get("fact", ""), f.get("proposed_text") or "")
        )
        tight_measurements = extract_tight_passage_measurements(all_tx)
        if tight_measurements:
            for f in transcript_facts:
                blob = f"{f.get('fact', '')} {f.get('proposed_text') or ''}"
                if extract_tight_passage_measurements(blob):
                    access_ev.extend(f.get("evidence", []))

    if noticeable_values:
        if any(_LOW_CEILING_RE.search(v) for v in noticeable_values):
            low_ceiling_hit = True
            access_ev.extend(noticeable_ev)
    else:
        low_tx_ev = _matching_transcript_evidence(transcript_facts, _LOW_CEILING_RE)
        low_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _LOW_CEILING_RE.search(blob)]
        if low_tx_ev or low_photo_ev:
            low_ceiling_hit = True
            access_ev.extend(low_tx_ev + low_photo_ev)

    if tight_measurements or low_ceiling_hit:
        detail_parts = list(tight_measurements)
        if low_ceiling_hit:
            detail_parts.append("low ceiling / constrained boiler room")
        add_flag(
            "risk",
            f"Tight delivery access or clearance ({', '.join(detail_parts)}): verify clearance for indoor unit and buffer tank.",
            passage_ids + noticeable_ids,
            access_ev,
            topic="access_clearance",
        )

    # 9. Heritage / listed building risk (answer decides when set)
    her_c = concepts.get("heritage") or {}
    heritage_radios = _visible_concept_items(visible_items, her_c.get("item_ids", []))
    her_answered, her_parts, her_ev = _choice_answer_state(heritage_radios, set(her_c.get("unsure_part_ids", [])))
    her_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _HERITAGE_RE.search(blob)]
    her_refs = [it["id"] for it in heritage_radios] + _visible_slot_items(concepts, ("roof_cover",), hidden)
    if her_answered:
        if her_parts & set(her_c.get("yes_part_ids", [])):
            add_flag(
                "risk",
                "Heritage-listed building (Denkmalschutz): check local monument-protection approval before planning PV.",
                her_refs,
                her_ev + her_photo_ev,
                topic="heritage",
            )
    elif her_photo_ev:
        add_flag(
            "risk",
            "Potential heritage-listed building (Denkmalschutz / half-timbered facade): check local monument-protection approval before planning PV.",
            her_refs,
            her_photo_ev,
            topic="heritage",
        )

    # 10. Scaffolding obstruction (answer decides when set)
    scaff_c = concepts.get("scaffolding") or {}
    scaff_radios = _visible_concept_items(visible_items, scaff_c.get("item_ids", []))
    scaff_answered, scaff_parts, scaff_ev = _choice_answer_state(scaff_radios, set(scaff_c.get("unsure_part_ids", [])))
    scaff_photo_ev = [{"kind": "photo", "file": p["file"]} for p, blob in photo_blobs if _SCAFFOLDING_BLOCKED_RE.search(blob)]
    scaff_refs = [it["id"] for it in scaff_radios] + _visible_slot_items(concepts, ("scaffolding",), hidden)
    if scaff_answered:
        if scaff_parts & set(scaff_c.get("no_part_ids", [])):
            add_flag(
                "risk",
                "Scaffolding cannot be set up normally: review scaffolding access plan before installation.",
                scaff_refs,
                scaff_ev + scaff_photo_ev,
                topic="scaffolding",
            )
    elif scaff_photo_ev:
        add_flag(
            "risk",
            "Scaffolding access constraint detected (conservatory, slope, or street permit needed): review scaffolding plan before installation.",
            scaff_refs,
            scaff_photo_ev,
            topic="scaffolding",
        )

    # 11. Conflict flags (one per item with status == "conflict")
    for _b, _s, item in visible_items:
        res = item.get("result")
        if res and res.get("status") == "conflict":
            note = res.get("note") or f"Conflicting evidence for '{item.get('title')}'."
            add_flag("conflict", f"{item.get('title')}: {note}", [item["id"]], res.get("evidence", []))

    # 12. Unusable photo quality flags (filenames live in Flag.evidence, not Flag.text)
    bad_photos = [p for p in photo_results if p.get("quality") and p["quality"] != "ok"]
    if bad_photos:
        affected_ids: list[str] = []
        qualities: list[str] = []
        bad_ev: list[dict[str, Any]] = []
        for p in bad_photos:
            q = str(p["quality"])
            if q not in qualities:
                qualities.append(q)
            bad_ev.append({"kind": "photo", "file": p["file"]})
            for slot_id in p.get("slots", []):
                iid = _item_id_for_slot(checklist, slot_id)
                if iid and iid not in hidden:
                    affected_ids.append(iid)
        pq_ids = (concepts.get("photo_quality_check") or {}).get("item_ids", [])
        affected_ids.extend(iid for iid in pq_ids if iid not in hidden)
        add_flag(
            "missing",
            f"Unusable photo quality detected ({', '.join(qualities)}): retake required.",
            affected_ids,
            bad_ev,
        )

    # 13. Missing required answers & missing required photos (skip hidden conditional items)
    solar_thermal_no = st_answered and not bool(st_parts & set(st_c.get("yes_part_ids", [])))
    st_photo_item_ids = set((concepts.get("photo_slot_items") or {}).get("solar_thermal", []))
    missing_field_titles: list[str] = []
    missing_field_ids: list[str] = []
    missing_photo_titles: list[str] = []
    missing_photo_ids: list[str] = []

    for _b, _s, item in visible_items:
        res = item.get("result")
        if not res:
            continue
        itype = item.get("type")
        if itype == "Image":
            if solar_thermal_no and item["id"] in st_photo_item_ids:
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


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Warm or inspect Tavily source URLs for risk rules.")
    parser.add_argument("--warm-sources", action="store_true", help="Fetch and cache Tavily URLs for all risk topics")
    parser.add_argument("--force", action="store_true", help="Re-fetch even if cached")
    args = parser.parse_args()

    sources = warm_tavily_sources(force=args.force) if args.warm_sources else _load_tavily_cache()
    print(f"TAVILY_SOURCES count={len(sources)}/{len(RULE_SOURCE_QUERIES)}")
    for topic in sorted(RULE_SOURCE_QUERIES):
        print(f"  - {topic:<20} {sources.get(topic, '(not cached)')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
