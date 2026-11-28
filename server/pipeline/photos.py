import argparse
import base64
import hashlib
import json
import logging
import mimetypes
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from google import genai
from pydantic import BaseModel, Field

logger = logging.getLogger("pipeline.photos")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CACHE_DIR = REPO_ROOT / "data" / ".cache" / "photo_triage"
DEFAULT_MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"
PROMPT_VERSION = "v1"

PhotoQuality = Literal["ok", "blurry", "glare", "finger", "dark"]


@dataclass(frozen=True)
class ImageSlot:
    code: str
    part_id: str
    item_id: str
    block: str
    segment: str
    item_title: str
    item_description: str
    slot_title: str
    slot_description: str


class _TriageModelOutput(BaseModel):
    shows: str = Field(
        description="Concise 1-2 sentence factual description of what the photo shows."
    )
    quality: PhotoQuality = Field(
        description=(
            "Photo usability: 'ok' if main subject is clear and inspectable; "
            "'glare' if flash/reflection obscures key details like a meter display; "
            "'finger' if a finger/hand obstructs the lens; "
            "'blurry' if out of focus; 'dark' if too dark to inspect."
        )
    )
    slot_codes: list[str] = Field(
        description=(
            "0, 1, or 2 matching slot codes from the provided checklist slots, "
            "ordered with the primary best-matching slot first. Use [] if no slot fits."
        )
    )
    facts: list[str] = Field(
        description=(
            "Short factual observations relevant to PV/heat-pump planning "
            "(e.g. tile type, old vs modern meter cabinet, screw-in fuses, asbestos corrugated roof, "
            "main fuse amps, shading/obstacles, existing PV/solar thermal/wallbox, hot water tank "
            "vs instantaneous heater, meter reading, neighbour distance)."
        )
    )


def _load_dotenv_if_needed() -> None:
    if os.environ.get("GEMINI_API_KEY"):
        return
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def extract_image_slots(checklist: dict[str, Any]) -> list[ImageSlot]:
    slots: list[ImageSlot] = []
    for block in checklist.get("blocks", []):
        block_name = block.get("name", "")
        for segment in block.get("segments", []):
            seg_name = segment.get("name", "")
            for item in segment.get("items", []):
                if item.get("type") != "Image":
                    continue
                for part in item.get("parts", []):
                    code = f"S{len(slots) + 1}"
                    slots.append(
                        ImageSlot(
                            code=code,
                            part_id=part["id"],
                            item_id=item["id"],
                            block=block_name,
                            segment=seg_name,
                            item_title=item.get("title", ""),
                            item_description=item.get("description", ""),
                            slot_title=part.get("title", ""),
                            slot_description=part.get("description", ""),
                        )
                    )
    return slots


