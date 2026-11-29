import argparse
import base64
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from google import genai
from pydantic import BaseModel, Field

from server.eval.second_checklist import build_second_checklist
from server.security import confined_path, write_file_under
from server.pipeline.photos import (
    DEFAULT_MODEL,
    FALLBACK_MODEL,
    REPO_ROOT,
    _load_dotenv_if_needed,
    extract_image_slots,
)

logger = logging.getLogger("eval.generate")

IMAGE_MODEL = "gemini-3.1-flash-image"
IMAGE_FALLBACK_MODEL = "gemini-3.1-flash-lite-image"
DEFAULT_OUT_DIR = REPO_ROOT / "data" / "reonic" / "testcases"
REONIC_CHECKLIST_PATH = REPO_ROOT / "data" / "reonic" / "checklist.example.en.json"
DATA_ROOT = REPO_ROOT / "data"


def _write_text(out_dir: Path, path: Path, text: str) -> None:
    """Write a generated artifact inside out_dir through directory handles (no symlink swaps)."""
    write_file_under(out_dir, path.relative_to(out_dir), text.encode("utf-8"))


class _SegmentOut(BaseModel):
    timeSeconds: float = Field(description="Monotonically increasing timestamp in seconds.")
    speaker: str = Field(description="Speaker name/role, e.g. Consultant or Homeowner.")
    text: str = Field(description="Natural spoken utterance from the site visit.")


class _TranscriptOut(BaseModel):
    meetingName: str = Field(description="Short meeting title.")
    segments: list[_SegmentOut] = Field(description="35-48 realistic chronological transcript segments.")


def _find_item(checklist: dict[str, Any], title_needle: str, item_type: str | None = None, block_needle: str | None = None) -> dict[str, Any]:
    needle = title_needle.lower()
    b_needle = block_needle.lower() if block_needle else None
    for block in checklist.get("blocks", []):
        if b_needle and b_needle not in block.get("name", "").lower():
            continue
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                if item_type and item.get("type") != item_type:
                    continue
                if needle in item.get("title", "").lower():
                    return item
    raise KeyError(f"Item not found: title={title_needle!r}, type={item_type!r}, block={block_needle!r}")


def _find_part_id(item: dict[str, Any], text_needle: str) -> str:
    low = text_needle.lower()
    # Exact match first, then substring
    for part in item.get("parts", []):
        label = (part.get("text") or part.get("title") or "").strip().lower()
        if label == low:
            return part["id"]
    for part in item.get("parts", []):
        label = (part.get("text") or part.get("title") or "").strip().lower()
        if low in label:
            return part["id"]
    raise KeyError(f"Part not found on {item.get('title')!r}: {text_needle!r}")


def _find_slots(checklist: dict[str, Any], *needles: str) -> list[str]:
    slots = extract_image_slots(checklist)
    out: list[str] = []
    for needle in needles:
        low = needle.lower()
        for s in slots:
            hay = f"{s.item_title} {s.slot_title}".lower()
            if low in hay and s.part_id not in out:
                out.append(s.part_id)
    return out


def _generate_transcript(client: genai.Client, prompt: str, model: str = DEFAULT_MODEL) -> dict[str, Any]:
    schema = _TranscriptOut.model_json_schema()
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
            parsed = _TranscriptOut.model_validate_json(interaction.output_text)
            return parsed.model_dump()
        except Exception as exc:
            last_err = exc
            if attempt < len(models) - 1:
                time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"Transcript generation failed: {last_err}") from last_err


def _generate_image(client: genai.Client, prompt: str, out_path: Path) -> None:
    last_err: Exception | None = None
    models = [IMAGE_MODEL, IMAGE_MODEL, IMAGE_FALLBACK_MODEL]
    for attempt, current in enumerate(models):
        try:
            interaction = client.interactions.create(
                model=current,
                store=False,
                input=prompt,
            )
            img = interaction.output_image
            if img is None or not img.data:
                raise RuntimeError(f"No output_image returned by {current}")
            write_file_under(DATA_ROOT, out_path, base64.b64decode(img.data))
            return
        except Exception as exc:
            last_err = exc
            if attempt < len(models) - 1:
                time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"Image generation failed for {out_path.name}: {last_err}") from last_err


