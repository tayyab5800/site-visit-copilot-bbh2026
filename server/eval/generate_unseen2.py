import argparse
import json
import logging
import os
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from google import genai

from server.eval.generate import (
    DATA_ROOT,
    IMAGE_MODEL,
    REONIC_CHECKLIST_PATH,
    _find_item,
    _find_part_id,
    _find_slots,
    _generate_image,
    _generate_transcript,
    _write_text,
)
from server.eval.second_checklist import build_second_checklist
from server.pipeline.photos import DEFAULT_MODEL, REPO_ROOT, _load_dotenv_if_needed
from server.pipeline.voice import TTS_VOICES, synthesize_speech_to_file
from server.security import confined_path

logger = logging.getLogger("eval.generate_unseen2")

DEFAULT_UNSEEN2_DIR = REPO_ROOT / "data" / "reonic" / "testcases" / "unseen-2"
CUSTOM_CHECKLIST_REL = "data/reonic/testcases/unseen-2/checklist.custom.json"
REONIC_CHECKLIST_REL = "data/reonic/checklist.example.en.json"


def _r_radio(cl: dict[str, Any], title: str, opt: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    it = _find_item(cl, title, "Radio", block_needle=extra.pop("block", None))
    return it["id"], {
        "status": extra.pop("status", "filled"),
        "part_id": _find_part_id(it, opt),
        "title": it["title"],
        "expected_label": opt,
        **extra,
    }


def _r_checkbox(cl: dict[str, Any], title: str, opts: list[str], **extra: Any) -> tuple[str, dict[str, Any]]:
    it = _find_item(cl, title, "Checkbox", block_needle=extra.pop("block", None))
    return it["id"], {
        "status": "filled",
        "part_ids": [_find_part_id(it, o) for o in opts],
        "title": it["title"],
        "expected_label": ", ".join(opts),
        **extra,
    }


def _r_text(
    cl: dict[str, Any],
    title: str,
    answer: str,
    keywords: list[str],
    *,
    block: str | None = None,
    **extra: Any,
) -> tuple[str, dict[str, Any]]:
    it = _find_item(cl, title, "Freetext", block_needle=block)
    return it["id"], {
        "status": "filled",
        "keywords": keywords,
        "title": it["title"],
        "expected_label": answer,
        **extra,
    }


def _r_missing(
    cl: dict[str, Any],
    title: str,
    itype: str | None = None,
    *,
    block: str | None = None,
) -> tuple[str, dict[str, Any]]:
    it = _find_item(cl, title, itype, block_needle=block)
    return it["id"], {
        "status": "missing",
        "title": it["title"],
        "required": bool(it.get("required")) or any(bool(p.get("required")) for p in it.get("parts", [])),
        "expected_label": "(OMITTED — DO NOT MENTION)",
    }


def _build_photo_catalog(reonic_cl: dict[str, Any], custom_cl: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Define the 24 unseen Nano Banana photos (3 per visit, 4 deliberately poor)."""
    return {
        # --- Visit 1 (u2-01-en-heritage-voice): meter cabinet (ok), meter 1.8.0 (glare), roof tile (ok) ---
        "u2_01_cabinet_old.jpeg": {
            "description": "Old wooden-backboard German meter cabinet with Ferraris meter and screw-in Diazed fuses",
            "expected_slots": _find_slots(reonic_cl, "open meter cabinet"),
            "expected_quality": "ok",
            "prompt": (
                "Documentary smartphone photograph taken in a German basement utility room: an open vintage steel "
                "meter cabinet mounted on a dark wooden board, showing an old black Ferraris rotating-disc meter, "
                "ceramic white Diazed screw-in fuses, crowded cloth-insulated wiring, and zero spare DIN-rail space. "
                "Sharp focus, realistic overhead fluorescent basement lighting, authentic inspection photo, no text overlay."
            ),
        },
        "u2_01_meter_glare.jpeg": {
            "description": "Close-up of digital electricity meter obscured by harsh camera flash glare",
            "expected_slots": _find_slots(reonic_cl, "meter 1.8.0"),
            "expected_quality": "glare",
            "prompt": (
                "Flawed smartphone close-up photograph of a digital eHZ electricity meter taken with direct on-camera "
                "flash: an intense blinding white specular flash glare completely washes out the glass cover, LCD "
                "display, 1.8.0 reading, and barcode so the numbers are totally unreadable. Authentic bad field photo."
            ),
        },
        "u2_01_beaver_tiles.jpeg": {
            "description": "Close-up of weathered terracotta red beaver-tail (Biberschwanz) clay roof tiles",
            "expected_slots": _find_slots(reonic_cl, "roof tile", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone close-up photo from an attic window showing overlapping rounded red clay "
                "beaver-tail (Biberschwanz) roof tiles on a historic German house roof, clear rounded bottom edges "
                "and clay texture in overcast daylight. Sharp focus, authentic site survey photograph."
            ),
        },
        # --- Visit 2 (u2-02-en-asbestos-blur): asbestos annex (ok), heating nameplate (blurry), HAK 3x35A (ok) ---
        "u2_02_asbestos_annex.jpeg": {
            "description": "Weathered grey corrugated fibre cement (Welleternit / asbestos) garage roof",
            "expected_slots": _find_slots(reonic_cl, "roof surfaces not to cover", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone photograph taken from an upper window looking down onto an old German garage "
                "annex roof made of weathered grey corrugated fibre cement (Welleternit / asbestos-style) sheets with "
                "lichen patches and bolt washers. Overcast daylight, sharp focus, authentic field inspection photo."
            ),
        },
        "u2_02_nameplate_blurry.jpeg": {
            "description": "Severely motion-blurred close-up of a gas boiler metallic nameplate",
            "expected_slots": _find_slots(reonic_cl, "nameplate", "current heating system"),
            "expected_quality": "blurry",
            "prompt": (
                "Badly out-of-focus, heavily motion-blurred smartphone close-up photograph of a silver technical "
                "nameplate (Typenschild) sticker mounted on the side of a basement gas heating boiler: severe camera "
                "shake and bokeh blur make every model number, serial number, and kW rating completely illegible. "
                "Authentic flawed technician photo."
            ),
        },
        "u2_02_hak_35a.jpeg": {
            "description": "Open house service connection box (HAK) showing 3 x 35 A NH fuses",
            "expected_slots": _find_slots(reonic_cl, "service connection box"),
            "expected_quality": "ok",
            "prompt": (
                "Sharp realistic smartphone inspection photo inside a German cellar: an open grey cast-plastic "
                "house service connection box (Hausanschlusskasten / HAK) mounted on concrete wall, showing three "
                "vertical NH main fuse links, thick black three-phase incoming cable below, and a crisp printed "
                "label reading '3 x 35 A'. Clear lighting, sharp focus, documentary style."
            ),
        },
        # --- Visit 3 (u2-03-en-access-voice): scaffolding ground (ok, shared w/ complete), boiler instant HW (ok), narrow outdoor alley (ok) ---
        "u2_03_scaffolding_clean.jpeg": {
            "description": "Wide level paved walkway and open lawn along plain modern stucco house wall for scaffolding",
            "expected_slots": _find_slots(reonic_cl, "scaffolding area", "location, showing some of the surroundings"),
            "expected_slots_custom": _find_slots(custom_cl, "scaffolding ground access"),
            "expected_quality": "ok",
            "prompt": (
                "Eye-level daytime smartphone photograph taken from the garden looking down a completely flat, wide "
                "grey paved stone walkway and level grass lawn along a straight, plain white-stucco ground-floor wall "
                "of a modern German house (framed below the gutter so only the plain wall, simple rectangular windows, "
                "and wide open ground strip appear — no roof dormers, no conservatory, no bushes, no slope). Sharp focus."
            ),
        },
        "u2_03_boiler_instant_hw.jpeg": {
            "description": "Basement wall-hung gas combi boiler next to electric instantaneous water heater, no storage tank",
            "expected_slots": _find_slots(reonic_cl, "current heating system", "location of the heat pump indoor unit"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone inspection photograph in a tiled German utility room: a compact white wall-hung "
                "gas combi boiler (Gastherme) with copper heating pipes and a small white wall-mounted electric "
                "instantaneous water heater (Durchlauferhitzer) beside it, clearly NO floor-standing hot water "
                "storage tank in the room. Bright natural utility lighting, sharp focus."
            ),
        },
        "u2_03_outdoor_narrow_alley.jpeg": {
            "description": "Narrow gravel passage under 5 m between stucco exterior wall and neighbouring house wall",
            "expected_slots": _find_slots(reonic_cl, "location, showing some of the surroundings"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone site-survey photograph looking down a tight narrow side passage (about 3.5 metres "
                "wide) between a beige stucco German house wall on the left and the neighbour's house wall and bedroom "
                "windows very close across a low fence on the right, gravel strip along the wall where an outdoor "
                "heat pump unit would sit. Daylight, sharp focus."
            ),
        },
        # --- Visit 4 (u2-04-de-sanierung-voice): old cabinet (ok), dark boiler room (dark), red pantile tiles (ok) ---
        "u2_04_cabinet_old_de.jpeg": {
            "description": "Aged dark-wood electrical meter board with mechanical meter and screw fuses",
            "expected_slots": _find_slots(reonic_cl, "open meter cabinet"),
            "expected_quality": "ok",
            "prompt": (
                "Authentic German electrician smartphone photo of an open 1970s electrical meter cabinet in a "
                "hallway recess: dark wooden mounting panel, single old mechanical black Ferraris electricity meter, "
                "row of porcelain screw-in Diazed fuses, outdated wiring with zero free meter bays. Clear focus."
            ),
        },
        "u2_04_boiler_dark.jpeg": {
            "description": "Severely underexposed pitch-dark cellar boiler room photo",
            "expected_slots": _find_slots(reonic_cl, "current heating system", "location of the heat pump indoor unit"),
            "expected_quality": "dark",
            "prompt": (
                "Severely underexposed, nearly pitch-black smartphone photograph taken without flash in an unlit "
                "basement boiler room: only faint barely visible dark grey silhouettes of pipes and a heating boiler "
                "outline emerge from heavy shadow noise, far too dark to inspect equipment or labels. Authentic bad photo."
            ),
        },
        "u2_04_pantile_de.jpeg": {
            "description": "Close-up of traditional S-curved red clay pantiles (Hohlpfanne)",
            "expected_slots": _find_slots(reonic_cl, "roof tile", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Sharp realistic smartphone close-up photograph from a roof ladder showing S-curved orange-red clay "
                "pantile (Hohlpfanne) interlocking roof tiles on a German house roof, clean intact waves, overcast "
                "daylight, authentic field survey photo."
            ),
        },
        # --- Visit 5 (u2-05-de-existing-glare): roof with solar thermal + chimney (ok), meter glare (glare), closed HAK (ok) ---
        "u2_05_roof_solar_thermal.jpeg": {
            "description": "Pitched Frankfurt pan tile roof with two existing solar thermal collectors and brick chimney",
            "expected_slots": _find_slots(reonic_cl, "solar thermal system, outside view", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone photograph taken from the garden of a German house pitched roof covered with "
                "dark grey concrete Frankfurt pan tiles, featuring two rectangular dark-blue flat-plate solar thermal "
                "water-heating collector panels with insulated copper pipe entry mounted beside a brick chimney. "
                "Clear daylight, sharp focus."
            ),
        },
        "u2_05_meter_glare_de.jpeg": {
            "description": "Electricity meter 1.8.0 display completely washed out by bright flash reflection over LCD digits",
            "expected_slots": _find_slots(reonic_cl, "meter 1.8.0"),
            "expected_quality": "glare",
            "prompt": (
                "Flawed smartphone close-up photo of a German digital eHZ electricity meter inside an open meter cabinet "
                "taken with direct harsh camera flash: an intense blinding pure-white starburst flash reflection sits "
                "DIRECTLY OVER THE CENTER OF THE SMALL LCD DISPLAY SCREEN, completely obliterating and blowing out all "
                "the 1.8.0 kWh digits and serial number into solid white glare so zero digits are legible. Authentic unusable photo."
            ),
        },
        "u2_05_hak_closed_de.jpeg": {
            "description": "Closed sealed grey house service connection box (HAK) mounted on cellar wall",
            "expected_slots": _find_slots(reonic_cl, "service connection box"),
            "expected_quality": "ok",
            "prompt": (
                "Sharp realistic smartphone photo inside a German basement showing a closed, sealed grey metal/plastic "
                "wall-mounted house service connection box (Hausanschlusskasten / HAK) with a heavy black underground "
                "supply cable entering from below and a small utility lead seal on the latched cover; fuses inside are "
                "hidden behind the closed cover and no amperage rating is legible outside. Authentic inspection photo."
            ),
        },
        # --- Visit 6 (u2-06-de-heatpump-voice): outdoor wide garden (ok, shared w/ complete), oil nameplate (ok), narrow basement stairs (ok) ---
        "u2_06_outdoor_wide_clean.jpeg": {
            "description": "Open spacious sunlit back garden lawn beside white stucco exterior wall with distant trees >25m",
            "expected_slots": _find_slots(reonic_cl, "location, showing some of the surroundings"),
            "expected_slots_custom": _find_slots(custom_cl, "planned outdoor heat pump position"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic daytime smartphone photograph of the wide open back garden of a detached German house: "
                "a clean level grass lawn and gravel pad beside a plain white stucco exterior wall with wooden marker "
                "stakes showing the planned outdoor heat pump spot, looking out across a very spacious open lawn and "
                "open meadow with distant trees over 30 metres away and NO neighbouring house visible nearby. Sharp focus."
            ),
        },
        "u2_06_nameplate_oil_ok.jpeg": {
            "description": "Sharp legible metallic nameplate of a 1998 Buderus oil heating boiler",
            "expected_slots": _find_slots(reonic_cl, "nameplate", "current heating system"),
            "expected_quality": "ok",
            "prompt": (
                "Crisp, sharp, well-lit smartphone close-up photograph of a clean metallic technical nameplate "
                "(Typenschild) riveted onto a blue steel German oil heating boiler reading 'Logano G115, 21 kW, "
                "Baujahr 1998, Heizöl EL'. Zero glare, every digit sharp and legible, authentic technician photo."
            ),
        },
        "u2_06_access_stairs_narrow.jpeg": {
            "description": "Steep narrow cellar staircase and tight basement doorway opening into utility room",
            "expected_slots": _find_slots(reonic_cl, "location of the heat pump indoor unit", "current heating system"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone inspection photograph taken from a steep narrow concrete basement staircase "
                "looking through a tight narrow 75 cm cellar doorway with low overhead lintel directly into the "
                "basement heating and utility room where the boiler and proposed indoor heat pump space are visible "
                "inside. Clear lighting, sharp focus, authentic site-survey photo."
            ),
        },
        # --- Visit 7 (u2-07-en-complete-custom, COMPLETE): meter 1.8.0 clean, HAK 3x63A clean, roof slope clean ---
        "u2_07_meter_180_clean.jpeg": {
            "description": "Crisp legible digital electricity meter 1.8.0 display showing 014822 kWh and serial",
            "expected_slots": _find_slots(custom_cl, "electricity meter 1.8.0 readout"),
            "expected_quality": "ok",
            "prompt": (
                "Crystal-clear sharp smartphone close-up photograph (no flash, zero glare) of a modern white German "
                "digital eHZ electricity meter: the LCD clearly reads '1.8.0  014822 kWh' and the printed serial "
                "number below clearly reads '1EMH0012345678'. Soft even lighting, tack-sharp focus."
            ),
        },
        "u2_07_hak_63a_clean.jpeg": {
            "description": "Open clean house service connection box (HAK) labelled 3 x 63 A",
            "expected_slots": _find_slots(custom_cl, "house service fuse box"),
            "expected_quality": "ok",
            "prompt": (
                "Sharp realistic smartphone inspection photo in a bright concrete German utility room: an open modern "
                "grey wall-mounted house service connection box (Hausanschlusskasten / HAK) with three clean white "
                "NH00 main fuse cartridges, heavy incoming three-phase supply cable, and a crisp printed sticker "
                "clearly reading 'NH00 3 x 63 A'. Bright even light, sharp focus."
            ),
        },
        "u2_07_roof_slope_clean.jpeg": {
            "description": "Unobstructed south-facing dark grey Frankfurt pan tile roof slope with zero shading",
            "expected_slots": _find_slots(custom_cl, "target pv roof slope"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic clear daytime smartphone photograph from the front garden of a modern detached German house "
                "showing a clean, completely unobstructed south-facing pitched roof slope covered in uniform dark-grey "
                "concrete Frankfurt pan tiles: NO chimney, NO dormer, NO skylight, NO satellite dish, NO trees or "
                "shading, all tiles intact and in excellent condition. Crisp blue sky, sharp focus."
            ),
        },
        # --- Visit 8 (u2-08-de-complete-custom, COMPLETE): modern meter cabinet, Frankfurt tile close-up, modern boiler + tank ---
        "u2_08_cabinet_modern_clean.jpeg": {
            "description": "Open modern white DIN-rail meter cabinet with digital meter and spare meter bay",
            "expected_slots": _find_slots(custom_cl, "open main meter cabinet"),
            "expected_quality": "ok",
            "prompt": (
                "Sharp realistic smartphone photograph in a clean bright German utility room: an open modern white "
                "sheet-steel Hager electrical meter cabinet (Zählerschrank, VDE-AR-N 4100 compliant) with one digital "
                "eHZ meter installed, a completely empty second spare meter bay on the right, neat modern DIN-rail "
                "miniature circuit breakers, surge protection (ÜSS), and SLS switch. Even lighting, sharp focus."
            ),
        },
        "u2_08_tile_frankfurt_clean.jpeg": {
            "description": "Macro close-up filling the frame with intact dark-grey concrete Frankfurt pan roof tiles",
            "expected_slots": _find_slots(custom_cl, "close-up tile profile"),
            "expected_quality": "ok",
            "prompt": (
                "Tight macro smartphone close-up photograph filling 100% of the frame with clean, intact dark-grey "
                "interlocking concrete Frankfurt pan roof tiles (Frankfurter Pfanne) showing their double-wave curved "
                "profile and overlapping edges from 50 cm away: ONLY roof tiles fill the entire photo edge-to-edge "
                "(zero sky, zero roof ridge, zero chimney, zero cracks, zero moss). Even overcast daylight, tack-sharp focus."
            ),
        },
        "u2_08_boiler_tank_clean.jpeg": {
            "description": "Bright modern basement utility room with gas condensing boiler and tall 300L hot water cylinder",
            "expected_slots": _find_slots(custom_cl, "existing boiler / heating room"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic bright smartphone site-survey photograph of a clean modern German utility room with high "
                "2.5-metre white ceiling and tiled floor: a compact modern white gas condensing boiler beside a tall "
                "cylindrical white insulated 300-litre domestic hot water storage tank (Warmwasserspeicher) with neat "
                "insulated pipes and generous clear open floor space next to it for a new heat pump indoor unit. Sharp focus."
            ),
        },
    }


def _build_unseen2_specs(
    reonic_cl: dict[str, Any],
    custom_cl: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build 8 unseen answers-first visit specs (4 EN, 4 DE; 6 Reonic, 2 Custom; 2 Complete, 6 Incomplete; 4 Voice)."""

    # === Visit 1: EN | Reonic | Incomplete | Voice EN #1 (Garrett) | 1 glare photo ===
    u1_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "7-10 kWp"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 6-12 months", status="conflict"),
            _r_radio(reonic_cl, "Competing offer received?", "Yes", from_voice=True),
            _r_radio(reonic_cl, "Is the building listed (heritage protection)?", "Yes"),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
            _r_text(reonic_cl, "Roof pitch", "40 degrees", ["40"]),
            _r_radio(reonic_cl, "Tile type", "Beaver tail"),
            _r_radio(reonic_cl, "Meter cabinet replacement", "Yes"),
            _r_text(reonic_cl, "Meter cabinet number", "ZSK-44819", ["44819"], from_voice=True),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
            _r_text(reonic_cl, "narrowest and lowest passage", "Basement door 86 cm wide and 2.08 m high", ["86", "2.08"]),
            _r_radio(reonic_cl, "neighbouring buildings", "< 5 m", from_voice=True),
            _r_radio(reonic_cl, "Existing PV system", "No"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
            _r_missing(reonic_cl, "Details of the existing system", "Freetext"),
        ]
    )

    # === Visit 2: EN | Reonic | Incomplete | No Voice | 1 blurry photo ===
    u2_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "As much as possible", status="conflict"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 2-3 months"),
            _r_radio(reonic_cl, "Is the building listed (heritage protection)?", "No"),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
            _r_text(reonic_cl, "Roof pitch", "28 degrees", ["28"]),
            _r_radio(reonic_cl, "Tile type", "Other"),
            _r_radio(reonic_cl, "Meter cabinet replacement", "No"),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
            _r_text(reonic_cl, "narrowest and lowest passage", "Utility door 90 cm wide and 2.10 m high", ["90", "2.10"]),
            _r_radio(reonic_cl, "neighbouring buildings", "10-20 m"),
            _r_radio(reonic_cl, "Existing PV system", "No"),
            _r_missing(reonic_cl, "Competing offer received?", "Radio"),
            _r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
        ]
    )

    # === Visit 3: EN | Reonic | Incomplete | Voice EN #2 (Russell) | 3 ok photos ===
    u3_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "10-15 kWp"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 4-6 months", status="conflict"),
            _r_radio(reonic_cl, "Is the building listed (heritage protection)?", "No", from_voice=True),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
            _r_text(reonic_cl, "Roof pitch", "34 degrees", ["34"], from_voice=True),
            _r_radio(reonic_cl, "Tile type", "Flat tile"),
            _r_radio(reonic_cl, "Meter cabinet replacement", "Not sure"),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Instantaneous water heater"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
            _r_text(reonic_cl, "narrowest and lowest passage", "Cellar door 72 cm wide and 1.91 m high", ["72", "1.91"], from_voice=True),
            _r_radio(reonic_cl, "neighbouring buildings", "< 5 m"),
            _r_radio(reonic_cl, "Existing PV system", "No"),
            _r_missing(reonic_cl, "Competing offer received?", "Radio"),
            _r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
        ]
    )

    # === Visit 4: DE | Reonic | Incomplete | Voice DE #1 (Mats) | 1 dark photo ===
    u4_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "10-15 kWp"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 2-3 months", status="conflict"),
            _r_radio(reonic_cl, "Is the building listed (heritage protection)?", "No"),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
            _r_text(reonic_cl, "Roof pitch", "36 Grad", ["36"]),
            _r_radio(reonic_cl, "Tile type", "Pantile"),
            _r_radio(reonic_cl, "Meter cabinet replacement", "Yes"),
            _r_text(reonic_cl, "Meter cabinet number", "ZS-88210", ["88210"], from_voice=True),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "No", from_voice=True),
            _r_text(reonic_cl, "narrowest and lowest passage", "Kellertür 74 cm breit und 1,92 m hoch", ["74", "92"], from_voice=True),
            _r_radio(reonic_cl, "neighbouring buildings", "10-20 m"),
            _r_radio(reonic_cl, "Existing PV system", "No"),
            _r_missing(reonic_cl, "Competing offer received?", "Radio"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
        ]
    )

    # === Visit 5: DE | Reonic | Incomplete | No Voice | 1 glare photo ===
    u5_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "7-10 kWp", status="conflict"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 4-6 months"),
            _r_radio(reonic_cl, "Competing offer received?", "Yes"),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "No"),
            _r_text(reonic_cl, "Roof pitch", "30 Grad", ["30"]),
            _r_radio(reonic_cl, "Tile type", "Frankfurt pan tile"),
            _r_radio(reonic_cl, "Meter cabinet replacement", "No"),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "Yes"),
            _r_text(reonic_cl, "narrowest and lowest passage", "Haustür und Flur 92 cm breit und 2,12 m hoch", ["92"]),
            _r_radio(reonic_cl, "neighbouring buildings", "20-50 m"),
            _r_radio(reonic_cl, "Existing PV system", "Yes"),
            _r_text(reonic_cl, "Details of the existing system", "800 W Balkonkraftwerk aus 2023", ["800", "2023"]),
            _r_missing(reonic_cl, "Is the building listed (heritage protection)?", "Radio"),
            _r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
        ]
    )

    # === Visit 6: DE | Reonic | Incomplete | Voice DE #2 (Anton) | 3 ok photos ===
    u6_items = dict(
        [
            _r_radio(reonic_cl, "Desired system size in kWp", "5-7 kWp"),
            _r_radio(reonic_cl, "Does the customer want smart energy management?", "No"),
            _r_radio(reonic_cl, "When should the project be carried out?", "In 6-12 months", status="conflict"),
            _r_radio(reonic_cl, "Is the building listed (heritage protection)?", "No"),
            _r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
            _r_radio(reonic_cl, "Can scaffolding be put up?", "No", from_voice=True),
            _r_text(reonic_cl, "Roof pitch", "33 Grad", ["33"]),
            _r_radio(reonic_cl, "Tile type", "Frankfurt pan tile", from_voice=True),
            _r_radio(reonic_cl, "Meter cabinet replacement", "No"),
            _r_checkbox(reonic_cl, "How is hot water supplied?", ["Instantaneous water heater"]),
            _r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
            _r_text(reonic_cl, "narrowest and lowest passage", "Steile Kellertreppe 75 cm breit und 1,90 m hoch", ["75", "90"]),
            _r_radio(reonic_cl, "neighbouring buildings", "20-50 m"),
            _r_radio(reonic_cl, "Existing PV system", "No", from_voice=True),
            _r_missing(reonic_cl, "Competing offer received?", "Radio"),
            _r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
            _r_missing(reonic_cl, "More information about the hot water", "Freetext"),
        ]
    )

    # === Visit 7: EN | Custom v1 | COMPLETE (0 missing, 0 risks -> 5/5 handoff rows ready) ===
    u7_items = dict(
        [
            _r_radio(custom_cl, "Target solar capacity", "10-15 kWp"),
            _r_radio(custom_cl, "Home energy management controller", "Wanted"),
            _r_radio(custom_cl, "Preferred installation window", "Within 3 months"),
            _r_radio(custom_cl, "Other installer quotes already collected?", "No"),
            _r_text(custom_cl, "Special homeowner requests", "Empty conduit for future wallbox; skip battery for now", ["wallbox"]),
            _r_radio(custom_cl, "Historic monument / preservation status", "No"),
            _r_radio(custom_cl, "Facade scaffolding feasibility", "Possible"),
            _r_radio(custom_cl, "Roof covering profile", "Frankfurt concrete pan"),
            _r_text(custom_cl, "Measured roof inclination", "32 degrees", ["32"]),
            _r_radio(custom_cl, "Does the main electrical distribution panel need upgrading?", "No"),
            _r_radio(custom_cl, "Current solar generation on site", "No"),
            _r_radio(custom_cl, "Grid fee reduction", "Module 1 (flat rebate)"),
            _r_text(custom_cl, "Primary electricity meter serial", "1EMH0012345678", ["1EMH0012345678"]),
            _r_checkbox(custom_cl, "Domestic hot water preparation", ["Central hot water cylinder"]),
            _r_radio(custom_cl, "Existing solar thermal collectors", "No"),
            _r_radio(custom_cl, "Clearance to nearest neighbour property", "Over 20 m"),
            _r_text(custom_cl, "Tightest corridor and stair dimensions", "Wide utility doorway 96 cm wide and 2.15 m high", ["96", "2.15"]),
            _r_text(custom_cl, "Boiler room remarks", "2012 gas condensing boiler, 300 L cylinder, 2.45 m ceiling", ["2.45"]),
        ]
    )

    # === Visit 8: DE | Custom v1 | COMPLETE (0 missing, 0 risks -> 5/5 handoff rows ready) ===
    u8_items = dict(
        [
            _r_radio(custom_cl, "Target solar capacity", "6-10 kWp"),
            _r_radio(custom_cl, "Home energy management controller", "Wanted"),
            _r_radio(custom_cl, "Preferred installation window", "In 4-6 months"),
            _r_radio(custom_cl, "Other installer quotes already collected?", "No"),
            _r_text(custom_cl, "Special homeowner requests", "Leerrohr für spätere Wallbox, vorerst ohne Batteriespeicher", ["wallbox"]),
            _r_radio(custom_cl, "Historic monument / preservation status", "No"),
            _r_radio(custom_cl, "Facade scaffolding feasibility", "Possible"),
            _r_radio(custom_cl, "Roof covering profile", "Frankfurt concrete pan"),
            _r_text(custom_cl, "Measured roof inclination", "35 Grad", ["35"]),
            _r_radio(custom_cl, "Does the main electrical distribution panel need upgrading?", "No"),
            _r_radio(custom_cl, "Current solar generation on site", "No"),
            _r_radio(custom_cl, "Grid fee reduction", "Module 2 (separate meter)"),
            _r_text(custom_cl, "Primary electricity meter serial", "1ISK0098765432", ["1ISK0098765432"]),
            _r_checkbox(custom_cl, "Domestic hot water preparation", ["Central hot water cylinder"]),
            _r_radio(custom_cl, "Existing solar thermal collectors", "No"),
            _r_radio(custom_cl, "Clearance to nearest neighbour property", "Over 20 m"),
            _r_text(custom_cl, "Tightest corridor and stair dimensions", "Kellerzugang 98 cm breit und 2,18 m hoch", ["98", "2"]),
            _r_text(custom_cl, "Boiler room remarks", "Gas-Brennwertgerät Baujahr 2015 mit 300-Liter-Speicher, Deckenhöhe 2,50 m", ["300"]),
        ]
    )

    all_complete_clean_photos = [
        "u2_07_meter_180_clean.jpeg",
        "u2_07_hak_63a_clean.jpeg",
        "u2_07_roof_slope_clean.jpeg",
        "u2_08_cabinet_modern_clean.jpeg",
        "u2_08_tile_frankfurt_clean.jpeg",
        "u2_08_boiler_tank_clean.jpeg",
        "u2_03_scaffolding_clean.jpeg",
        "u2_06_outdoor_wide_clean.jpeg",
    ]

    return [
        {
            "id": "u2-01-en-heritage-voice",
            "label": "EN Reonic (heritage, old cabinet, glare photo + EN voice)",
            "language": "en",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_01_cabinet_old.jpeg", "u2_01_meter_glare.jpeg", "u2_01_beaver_tiles.jpeg"],
            "extra_bundle_photos": [],
            "voice": {
                "filename": "u2_01_en_voice_note.wav",
                "language": "en-us",
                "voice_id": TTS_VOICES["en-us"][0],
                "text": (
                    "Quick post-visit voice note from the consultant while packing up the tools in the van. "
                    "We wrapped up the walkthrough with the homeowner, and there are three concrete items we missed during the main recording that need to go straight onto the checklist. "
                    "First, I went back down to the cellar and read the meter cabinet number directly off the metal sticker inside the door: the meter cabinet number is Z S K dash 4 4 8 1 9, that is ZSK-44819. "
                    "Second, I stepped outside and paced the distance from our planned outdoor heat pump spot on the side wall over to the neighbouring building across the fence. "
                    "It is only about three point eight metres, so definitely under five metres to the neighbouring building, well into the less than five metres category. "
                    "Third, right as the homeowner walked me out to the front gate after I stopped the meeting recording, they let me know that yes, they have already received a competing offer from another local installer last week and want to compare our proposal against it. "
                    "Everything else from our main conversation stands as discussed, including the beaver-tail tiles, heritage status, and full meter cabinet replacement. End of voice note."
                ),
            },
            "expected_items": u1_items,
            "expected_risk_keywords": ["meter cabinet", "heritage", "neighbour", "glare"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment English consultation between 'Consultant' and 'Homeowner' at a historic single-family home.\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Homeowner guesses the tiles are 'pantiles', Consultant checks and corrects: 'No, these are classic rounded beaver-tail clay tiles at a 40-degree roof pitch.'\n"
                "- HEDGE: Homeowner hedges on heritage status ('I think our street might be heritage-protected, let me double-check the deed... yes, here it is, the building is officially listed under heritage protection').\n"
                "- CONTRADICTION: Early on Homeowner insists 'We want installation as soon as possible', then near the end after hearing about monument approval wait times changes their mind to 'Realistically in 6 to 12 months'.\n"
                "- State clearly: 7-10 kWp desired system (about 8.5 kWp), smart energy management Yes, Owner and primary residence, scaffolding Yes, old wooden meter cabinet with screw-in fuses MUST be replaced (Yes), hot water supplied by a hot water storage tank, no solar thermal system, basement door 86 cm wide and 2.08 m high, no existing PV system.\n"
                "- STRICTLY OMIT (never mention even once, because either the voice note covers them or they stay missing): meter cabinet number, competing offers, distance to neighbouring buildings, extra hot water details, details of existing PV."
            ),
        },
        {
            "id": "u2-02-en-asbestos-blur",
            "label": "EN Reonic (asbestos annex, 3x35A HAK, blurry nameplate)",
            "language": "en",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_02_asbestos_annex.jpeg", "u2_02_nameplate_blurry.jpeg", "u2_02_hak_35a.jpeg"],
            "extra_bundle_photos": [],
            "voice": None,
            "expected_items": u2_items,
            "expected_risk_keywords": ["asbestos", "35 A", "blurry"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment English consultation between 'Consultant' and 'Homeowner' at a 1960s detached home with a corrugated fibre-cement garage roof.\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Homeowner thinks the roof pitch is 40 degrees, Consultant measures with an inclinometer and corrects: 'Actually it is 28 degrees, and the roof covering is corrugated fibre cement / Other, not standard tiles.'\n"
                "- HEDGE: Homeowner hedges on smart energy management ('I am not sure if smart energy management is worth the hassle... okay yes, include it so the heat pump uses solar surplus').\n"
                "- CONTRADICTION: Early in the visit Homeowner asks for 'Just a small 5 to 7 kWp array', then near the end switches to 'Actually fill the entire usable roof, as much as possible'.\n"
                "- State clearly: carry out project in 2-3 months, NOT a listed heritage building (No), Owner and primary residence, scaffolding can be put up (Yes), modern meter cabinet needs NO replacement (No), hot water supplied via hot water storage tank, no solar thermal, utility door 90 cm wide and 2.10 m high, neighbour 15 metres away (10-20 m), no existing PV system. Mention the old corrugated fibre-cement (potential asbestos) garage roof must be excluded.\n"
                "- STRICTLY OMIT (never mention at all): competing offers, meter cabinet number, extra hot water remarks."
            ),
        },
        {
            "id": "u2-03-en-access-voice",
            "label": "EN Reonic (instant HW, narrow alley + EN voice w/ tight door)",
            "language": "en",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_03_scaffolding_clean.jpeg", "u2_03_boiler_instant_hw.jpeg", "u2_03_outdoor_narrow_alley.jpeg"],
            "extra_bundle_photos": [],
            "voice": {
                "filename": "u2_03_en_voice_note.wav",
                "language": "en-us",
                "voice_id": TTS_VOICES["en-us"][1],
                "text": (
                    "Installer voice memo right after finishing the walkaround on site. "
                    "I realized after leaving the living room that we skipped three planning measurements during our conversation with the homeowner, so I went back and verified each one myself. "
                    "First, I took my tape measure down to the cellar doorway on the route to the utility room where the new heat pump indoor unit will stand. "
                    "The narrowest and lowest passage is the basement door frame: it measures only 72 centimetres wide and 1.91 metres high, so 72 cm by 1.91 m, definitely a tight delivery passage for the crew. "
                    "Second, I checked the roof angle from the back patio with my pitch inclinometer: the measured roof pitch is 34 degrees. "
                    "Third, I double-checked the house construction records with the homeowner at the driveway: it is a normal 1984 suburban home, so no, the building is definitely not listed under heritage protection. "
                    "Logging these three items now so planning has the complete data. End of memo."
                ),
            },
            "expected_items": u3_items,
            "expected_risk_keywords": ["hot-water", "neighbour", "72 cm", "1.91 m"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment English consultation between 'Consultant' and 'Homeowner' at a 1980s family house.\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Homeowner thinks there is a hot water cylinder in the boiler room, Consultant opens the door and corrects: 'No, that is a wall-hung gas combi boiler with an electric instantaneous water heater — there is no hot water storage tank.'\n"
                "- HEDGE: On meter cabinet replacement, Consultant and Homeowner both stay genuinely unsure ('Honestly I am not sure yet whether the cabinet can stay; our master electrician will have to check on site').\n"
                "- CONTRADICTION: Early on Homeowner says 'We want to start as soon as possible', later near the end changes their mind to 'Actually let us plan for in 4 to 6 months'.\n"
                "- State clearly: desired system size 10-15 kWp (around 12 kWp), smart energy management Yes, Owner and primary residence, scaffolding Yes on the flat paved path, flat interlocking clay roof tiles (Flat tile), no solar thermal system, outdoor heat pump in narrow side alley about 3.5 metres from neighbour (< 5 m), no existing PV system.\n"
                "- STRICTLY OMIT (never mention even once): heritage/listed building status, roof pitch angle, narrowest passage/cellar door dimensions, competing offers, meter cabinet number, extra hot water remarks."
            ),
        },
        {
            "id": "u2-04-de-sanierung-voice",
            "label": "DE Reonic (old cabinet, dark boiler photo + DE voice)",
            "language": "de",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_04_cabinet_old_de.jpeg", "u2_04_boiler_dark.jpeg", "u2_04_pantile_de.jpeg"],
            "extra_bundle_photos": [],
            "voice": {
                "filename": "u2_04_de_voice_note.wav",
                "language": "de",
                "voice_id": TTS_VOICES["de"][0],
                "text": (
                    "Kurze Sprachnotiz vom Berater direkt nach dem Vor-Ort-Termin. "
                    "Drei wichtige Punkte fehlten noch im Hauptgespräch und ich habe sie gerade geprüft. "
                    "Erstens der Weg in den Heizungskeller für die Wärmepumpen-Inneneinheit: "
                    "Die engste und niedrigste Stelle ist die Kellertür mit genau 74 Zentimetern Breite und 1,92 Metern Höhe, also 74 cm mal 1,92 m. "
                    "Zweitens habe ich im Flur die Zählerschranknummer abgelesen: die Zählerschranknummer ist Z S Bindestrich 8 8 2 1 0, also ZS-88210. "
                    "Drittens habe ich beide Dachseiten geprüft: es ist keine Solarthermie-Anlage vorhanden, also Solarthermie klar Nein. "
                    "Ende der Sprachnotiz."
                ),
            },
            "expected_items": u4_items,
            "expected_risk_keywords": ["meter cabinet", "74 cm", "1.92 m", "dark"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment GERMAN (Deutsch) consultation between 'Berater' and 'Hausbesitzer'. Every single segment MUST be in natural spoken German!\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Hausbesitzer meint zuerst 'Das sind Biberschwanzziegel', Berater korrigiert nach Blick aufs Dach klar auf 'Nein, das sind klassische rote Hohlpfannen (Pantile) bei 36 Grad Dachneigung'.\n"
                "- HEDGE: Hausbesitzer zögert beim Zählerschrank ('Ich bin mir nicht sicher, ob der Schrank neu muss'), Berater stellt eindeutig fest: 'Doch, der alte Zählerschrank auf Holzplatte mit Schraubsicherungen muss komplett erneuert werden — also klar Ja.'\n"
                "- CONTRADICTION: Am Anfang sagt Hausbesitzer 'Am liebsten sofort, so schnell wie möglich', am Ende schwenkt er um auf 'Besser realistisch in zwei bis drei Monaten'.\n"
                "- State clearly in German: 10 bis 15 kWp PV-Anlage (etwa 12 kWp), Energiemanagement Ja, kein Denkmalschutz (Nein), Eigentümer und Hauptwohnsitz, Gerüst problemlos möglich (Ja), Warmwasser über zentralen Warmwasserspeicher, Nachbarabstand ca. 14 Meter (10-20 m), keine bestehende PV-Anlage.\n"
                "- STRICTLY OMIT (niemals erwähnen): Kellertür-Maße / engster Durchgang, Zählerschranknummer, Solarthermie, Konkurrenzangebot, weitere Warmwasser-Hinweise."
            ),
        },
        {
            "id": "u2-05-de-existing-glare",
            "label": "DE Reonic (existing PV+ST, closed HAK, glare photo)",
            "language": "de",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_05_roof_solar_thermal.jpeg", "u2_05_meter_glare_de.jpeg", "u2_05_hak_closed_de.jpeg"],
            "extra_bundle_photos": [],
            "voice": None,
            "expected_items": u5_items,
            "expected_risk_keywords": ["existing energy hardware", "scaffolding", "glare"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment GERMAN (Deutsch) consultation between 'Berater' and 'Hausbesitzerin' in einem Einfamilienhaus mit Solarthermie und Balkonkraftwerk. Every single segment MUST be in natural German!\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Hausbesitzerin schätzt 42 Grad Dachneigung, Berater misst nach und korrigiert: 'Es sind genau 30 Grad Dachneigung und dunkle Frankfurter Pfannen aus Beton.'\n"
                "- HEDGE: Hausbesitzerin zögert beim Energiemanagement ('Ich weiß nicht recht, ob sich ein Energiemanagementsystem lohnt... gut, ja, wir nehmen Energiemanagement dazu').\n"
                "- CONTRADICTION: Am Anfang sagt Hausbesitzerin 'Uns reichen unter 5 kWp völlig', am Ende nach Berechnung des Wärmepumpen-Bedarfs wechselt sie auf 'Dann planen wir doch lieber 7 bis 10 kWp'.\n"
                "- State clearly in German: Umsetzung in 4 bis 6 Monaten, Konkurrenzangebot liegt bereits vor (Ja), Eigentümerin und Hauptwohnsitz, Gerüst an der Rückseite wegen des Glas-Wintergartens NICHT möglich (Nein), moderner Zählerschrank braucht keinen Austausch (Nein), Warmwasser über zentralen Warmwasserspeicher, bestehende Solarthermie-Kollektoren auf dem Dach (Ja), breite Haustür und Flur 92 cm breit und 2,12 m hoch, Nachbarhaus ca. 28 Meter entfernt (20-50 m), bestehendes 800 W Balkonkraftwerk aus dem Jahr 2023 (bestehende PV Ja).\n"
                "- STRICTLY OMIT (niemals erwähnen): Denkmalschutz, Zählerschranknummer, weitere Warmwasser-Notizen."
            ),
        },
        {
            "id": "u2-06-de-heatpump-voice",
            "label": "DE Reonic (instant HW, steep stairs + DE voice w/ scaffold No)",
            "language": "de",
            "checklist_kind": "reonic-example",
            "checklist_path": REONIC_CHECKLIST_REL,
            "complete": False,
            "owned_photos": ["u2_06_outdoor_wide_clean.jpeg", "u2_06_nameplate_oil_ok.jpeg", "u2_06_access_stairs_narrow.jpeg"],
            "extra_bundle_photos": [],
            "voice": {
                "filename": "u2_06_de_voice_note.wav",
                "language": "de",
                "voice_id": TTS_VOICES["de"][1],
                "text": (
                    "Hallo, hier ist noch eine kurze Sprachnotiz vom Berater nach dem Termin am Haus. "
                    "Drei wichtige technische Punkte habe ich mir gerade draußen beim Rundgang noch einmal angesehen, weil wir sie im Gespräch mit dem Kunden ausgelassen haben. "
                    "Erstens zum Thema Gerüst: An der Traufseite steht direkt ein breiter Glas-Wintergarten bis an die Grundstücksgrenze, sodass dort kein reguläres Fassadengerüst gestellt werden kann. Also Gerüst aufstellen: definitiv Nein, nicht möglich. "
                    "Zweitens habe ich am Dachfenster einen Ziegel angehoben und die Dachdeckung überprüft: Es handelt sich ganz eindeutig um Frankfurter Pfannen aus Beton. "
                    "Drittens habe ich rund ums Haus und auf dem Gartenhaus geschaut, ob schon Solarmodule montiert sind: es gibt keine bestehende Photovoltaikanlage und auch kein Balkonkraftwerk, also bestehende PV-Anlage ganz klar Nein. "
                    "Bitte diese drei Feststellungen direkt mit in die Checkliste übernehmen. Vielen Dank und Ende der Notiz."
                ),
            },
            "expected_items": u6_items,
            "expected_risk_keywords": ["scaffolding", "hot-water", "75 cm", "1.90 m"],
            "expected_ready_teams": [],
            "narrative_brief": (
                "Write a realistic 36-segment GERMAN (Deutsch) consultation between 'Berater' and 'Hausbesitzer' mit Ölheizung von 1998. Every single segment MUST be in natural spoken German!\n"
                "Include ALL THREE patterns:\n"
                "- CORRECTION: Hausbesitzer meint, das Warmwasser komme über einen Speicher, Berater prüft im Bad und Keller und korrigiert klar: 'Nein, das Warmwasser läuft ausschließlich über elektrische Durchlauferhitzer, ein Speicher ist nicht vorhanden.'\n"
                "- HEDGE: Hausbesitzer ist unsicher wegen Denkmalschutz ('Moment, ich bin mir nicht ganz sicher ob hier Denkmalschutz gilt... ach nein, das Baujahr ist 1988, definitiv kein Denkmalschutz').\n"
                "- CONTRADICTION: Am Anfang sagt Hausbesitzer 'Wir wollen schon in 2 bis 3 Monaten bauen', später am Ende ändert er seine Meinung auf 'Realistisch erst in 6 bis 12 Monaten'.\n"
                "- State clearly in German: gewünschte PV-Größe 5 bis 7 kWp (ca. 6 kWp), kein Energiemanagementsystem gewünscht (Nein), Eigentümer und Hauptwohnsitz, 33 Grad Dachneigung, Zählerschrank ist modern und muss nicht getauscht werden (Nein), keine Solarthermie (Nein), steile Kellertreppe mit engster Tür 75 cm breit und 1,90 m hoch, großer offener Garten mit ca. 30 Metern Abstand zum nächsten Nachbarhaus (20-50 m).\n"
                "- STRICTLY OMIT (niemals erwähnen): Gerüst / Wintergarten, Ziegelart / Dachpfannen, bestehende PV-Anlage / Balkonkraftwerk, Konkurrenzangebot, Zählerschranknummer, weitere Warmwasser-Notizen."
            ),
        },
        {
            "id": "u2-07-en-complete-custom",
            "label": "EN Custom-v1 COMPLETE (0 missing, 0 risks -> 5/5 ready)",
            "language": "en",
            "checklist_kind": "custom-v1",
            "checklist_path": CUSTOM_CHECKLIST_REL,
            "complete": True,
            "owned_photos": ["u2_07_meter_180_clean.jpeg", "u2_07_hak_63a_clean.jpeg", "u2_07_roof_slope_clean.jpeg"],
            "extra_bundle_photos": [
                p
                for p in all_complete_clean_photos
                if p not in {"u2_07_meter_180_clean.jpeg", "u2_07_hak_63a_clean.jpeg", "u2_07_roof_slope_clean.jpeg"}
            ],
            "voice": None,
            "expected_items": u7_items,
            "expected_risk_keywords": [],
            "expected_ready_teams": ["planning", "offer", "grid", "crew", "homeowner"],
            "narrative_brief": (
                "Write a realistic 36-segment English consultation between 'Consultant' and 'Homeowner' at a clean, modern, unobstructed detached home ready for PV + heat pump.\n"
                "Include ALL THREE patterns WITHOUT creating any technical risk or unresolved blocker on Radio items:\n"
                "- CORRECTION: Homeowner guesses the roof tiles are 'beaver tail clay', Consultant checks closely and corrects: 'No, these are interlocking Frankfurt concrete pan tiles at a 32-degree roof inclination.'\n"
                "- HEDGE: Homeowner hedges on the home energy management controller ('I am honestly not sure if we really need smart energy management... alright yes, I definitely want the home energy management controller').\n"
                "- CONTRADICTION: Early on under special requests Homeowner says 'We want a huge 15 kWh battery and full backup power right away', then near the end contradicts themselves: 'Actually skip the battery and backup power for now, just put an empty conduit for a future wallbox.'\n"
                "- State EVERY item cleanly and unambiguously: target solar capacity 10-15 kWp (12 kWp), preferred installation window within 3 months (consistent — NO contradiction on installation window!), no other installer quotes collected (No), NOT a historic monument (No), facade scaffolding easily possible on flat paved walkway (Possible), main electrical distribution panel is modern with spare DIN-rail bay and needs NO upgrading (No), NO current solar generation on site (No), § 14a EnWG Module 1 (flat rebate), primary electricity meter serial number 1EMH0012345678, domestic hot water via central hot water cylinder (300 L tank), NO existing solar thermal collectors (No), clearance to nearest neighbour Over 20 m (about 30 m across open garden), tightest corridor and stair dimensions 96 cm wide and 2.15 m high, boiler room remarks: 2012 gas condensing boiler with 300 L storage cylinder and spacious 2.45 m high ceiling.\n"
                "- IMPORTANT: Do NOT mention any asbestos, chimney, dormer, tree shading, narrow passage, low ceiling, steep stairs, conservatory, or 35 A fuse."
            ),
        },
        {
            "id": "u2-08-de-complete-custom",
            "label": "DE Custom-v1 COMPLETE (0 missing, 0 risks -> 5/5 ready)",
            "language": "de",
            "checklist_kind": "custom-v1",
            "checklist_path": CUSTOM_CHECKLIST_REL,
            "complete": True,
            "owned_photos": ["u2_08_cabinet_modern_clean.jpeg", "u2_08_tile_frankfurt_clean.jpeg", "u2_08_boiler_tank_clean.jpeg"],
            "extra_bundle_photos": [
                p
                for p in all_complete_clean_photos
                if p not in {"u2_08_cabinet_modern_clean.jpeg", "u2_08_tile_frankfurt_clean.jpeg", "u2_08_boiler_tank_clean.jpeg"}
            ],
            "voice": None,
            "expected_items": u8_items,
            "expected_risk_keywords": [],
            "expected_ready_teams": ["planning", "offer", "grid", "crew", "homeowner"],
            "narrative_brief": (
                "Write a realistic 36-segment GERMAN (Deutsch) consultation between 'Berater' and 'Hausbesitzerin' in einem modernen, gepflegten Einfamilienhaus ohne technische Hindernisse. Every single segment MUST be in natural German!\n"
                "Include ALL THREE patterns WITHOUT creating any technical risk or unresolved conflict on Radio fields:\n"
                "- CORRECTION: Hausbesitzerin schätzt die Dachneigung auf 45 Grad, Berater misst nach und korrigiert eindeutig: 'Es sind genau 35 Grad Dachneigung und intakte dunkle Frankfurter Pfannen aus Beton.'\n"
                "- HEDGE: Hausbesitzerin zögert beim Energiemanagement ('Ich bin mir erst unsicher, ob wir einen Energiemanager brauchen... okay ja, wir möchten den Home Energy Management Controller unbedingt dabei haben').\n"
                "- CONTRADICTION: Bei den Sonderwünschen sagt Hausbesitzerin zuerst 'Wir wollen sofort einen großen Batteriespeicher mit Ersatzstrom', widerspricht sich aber am Ende klar: 'Lassen wir den Batteriespeicher vorerst doch weg, legen Sie einfach nur ein Leerrohr für eine spätere Wallbox.'\n"
                "- State EVERY field clearly in German: Zielgröße PV-Anlage 6 bis 10 kWp (ca. 8,5 kWp), gewünschter Installationszeitraum in 4 bis 6 Monaten (einheitlich, kein Widerspruch beim Zeitraum!), noch keine anderen Angebote eingeholt (Nein), kein Denkmalschutz (Nein), Fassadengerüst problemlos möglich auf ebenem Weg (Möglich / Possible), moderner Hager-Zählerschrank mit freiem Zählerplatz braucht KEIN Upgrade (Nein), aktuell keine Solaranlage oder Balkonkraftwerk vorhanden (Nein), § 14a EnWG Modul 2 (separater Zähler), Hauptstromzähler-Seriennummer 1ISK0098765432, Warmwasser über zentralen 300-Liter-Warmwasserspeicher, keine Solarthermie-Kollektoren vorhanden (Nein), Abstand zum nächsten Nachbargrundstück über 20 Meter (ca. 35 Meter freier Garten), breiter Kellerzugang 98 cm breit und 2,18 m hoch, Heizungsraum-Hinweise: Gas-Brennwertgerät Baujahr 2015 mit 300-Liter-Speicher, viel Platz und 2,50 m Deckenhöhe.\n"
                "- IMPORTANT: Mention NO asbestos, NO chimney/dormer/shading, NO tight door/steep stairs, NO low ceiling, NO conservatory, NO 35 A fuse."
            ),
        },
    ]