def _slots_fingerprint(slots: list[ImageSlot]) -> str:
    payload = [
        (s.code, s.part_id, s.block, s.segment, s.item_title, s.slot_title)
        for s in slots
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _build_prompt(slots: list[ImageSlot]) -> str:
    slot_lines = []
    for s in slots:
        desc_parts = [p for p in (s.item_description, s.slot_description) if p and p != s.slot_title]
        desc_suffix = f" ({'; '.join(desc_parts)})" if desc_parts else ""
        slot_lines.append(
            f"- {s.code}: [{s.block} > {s.segment}] {s.item_title} — {s.slot_title}{desc_suffix}"
        )

    return (
        "You are an expert German solar PV and heat pump site-visit assessor.\n"
        "Inspect the site-visit photo and classify it for the installer's checklist.\n\n"
        "Available checklist photo slots:\n"
        + "\n".join(slot_lines)
        + "\n\nClassification rules:\n"
        "1. Pick the primary best-matching slot code first; optionally add a second slot code only when "
        "the photo genuinely serves two slots (for example, identical Meter 1.8.0 slots in both PV and Heat pump "
        "grid registration, or a boiler room showing both the current heating system and clear floor space for a new indoor unit).\n"
        "2. Distinguish carefully:\n"
        "   - 'Roof tile': close-up of roof tiles (from ladder/window) showing tile shape/material.\n"
        "   - 'Solar thermal system, outside view': roof photo showing solar thermal collectors (usually 2-3 panels with copper pipes), NOT multi-panel PV arrays.\n"
        "   - 'Roof surfaces not to cover': roof surface unsuitable for PV (e.g. weathered corrugated fibre cement / potential asbestos roof).\n"
        "   - 'Roof surfaces to cover': broader exterior view of a roof slope or flat roof.\n"
        "   - 'Scaffolding area': house exterior wall/eaves and ground underneath (walkway, conservatory, steep slope/bushes) showing scaffolding feasibility.\n"
        "   - 'Heat pump location outdoors': outdoor spot for the heat pump unit showing surroundings, yard/stakes, or distance to neighbouring buildings.\n"
        "   - 'Open meter cabinet': full/wide view of an open electrical meter cabinet showing meters, fuses/breakers, and space.\n"
        "   - 'Meter 1.8.0': close-up of a single electricity meter display/dial (even if glare hides the reading).\n"
        "   - 'Service connection box': wall-mounted house connection box (HAK), closed or open with 3 heavy NH main fuses and thick supply cable.\n"
        "   - 'Wall penetration, inside' / 'Wall penetration, outside': wall spot (often marked with a pencil/chalk '+') for core drilling.\n"
        "   - Use [] if no slot fits (e.g. an EV wallbox charger in a garage, or a small under-sink bathroom electric water heater).\n"
        "3. Quality: use 'ok' whenever the main subject is sharp and inspectable (normal dim basement lighting or an overhead bulb outside the critical area is still 'ok'). "
        "Use 'glare' if reflection/flash obscures the meter reading or subject, 'finger' if a finger/hand blocks the lens, 'blurry' if out of focus, 'dark' if too dark to inspect.\n"
        "4. In 'facts', list concise observable domain details (e.g. old wooden-board meter cabinet with screw-in fuses, modern cabinet with spare space, "
        "corrugated fibre cement roof / possible asbestos, tile type such as Frankfurt pan or beaver tail, cracked tiles, shading tree/chimney/dormer/skylights/dish, "
        "main fuse rating like 3 x 35 A, existing PV / solar thermal / wallbox, gas vs oil boiler, hot water tank vs combi/instantaneous heater, meter reading, narrow alley <5m, half-timbered heritage risk)."
    )


def _guess_mime_type(filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed if guessed and guessed.startswith("image/") else "image/jpeg"


def _cache_file_path(
    cache_dir: Path, image_hash: str, slots_hash: str, model: str
) -> Path:
    safe_model = model.replace("/", "_").replace(":", "_")
    return cache_dir / f"{image_hash}_{slots_hash}_{safe_model}_{PROMPT_VERSION}.json"


def _call_gemini_vision(
    client: genai.Client,
    image_bytes: bytes,
    mime_type: str,
    prompt: str,
    model: str,
) -> _TriageModelOutput:
    encoded = base64.b64encode(image_bytes).decode("utf-8")
    schema = _TriageModelOutput.model_json_schema()
    last_err: Exception | None = None
    models_to_try = [model, model, FALLBACK_MODEL if model != FALLBACK_MODEL else model]

    for attempt, current_model in enumerate(models_to_try):
        try:
            interaction = client.interactions.create(
                model=current_model,
                store=False,
                input=[
                    {"type": "text", "text": prompt},
                    {
                        "type": "image",
                        "data": encoded,
                        "mime_type": mime_type,
                    },
                ],
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            if not interaction.output_text:
                raise RuntimeError(f"Empty output_text from {current_model}")
            return _TriageModelOutput.model_validate_json(interaction.output_text)
        except Exception as exc:
            last_err = exc
            err_text = str(exc)
            transient = any(code in err_text for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED"))
            if not transient or attempt == len(models_to_try) - 1:
                break
            delay = 2 ** (attempt + 1)
            logger.warning(
                "transient Gemini error on %s (%s); retrying in %ss",
                current_model,
                type(exc).__name__,
                delay,
            )
            time.sleep(delay)

    raise RuntimeError(
        f"Gemini photo triage failed after retries: {last_err}; check GEMINI_API_KEY and quota."
    ) from last_err


def triage_photo_bytes(
    filename: str,
    image_bytes: bytes,
    checklist: dict[str, Any],
    *,
    client: genai.Client | None = None,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Triage one photo into checklist image slots with SHA-256 disk caching."""
    slots = extract_image_slots(checklist)
    code_to_part_id = {s.code: s.part_id for s in slots}
    image_hash = hashlib.sha256(image_bytes).hexdigest()
    slots_hash = _slots_fingerprint(slots)

    cache_path = (
        _cache_file_path(cache_dir, image_hash, slots_hash, model)
        if (use_cache and cache_dir is not None)
        else None
    )
    if cache_path is not None and cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        # Always return the caller's filename even when another file shares identical bytes.
        cached["file"] = filename
        return cached

    if client is None:
        _load_dotenv_if_needed()
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is not set; add it to .env or environment.")
        client = genai.Client()

    prompt = _build_prompt(slots)
    mime_type = _guess_mime_type(filename)
    parsed = _call_gemini_vision(client, image_bytes, mime_type, prompt, model)

    mapped_slots: list[str] = []
    for code in parsed.slot_codes:
        part_id = code_to_part_id.get(code.strip())
        if part_id and part_id not in mapped_slots:
            mapped_slots.append(part_id)

    result: dict[str, Any] = {
        "file": filename,
        "sha256": image_hash,
        "shows": parsed.shows.strip(),
        "quality": parsed.quality,
        "slots": mapped_slots,
        "facts": [f.strip() for f in parsed.facts if f.strip()],
    }

    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return result


def triage_photo(
    image_path: Path,
    checklist: dict[str, Any],
    *,
    client: genai.Client | None = None,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> dict[str, Any]:
    return triage_photo_bytes(
        image_path.name,
        image_path.read_bytes(),
        checklist,
        client=client,
        cache_dir=cache_dir,
        model=model,
        use_cache=use_cache,
    )


def to_photo_info(triage_result: dict[str, Any]) -> dict[str, Any]:
    """Project internal triage output to the BRIEF.md PhotoInfo contract."""
    return {
        "file": triage_result["file"],
        "shows": triage_result["shows"],
        "quality": triage_result["quality"],
        "slots": list(triage_result["slots"]),
    }


def triage_photos(
    image_paths: list[Path],
    checklist: dict[str, Any],
    *,
    client: genai.Client | None = None,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
    max_workers: int = 6,
) -> list[dict[str, Any]]:
    """Triage a batch of photos in parallel while preserving input order."""
    if not image_paths:
        return []
    if client is None:
        _load_dotenv_if_needed()
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is not set; add it to .env or environment.")
        client = genai.Client()

    results: list[dict[str, Any] | None] = [None] * len(image_paths)
    with ThreadPoolExecutor(max_workers=min(max_workers, len(image_paths))) as pool:
        future_to_idx = {
            pool.submit(
                triage_photo,
                path,
                checklist,
                client=client,
                cache_dir=cache_dir,
                model=model,
                use_cache=use_cache,
            ): idx
            for idx, path in enumerate(image_paths)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            results[idx] = future.result()

    return [r for r in results if r is not None]


def evaluate_against_labels(
    checklist_path: Path,
    labels_path: Path,
    images_dir: Path,
    *,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
    max_workers: int = 6,
) -> dict[str, Any]:
    checklist = json.loads(checklist_path.read_text(encoding="utf-8"))
    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    slot_names = {s.part_id: f"{s.item_title} — {s.slot_title}" for s in extract_image_slots(checklist)}

    paths = [images_dir / entry["file"] for entry in labels]
    preds = triage_photos(
        paths,
        checklist,
        cache_dir=cache_dir,
        model=model,
        use_cache=use_cache,
        max_workers=max_workers,
    )

    slot_hits = 0
    primary_hits = 0
    quality_hits = 0
    mismatches: list[dict[str, Any]] = []

    for label, pred in zip(labels, preds, strict=True):
        expected_slots: list[str] = label["slots"]
        pred_slots: list[str] = pred["slots"]

        if not expected_slots:
            matched_any = len(pred_slots) == 0
            matched_primary = matched_any
        else:
            pred_primary = pred_slots[0] if pred_slots else None
            matched_primary = pred_primary == expected_slots[0]
            # Right slot: primary prediction lands in an acceptable ground-truth slot,
            # or ground-truth primary slot is in the predicted slots.
            matched_any = (pred_primary in expected_slots) or (expected_slots[0] in pred_slots)

        if matched_any:
            slot_hits += 1
        if matched_primary:
            primary_hits += 1
        if pred["quality"] == label["quality"]:
            quality_hits += 1

        if not matched_any or pred["quality"] != label["quality"]:
            mismatches.append(
                {
                    "file": label["file"],
                    "expected_slots": [slot_names.get(s, s) for s in expected_slots],
                    "predicted_slots": [slot_names.get(s, s) for s in pred_slots],
                    "expected_quality": label["quality"],
                    "predicted_quality": pred["quality"],
                    "shows": pred["shows"],
                }
            )

    total = len(labels)
    return {
        "total": total,
        "slot_hits": slot_hits,
        "slot_accuracy": slot_hits / total if total else 0.0,
        "primary_hits": primary_hits,
        "primary_accuracy": primary_hits / total if total else 0.0,
        "quality_hits": quality_hits,
        "quality_accuracy": quality_hits / total if total else 0.0,
        "mismatches": mismatches,
    }


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Run Gemini vision photo triage or evaluate against T17 labels.")
    parser.add_argument("--eval", action="store_true", help="Evaluate against data/reonic/photo_labels.json")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini model ID (default: {DEFAULT_MODEL})")
    parser.add_argument("--no-cache", action="store_true", help="Bypass SHA-256 disk cache")
    parser.add_argument("--workers", type=int, default=6, help="Max parallel API calls")
    args = parser.parse_args()

    reonic = REPO_ROOT / "data" / "reonic"
    if args.eval:
        summary = evaluate_against_labels(
            reonic / "checklist.example.en.json",
            reonic / "photo_labels.json",
            reonic / "images",
            model=args.model,
            use_cache=not args.no_cache,
            max_workers=args.workers,
        )
        print(
            f"EVAL model={args.model} total={summary['total']} "
            f"slot_accuracy={summary['slot_hits']}/{summary['total']} ({summary['slot_accuracy']:.1%}) "
            f"primary_exact={summary['primary_hits']}/{summary['total']} ({summary['primary_accuracy']:.1%}) "
            f"quality_accuracy={summary['quality_hits']}/{summary['total']} ({summary['quality_accuracy']:.1%})"
        )
        for m in summary["mismatches"]:
            print(
                f"  MISMATCH {m['file']}: "
                f"slots exp={m['expected_slots']} pred={m['predicted_slots']} | "
                f"qual exp={m['expected_quality']} pred={m['predicted_quality']}"
            )
        return 0 if summary["slot_accuracy"] >= 0.80 else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