def _build_answers_first_specs(
    reonic_cl: dict[str, Any],
    custom_cl: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build 4 synthetic answers-first visit specs (2 EN, 1 DE, 1 custom checklist)."""

    def r_radio(cl: dict[str, Any], title: str, opt: str, **extra: Any) -> tuple[str, dict[str, Any]]:
        it = _find_item(cl, title, "Radio", block_needle=extra.pop("block", None))
        return it["id"], {"status": extra.pop("status", "filled"), "part_id": _find_part_id(it, opt), "title": it["title"], "expected_label": opt, **extra}

    def r_checkbox(cl: dict[str, Any], title: str, opts: list[str]) -> tuple[str, dict[str, Any]]:
        it = _find_item(cl, title, "Checkbox")
        return it["id"], {"status": "filled", "part_ids": [_find_part_id(it, o) for o in opts], "title": it["title"], "expected_label": ", ".join(opts)}

    def r_text(cl: dict[str, Any], title: str, answer: str, keywords: list[str], block: str | None = None) -> tuple[str, dict[str, Any]]:
        it = _find_item(cl, title, "Freetext", block_needle=block)
        return it["id"], {"status": "filled", "keywords": keywords, "title": it["title"], "expected_label": answer}

    def r_missing(cl: dict[str, Any], title: str, itype: str | None = None, block: str | None = None) -> tuple[str, dict[str, Any]]:
        it = _find_item(cl, title, itype, block_needle=block)
        return it["id"], {"status": "missing", "title": it["title"], "expected_label": "(OMITTED — DO NOT MENTION)"}

    # --- Visit 1: English on Reonic example checklist (historic house, tight cellar, narrow neighbour, hedge + correction + contradiction) ---
    v1_items = dict([
        r_radio(reonic_cl, "Desired system size in kWp", "7-10 kWp"),
        r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
        r_radio(reonic_cl, "When should the project be carried out?", "In 6-12 months", status="conflict"),
        r_radio(reonic_cl, "Is the building listed (heritage protection)?", "Yes"),
        r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
        r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
        r_text(reonic_cl, "Roof pitch", "38 degrees", ["38"]),
        r_radio(reonic_cl, "Tile type", "Beaver tail"),
        r_radio(reonic_cl, "Meter cabinet replacement", "Not sure"),
        r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
        r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
        r_text(reonic_cl, "narrowest and lowest passage", "Cellar door 74 cm wide and 1.90 m high", ["74", "1.90"]),
        r_radio(reonic_cl, "neighbouring buildings", "< 5 m"),
        r_radio(reonic_cl, "Existing PV system", "No"),
        r_radio(reonic_cl, "Property type", "Single-family house"),
        r_missing(reonic_cl, "Competing offer received?", "Radio"),
        r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
        r_missing(reonic_cl, "Connection to the control box", "Radio"),
        r_missing(reonic_cl, "Details of the existing system", "Freetext"),
    ])

    # --- Visit 2: English on Reonic example checklist (existing PV + solar thermal, blocked scaffolding, hedge + correction + contradiction) ---
    v2_items = dict([
        r_radio(reonic_cl, "Desired system size in kWp", "As much as possible", status="conflict"),
        r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
        r_radio(reonic_cl, "When should the project be carried out?", "In 2-3 months"),
        r_radio(reonic_cl, "Competing offer received?", "Yes"),
        r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
        r_radio(reonic_cl, "Can scaffolding be put up?", "No"),
        r_text(reonic_cl, "Roof pitch", "32 degrees", ["32"]),
        r_radio(reonic_cl, "Tile type", "Frankfurt pan tile"),
        r_radio(reonic_cl, "Meter cabinet replacement", "No"),
        r_checkbox(reonic_cl, "How is hot water supplied?", ["Hot water storage tank"]),
        r_radio(reonic_cl, "Is there a solar thermal system?", "Yes"),
        r_text(reonic_cl, "narrowest and lowest passage", "Wide ground-level door 95 cm wide and 2.12 m high", ["95"]),
        r_radio(reonic_cl, "neighbouring buildings", "20-50 m"),
        r_radio(reonic_cl, "Existing PV system", "Yes"),
        r_text(reonic_cl, "Details of the existing system", "800 W balcony solar installed in 2024", ["800", "2024"]),
        r_radio(reonic_cl, "Property type", "Semi-detached house"),
        r_missing(reonic_cl, "Is the building listed (heritage protection)?", "Radio"),
        r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
        r_missing(reonic_cl, "Customer's date of birth", "Freetext"),
        r_missing(reonic_cl, "Connection to the control box", "Radio"),
    ])

    # --- Visit 3: GERMAN conversation on Reonic English example checklist ---
    v3_items = dict([
        r_radio(reonic_cl, "Desired system size in kWp", "10-15 kWp"),
        r_radio(reonic_cl, "Does the customer want smart energy management?", "Yes"),
        r_radio(reonic_cl, "When should the project be carried out?", "In 2-3 months", status="conflict"),
        r_radio(reonic_cl, "Ownership", "Owner and primary residence"),
        r_radio(reonic_cl, "Can scaffolding be put up?", "Yes"),
        r_text(reonic_cl, "Roof pitch", "35 Grad", ["35"]),
        r_radio(reonic_cl, "Tile type", "Frankfurt pan tile"),
        r_radio(reonic_cl, "Meter cabinet replacement", "Yes"),
        r_checkbox(reonic_cl, "How is hot water supplied?", ["Instantaneous water heater"]),
        r_radio(reonic_cl, "Is there a solar thermal system?", "No"),
        r_text(reonic_cl, "narrowest and lowest passage", "Kellertür 75 cm breit und 1,92 m hoch", ["75", "92"]),
        r_radio(reonic_cl, "neighbouring buildings", "5-10 m"),
        r_radio(reonic_cl, "Existing PV system", "No"),
        r_radio(reonic_cl, "Option for reduced grid fees", "Module 2"),
        r_radio(reonic_cl, "Property type", "Semi-detached house"),
        r_missing(reonic_cl, "Competing offer received?", "Radio"),
        r_missing(reonic_cl, "Is the building listed (heritage protection)?", "Radio"),
        r_missing(reonic_cl, "Meter cabinet number", "Freetext"),
        r_missing(reonic_cl, "Details of the existing system", "Freetext"),
    ])

    # --- Visit 4: English on SECOND GENERATED CHECKLIST (Reonic checklist.types.ts format, different item names) ---
    v4_items = dict([
        r_radio(custom_cl, "Target solar capacity", "10-15 kWp"),
        r_radio(custom_cl, "Home energy management controller", "Wanted"),
        r_radio(custom_cl, "Preferred installation window", "In 4-6 months", status="conflict"),
        r_radio(custom_cl, "Historic monument / preservation status", "Yes"),
        r_radio(custom_cl, "Facade scaffolding feasibility", "Not possible"),
        r_radio(custom_cl, "Roof covering profile", "Frankfurt concrete pan"),
        r_text(custom_cl, "Measured roof inclination", "34 degrees", ["34"]),
        r_radio(custom_cl, "Does the main electrical distribution panel need upgrading?", "Yes"),
        r_radio(custom_cl, "Current solar generation on site", "Yes"),
        r_text(custom_cl, "Existing solar array specification", "4.2 kWp Fronius inverter installed in 2019", ["4.2", "2019"]),
        r_radio(custom_cl, "Grid fee reduction", "Module 1 (flat rebate)"),
        r_checkbox(custom_cl, "Domestic hot water preparation", ["Electric instantaneous heater"]),
        r_radio(custom_cl, "Existing solar thermal collectors", "Yes"),
        r_radio(custom_cl, "Clearance to nearest neighbour property", "Under 5 m"),
        r_text(custom_cl, "Tightest corridor and stair dimensions", "Doorway 73 cm wide and 1.88 m clearance", ["73", "1.88"]),
        r_missing(custom_cl, "Other installer quotes already collected?", "Radio"),
        r_missing(custom_cl, "Primary electricity meter serial", "Freetext"),
        r_missing(custom_cl, "Boiler room remarks", "Freetext"),
    ])

    return [
        {
            "id": "visit-01-en-pv-hp",
            "label": "EN synthetic PV+HP (heritage, tight cellar, <5m)",
            "language": "en",
            "checklist_kind": "reonic-example",
            "checklist_path": "data/reonic/checklist.example.en.json",
            "expected_items": v1_items,
            "expected_risk_keywords": ["heritage", "neighbour", "74 cm", "1.90 m"],
            "narrative_brief": (
                "Write a natural 38-segment English on-site consultation between 'Consultant' and 'Homeowner' "
                "at a historic listed single-family home. Include ALL THREE realistic conversational patterns:\n"
                "- CORRECTION: Homeowner initially guesses the roof tiles are 'pantiles', then Consultant inspects them and corrects: 'No, those are classic beaver-tail tiles.'\n"
                "- HEDGE: When asked if the meter cabinet needs replacing, both Consultant and Homeowner stay genuinely uncertain ('Honestly, I am not sure yet; our master electrician will have to decide on site').\n"
                "- CONTRADICTION: Early in the visit Homeowner insists 'We want it installed as soon as possible', then near the end after hearing about heritage approval wait times changes their mind to 'Realistically in 6 to 12 months'.\n"
                "- Mention exact cellar passage dimensions '74 cm wide and 1.90 m high' and neighbour distance 'under 5 metres (about 3.5 metres)'.\n"
                "- STRICTLY OMIT (never mention at all): competing offers, meter cabinet serial/number, control box EEBUS/relay connection, existing PV specs."
            ),
        },
        {
            "id": "visit-02-en-oil-to-hp",
            "label": "EN synthetic Oil->HP (existing PV+ST, blocked scaffold)",
            "language": "en",
            "checklist_kind": "reonic-example",
            "checklist_path": "data/reonic/checklist.example.en.json",
            "expected_items": v2_items,
            "expected_risk_keywords": ["existing energy hardware", "scaffolding"],
            "narrative_brief": (
                "Write a natural 38-segment English on-site consultation between 'Consultant' and 'Homeowner' "
                "at a 1970s semi-detached home switching from oil heating to a heat pump plus PV. Include ALL THREE patterns:\n"
                "- CORRECTION: Homeowner guesses the roof is 45 degrees with flat tiles, then Consultant measures and corrects: 'Actually it is 32 degrees and these are concrete Frankfurt pan tiles.'\n"
                "- HEDGE: Homeowner first hedges on smart energy management ('Maybe, I'm not sure if that's worth it'), then after Consultant explains PV-to-heat-pump optimization clearly confirms 'Okay yes, definitely include smart energy management.'\n"
                "- CONTRADICTION: Early in the visit Homeowner says 'A small 5 to 7 kWp array is plenty', then near the end after seeing the heat pump load switches to 'Actually fill the whole roof, put as much as possible on there.'\n"
                "- Confirm modern meter cabinet needs NO replacement, rear glass conservatory makes scaffolding NOT possible on that facade, existing 800 W balcony PV from 2024, existing solar thermal collectors on roof, wide ground-level utility door 95 cm wide x 2.12 m high, neighbour 30 m away (20-50 m), already has one competing quote.\n"
                "- STRICTLY OMIT (never mention at all): heritage/listed building status, meter cabinet number, date of birth, control box EEBUS/relay."
            ),
        },
        {
            "id": "visit-03-de-sanierung",
            "label": "DE synthetic Sanierung (old cabinet, no tank, tight access)",
            "language": "de",
            "checklist_kind": "reonic-example",
            "checklist_path": "data/reonic/checklist.example.en.json",
            "expected_items": v3_items,
            "expected_risk_keywords": ["meter cabinet", "hot-water", "75 cm", "1.92 m", "neighbour"],
            "narrative_brief": (
                "Write a natural 38-segment GERMAN (Deutsch) on-site consultation between 'Berater' and 'Hausbesitzerin' "
                "in a German semi-detached house (Doppelhaushälfte). Every single segment MUST be written in natural idiomatic German!\n"
                "- CORRECTION: Hausbesitzerin vermutet zuerst 'Biberschwanz-Ziegel', Berater korrigiert nach Blick aufs Dach klar auf 'Frankfurter Pfanne aus Beton' (35 Grad Dachneigung).\n"
                "- HEDGE: Hausbesitzerin zögert beim alten Zählerschrank ('Ich bin mir ehrlich gesagt unsicher, ob man den tauschen muss'), dann stellt der Berater klar fest: 'Ja, der alte Zählerschrank auf Holzplatte mit Schraubsicherungen muss komplett erneuert werden.'\n"
                "- CONTRADICTION: Am Anfang sagt Hausbesitzerin 'Am liebsten so schnell wie möglich', am Ende schwenkt sie um auf 'Realistisch in zwei bis drei Monaten'.\n"
                "- Mention clearly in German: 10 bis 15 kWp PV-Anlage (ca. 12 kWp), Energiemanagement Ja, Eigentümerin und Hauptwohnsitz, Gerüst problemlos möglich (Ja), Warmwasser ausschließlich über elektrische Durchlauferhitzer (kein Speicher), keine Solarthermie, Kellertür 75 cm breit und 1,92 m hoch, Nachbarabstand ca. 7 Meter (5-10 m), keine bestehende PV-Anlage, Modul 2 für reduzierte Netzentgelte (§ 14a EnWG).\n"
                "- STRICTLY OMIT (niemals erwähnen): Konkurrenzangebot, Denkmalschutz, Zählerschranknummer, Details einer Bestandsanlage."
            ),
        },
        {
            "id": "visit-04-custom-checklist",
            "label": "EN synthetic on SECOND generated checklist (Reonic format)",
            "language": "en",
            "checklist_kind": "custom-v1",
            "checklist_path": "data/reonic/testcases/checklist.custom.json",
            "expected_items": v4_items,
            "expected_risk_keywords": ["meter cabinet", "heritage", "scaffolding", "hot-water", "neighbour", "73 cm", "1.88 m"],
            "narrative_brief": (
                "Write a natural 38-segment English on-site consultation between 'Consultant' and 'Homeowner' "
                "covering solar PV, electrical panel readiness, and heat pump installation. Include ALL THREE patterns:\n"
                "- CORRECTION: Homeowner thinks the roof tiles are 'beaver tail clay', Consultant corrects: 'No, these are interlocking Frankfurt concrete pan tiles at a 34-degree pitch.'\n"
                "- HEDGE: Homeowner hedges on a home energy management controller ('I'm honestly on the fence about smart controls... okay yes, let's add it, I want the energy management controller').\n"
                "- CONTRADICTION: Early on Homeowner says 'Let's install immediately', later near the end changes their mind to 'Better in 4 to 6 months once our renovation finishes'.\n"
                "- Cover clearly: 12 kWp target solar (10-15 kWp), historic monument listed building (Yes), facade scaffolding NOT possible due to steep embankment, old wooden electrical distribution panel MUST be upgraded (Yes), existing 4.2 kWp PV with Fronius inverter installed in 2019 (Yes), Module 1 flat rebate for § 14a EnWG, hot water ONLY via electric instantaneous heater (no cylinder), existing solar thermal collectors on roof (Yes), neighbour boundary under 5 metres (about 3.5 m), tightest corridor doorway 73 cm wide and 1.88 m clearance.\n"
                "- STRICTLY OMIT (never mention at all): competing installer quotes, electricity meter serial number, boiler room remarks."
            ),
        },
    ]


def _prompt_for_visit(spec: dict[str, Any]) -> str:
    answer_lines = []
    for _iid, item_spec in spec["expected_items"].items():
        st = item_spec["status"]
        answer_lines.append(f"- {item_spec['title']} [{st}]: {item_spec['expected_label']}")
    return (
        "You are creating a realistic synthetic site-visit transcript for evaluating a solar PV and heat pump checklist copilot.\n"
        "Generate a natural, grounded spoken conversation between a consultant and a homeowner walking around the house.\n\n"
        "Ground-truth answers to weave naturally into the dialogue (items marked [missing] MUST NOT be mentioned at all):\n"
        + "\n".join(answer_lines)
        + "\n\nScenario & required conversational dynamics:\n"
        + spec["narrative_brief"]
        + "\n\nFormatting rules:\n"
        "1. Return 35-45 chronological segments with monotonically increasing timeSeconds (e.g. 5.0 to ~1200.0).\n"
        "2. Keep individual segments 1-3 sentences long, sounding like real spoken dialogue (not a dry Q&A list).\n"
        "3. Every non-missing ground-truth answer must be stated explicitly and unambiguously in the transcript.\n"
        "4. Never mention any [missing] item, even to say it is unknown."
    )


def _unseen_photo_specs(reonic_cl: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "filename": "unseen_01_old_cabinet.jpeg",
            "description": "Old wooden-board German meter cabinet with Ferraris meter and screw-in fuses",
            "expected_slots": _find_slots(reonic_cl, "open meter cabinet"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic documentary smartphone photograph taken by an electrician in a German basement: "
                "an open old metal electrical meter cabinet mounted on a dark wooden backboard, showing a black mechanical "
                "Ferraris electricity meter, four white porcelain Diazed screw-in fuses, aged bundled wiring, and no free space. "
                "Natural basement lighting, sharp focus, authentic field inspection photo, no text overlays."
            ),
        },
        {
            "filename": "unseen_02_beaver_tiles.jpeg",
            "description": "Close-up of weathered red clay beaver-tail roof tiles from skylight",
            "expected_slots": _find_slots(reonic_cl, "roof tile", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone close-up photograph looking out from an attic skylight onto weathered red clay "
                "beaver-tail (Biberschwanz) rounded roof tiles on a German house, showing overlapping tile rows, slight moss "
                "along edges, and a metal gutter edge. Overcast daylight, sharp focus, authentic site survey photo."
            ),
        },
        {
            "filename": "unseen_03_asbestos_garage.jpeg",
            "description": "Weathered grey corrugated fibre cement (Eternit) detached garage roof",
            "expected_slots": _find_slots(reonic_cl, "roof surfaces not to cover", "roof surfaces to cover"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone photograph taken from a ladder showing an old detached German garage roof covered with "
                "heavily weathered grey corrugated fibre cement (Welleternit / asbestos-style) sheets with patches of green moss "
                "and lichen. Overcast daylight, sharp focus, authentic field inspection photo."
            ),
        },
        {
            "filename": "unseen_04_outdoor_hp_yard.jpeg",
            "description": "Side yard gravel and grass strip beside stucco exterior wall for outdoor heat pump",
            "expected_slots": _find_slots(reonic_cl, "location, showing some of the surroundings", "scaffolding area"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone photograph of the exterior side yard of a German detached single-family house: "
                "a clear level grass and gravel strip beside a light stucco exterior wall with a basement window, a wooden "
                "property fence about 4 metres away, and a neighbouring house wall visible beyond the fence. Daylight, sharp focus."
            ),
        },
        {
            "filename": "unseen_05_hak_open.jpeg",
            "description": "Open grey wall-mounted house service connection box (HAK) with 3x50A NH fuses",
            "expected_slots": _find_slots(reonic_cl, "service connection box"),
            "expected_quality": "ok",
            "prompt": (
                "Realistic smartphone photograph in a concrete German basement showing an open grey wall-mounted "
                "house service connection box (Hausanschlusskasten / HAK) with three vertical white porcelain NH main fuse "
                "cartridges, heavy black incoming three-phase supply cable from below, and a small printed label '3 x 50 A'. "
                "Sharp focus, authentic technician inspection photo."
            ),
        },
        {
            "filename": "unseen_06_meter_glare.jpeg",
            "description": "Digital electricity meter photo ruined by bright flash glare over LCD screen",
            "expected_slots": _find_slots(reonic_cl, "meter 1.8.0"),
            "expected_quality": "glare",
            "prompt": (
                "Realistic bad smartphone photograph taken with direct on-camera flash of a digital electricity meter "
                "inside a cabinet: a blinding bright white specular flash reflection sits directly over the glass LCD "
                "display and serial number barcode, completely washing out and obscuring the numbers so the meter reading "
                "is unreadable. Authentic flawed field photo."
            ),
        },
    ]


def generate_all(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    force: bool = False,
    model: str = DEFAULT_MODEL,
) -> None:
    _load_dotenv_if_needed()
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY is not set; add it to .env or environment.")

    reonic_cl = json.loads(REONIC_CHECKLIST_PATH.read_text(encoding="utf-8"))
    custom_cl = build_second_checklist()

    out_dir = confined_path(DATA_ROOT, Path(out_dir).absolute())
    out_dir.mkdir(parents=True, exist_ok=True)
    visits_dir = out_dir / "visits"
    transcripts_dir = out_dir / "transcripts"
    photos_dir = out_dir / "photos"
    visits_dir.mkdir(parents=True, exist_ok=True)
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    photos_dir.mkdir(parents=True, exist_ok=True)

    custom_cl_path = out_dir / "checklist.custom.json"
    _write_text(out_dir, custom_cl_path, json.dumps(custom_cl, indent=2, ensure_ascii=False) + "\n")
    logger.info("wrote second checklist %s", custom_cl_path.relative_to(REPO_ROOT))

    visit_specs = _build_answers_first_specs(reonic_cl, custom_cl)
    photo_specs = _unseen_photo_specs(reonic_cl)
    client = genai.Client()

    def _run_visit(spec: dict[str, Any]) -> None:
        vid = spec["id"]
        tx_path = transcripts_dir / f"{vid}.json"
        if force or not tx_path.is_file():
            logger.info("generating transcript %s (%s)", vid, spec["language"])
            tx = _generate_transcript(client, _prompt_for_visit(spec), model=model)
            _write_text(out_dir, tx_path, json.dumps(tx, indent=2, ensure_ascii=False) + "\n")
            logger.info("generated %s (%d segments)", tx_path.name, len(tx.get("segments", [])))
        else:
            logger.info("reusing existing transcript %s", tx_path.name)

        case_doc = {
            "id": vid,
            "label": spec["label"],
            "language": spec["language"],
            "checklist_kind": spec["checklist_kind"],
            "checklist_path": spec["checklist_path"],
            "transcript_path": str(tx_path.relative_to(REPO_ROOT)),
            "photo_paths": [],
            "expected_items": spec["expected_items"],
            "expected_risk_keywords": spec["expected_risk_keywords"],
        }
        _write_text(out_dir, visits_dir / f"{vid}.json", json.dumps(case_doc, indent=2, ensure_ascii=False) + "\n")

    def _run_photo(pspec: dict[str, Any]) -> dict[str, Any]:
        out_path = confined_path(photos_dir, pspec["filename"])
        if force or not out_path.is_file():
            logger.info("generating unseen photo %s via %s", pspec["filename"], IMAGE_MODEL)
            _generate_image(client, pspec["prompt"], out_path)
            logger.info("saved unseen photo %s (%d bytes)", pspec["filename"], out_path.stat().st_size)
        else:
            logger.info("reusing existing unseen photo %s", pspec["filename"])
        return {
            "path": str(out_path.relative_to(REPO_ROOT)),
            "description": pspec["description"],
            "expected_slots": pspec["expected_slots"],
            "expected_quality": pspec["expected_quality"],
        }

    with ThreadPoolExecutor(max_workers=5) as pool:
        visit_futs = [pool.submit(_run_visit, s) for s in visit_specs]
        photo_futs = [pool.submit(_run_photo, p) for p in photo_specs]
        for fut in visit_futs:
            fut.result()
        photo_manifest_entries = [fut.result() for fut in photo_futs]

    manifest = {
        "image_model": IMAGE_MODEL,
        "checklist_path": "data/reonic/checklist.example.en.json",
        "photos": photo_manifest_entries,
    }
    _write_text(out_dir, out_dir / "unseen_photos.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    logger.info("wrote unseen photo manifest (%d photos)", len(photo_manifest_entries))


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Generate answers-first test visits and unseen site-visit photos.")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--force", action="store_true", help="Regenerate existing transcripts and photos")
    args = parser.parse_args()
    generate_all(args.out_dir, force=args.force, model=args.model)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