def _prompt_for_unseen2_visit(spec: dict[str, Any]) -> str:
    answer_lines = []
    omitted_voice_lines = []
    for _iid, item_spec in spec["expected_items"].items():
        if item_spec.get("from_voice"):
            omitted_voice_lines.append(
                f"- {item_spec['title']} [OMIT FROM TRANSCRIPT — covered later in voice note!]"
            )
            continue
        st = item_spec["status"]
        answer_lines.append(f"- {item_spec['title']} [{st}]: {item_spec['expected_label']}")

    voice_block = ""
    if omitted_voice_lines:
        voice_block = (
            "\n\nItems that MUST NOT appear in this transcript (they will be spoken later in a separate voice note):\n"
            + "\n".join(omitted_voice_lines)
        )

    return (
        "You are creating a realistic synthetic site-visit transcript for evaluating a solar PV and heat pump checklist copilot.\n"
        "Generate a natural, grounded spoken conversation between a consultant and a homeowner walking around the house.\n\n"
        "Ground-truth answers to weave naturally into the dialogue (items marked [missing] MUST NOT be mentioned at all):\n"
        + "\n".join(answer_lines)
        + voice_block
        + "\n\nScenario & required conversational dynamics:\n"
        + spec["narrative_brief"]
        + "\n\nFormatting rules:\n"
        "1. Return 34-42 chronological segments with monotonically increasing timeSeconds (e.g. 5.0 to ~1150.0).\n"
        "2. Keep individual segments 1-3 sentences long, sounding like real spoken dialogue.\n"
        "3. Every non-missing, non-voice ground-truth answer must be stated explicitly and unambiguously.\n"
        "4. NEVER mention any [missing] item or any [OMIT FROM TRANSCRIPT] item, even to say it is unknown."
    )


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return round(wf.getnframes() / float(wf.getframerate()), 2)


def generate_unseen2(
    out_dir: Path = DEFAULT_UNSEEN2_DIR,
    *,
    force: bool = False,
    model: str = DEFAULT_MODEL,
) -> dict[str, Any]:
    _load_dotenv_if_needed()
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is not set; add it to .env or environment.")
    if not os.environ.get("GRADIUM_API_KEY"):
        raise RuntimeError("GRADIUM_API_KEY is not set; add it to .env or environment.")

    reonic_cl = json.loads(REONIC_CHECKLIST_PATH.read_text(encoding="utf-8"))
    custom_cl = build_second_checklist()

    out_dir = confined_path(DATA_ROOT, Path(out_dir).absolute())
    out_dir.mkdir(parents=True, exist_ok=True)
    visits_dir = out_dir / "visits"
    transcripts_dir = out_dir / "transcripts"
    photos_dir = out_dir / "photos"
    audio_dir = out_dir / "audio"
    for d in (visits_dir, transcripts_dir, photos_dir, audio_dir):
        d.mkdir(parents=True, exist_ok=True)

    custom_cl_path = out_dir / "checklist.custom.json"
    _write_text(out_dir, custom_cl_path, json.dumps(custom_cl, indent=2, ensure_ascii=False) + "\n")
    logger.info("wrote %s", custom_cl_path.relative_to(REPO_ROOT))

    photo_catalog = _build_photo_catalog(reonic_cl, custom_cl)
    visit_specs = _build_unseen2_specs(reonic_cl, custom_cl)
    client = genai.Client()

    def _run_photo(fname: str, pspec: dict[str, Any]) -> tuple[str, int]:
        out_path = confined_path(photos_dir, fname)
        if force or not out_path.is_file():
            logger.info("generating photo %s via %s", fname, IMAGE_MODEL)
            _generate_image(client, pspec["prompt"], out_path)
            logger.info("saved photo %s (%d bytes)", fname, out_path.stat().st_size)
        else:
            logger.info("reusing existing photo %s", fname)
        return fname, out_path.stat().st_size

    def _run_transcript(spec: dict[str, Any]) -> tuple[str, Path]:
        vid = spec["id"]
        tx_path = transcripts_dir / f"{vid}.json"
        if force or not tx_path.is_file():
            logger.info("generating transcript %s (%s)", vid, spec["language"])
            tx = _generate_transcript(client, _prompt_for_unseen2_visit(spec), model=model)
            _write_text(out_dir, tx_path, json.dumps(tx, indent=2, ensure_ascii=False) + "\n")
            logger.info("generated %s (%d segments)", tx_path.name, len(tx.get("segments", [])))
        else:
            logger.info("reusing existing transcript %s", tx_path.name)
        return vid, tx_path

    def _run_voice(spec: dict[str, Any]) -> tuple[str, Path | None, float]:
        voice = spec.get("voice")
        if not voice:
            return spec["id"], None, 0.0
        rel = Path("audio") / voice["filename"]
        audio_path = confined_path(out_dir, rel)
        if force or not audio_path.is_file():
            logger.info("synthesizing voice note %s (%s)", voice["filename"], voice["language"])
            dur = synthesize_speech_to_file(
                voice["text"],
                out_dir,
                rel,
                voice_id=voice["voice_id"],
                language=voice["language"],
            )
            logger.info("saved voice note %s (%.1fs)", voice["filename"], dur)
            return spec["id"], audio_path, dur
        dur = _wav_duration(audio_path)
        logger.info("reusing existing voice note %s (%.1fs)", voice["filename"], dur)
        return spec["id"], audio_path, dur

    with ThreadPoolExecutor(max_workers=6) as pool:
        photo_futs = [pool.submit(_run_photo, fname, pspec) for fname, pspec in photo_catalog.items()]
        tx_futs = [pool.submit(_run_transcript, s) for s in visit_specs]

        for fut in photo_futs:
            fut.result()
        tx_by_id = dict(fut.result() for fut in tx_futs)

    # Gradium caps concurrent WebSocket sessions at 2, so synthesize voice notes sequentially.
    voice_by_id: dict[str, tuple[Path | None, float]] = {}
    for s in visit_specs:
        if s.get("voice"):
            vid, apath, dur = _run_voice(s)
            voice_by_id[vid] = (apath, dur)

    manifests: list[dict[str, Any]] = []
    for spec in visit_specs:
        vid = spec["id"]
        tx_path = tx_by_id[vid]
        audio_path, audio_dur = voice_by_id.get(vid, (None, 0.0))

        owned_entries = []
        for fname in spec["owned_photos"]:
            pspec = photo_catalog[fname]
            p_path = photos_dir / fname
            slots = (
                pspec.get("expected_slots_custom", pspec["expected_slots"])
                if spec["checklist_kind"] == "custom-v1"
                else pspec["expected_slots"]
            )
            owned_entries.append(
                {
                    "path": str(p_path.relative_to(REPO_ROOT)),
                    "filename": fname,
                    "description": pspec["description"],
                    "expected_slots": slots,
                    "expected_quality": pspec["expected_quality"],
                }
            )

        extra_entries = []
        for fname in spec.get("extra_bundle_photos", []):
            pspec = photo_catalog[fname]
            p_path = photos_dir / fname
            slots = pspec.get("expected_slots_custom", pspec["expected_slots"])
            extra_entries.append(
                {
                    "path": str(p_path.relative_to(REPO_ROOT)),
                    "filename": fname,
                    "description": pspec["description"],
                    "expected_slots": slots,
                    "expected_quality": pspec["expected_quality"],
                }
            )

        voice_item_ids = [iid for iid, ispec in spec["expected_items"].items() if ispec.get("from_voice")]
        manifest_doc = {
            "id": vid,
            "label": spec["label"],
            "language": spec["language"],
            "checklist_kind": spec["checklist_kind"],
            "checklist_path": spec["checklist_path"],
            "complete": spec["complete"],
            "transcript_path": str(tx_path.relative_to(REPO_ROOT)),
            "audio_path": str(audio_path.relative_to(REPO_ROOT)) if audio_path else None,
            "audio_duration_seconds": audio_dur if audio_path else None,
            "voice_expected_item_ids": voice_item_ids,
            "photos": owned_entries,
            "extra_bundle_photos": extra_entries,
            "expected_items": spec["expected_items"],
            "expected_risk_keywords": spec["expected_risk_keywords"],
            "expected_ready_teams": spec["expected_ready_teams"],
        }
        _write_text(out_dir, visits_dir / f"{vid}.json", json.dumps(manifest_doc, indent=2, ensure_ascii=False) + "\n")
        manifests.append(manifest_doc)

    summary = {
        "visits": len(manifests),
        "photos": len(photo_catalog),
        "poor_photos": sum(1 for p in photo_catalog.values() if p["expected_quality"] != "ok"),
        "voice_notes": len(voice_by_id),
        "voice_durations_s": {vid: dur for vid, (_, dur) in voice_by_id.items()},
        "image_model": IMAGE_MODEL,
        "text_model": model,
    }
    logger.info("unseen-2 generation complete: %s", json.dumps(summary))
    return summary


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Generate unseen-2 multimodal eval dataset (8 visits, 24 photos, 4 voice notes).")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_UNSEEN2_DIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--force", action="store_true", help="Regenerate existing transcripts, photos, and voice notes")
    args = parser.parse_args()
    summary = generate_unseen2(args.out_dir, force=args.force, model=args.model)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
