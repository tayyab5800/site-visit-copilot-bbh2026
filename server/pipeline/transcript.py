import argparse
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from google import genai
from pydantic import BaseModel, Field

from server.security import cache_mac_key, read_file_under, write_file_under
from server.pipeline.photos import (
    DEFAULT_MODEL,
    FALLBACK_MODEL,
    REPO_ROOT,
    _load_dotenv_if_needed,
)

logger = logging.getLogger("pipeline.transcript")

DEFAULT_CACHE_DIR = REPO_ROOT / "data" / ".cache" / "transcript_facts"
PROMPT_VERSION = "v2"
QUESTION_TYPES = {"Radio", "Checkbox", "Freetext"}

SpeakerRole = Literal["consultant", "homeowner", "unknown"]


@dataclass(frozen=True)
class ChecklistOption:
    code: str
    part_id: str
    text: str


@dataclass(frozen=True)
class ChecklistQuestion:
    code: str
    item_id: str
    item_type: str
    block: str
    segment: str
    title: str
    description: str
    options: tuple[ChecklistOption, ...]


class _CitationOutput(BaseModel):
    segment: int = Field(description="Exact 0-based segment index from [SEG <index> ...] in the transcript.")
    quote: str = Field(description="Exact verbatim quote copied from that transcript segment.")


class _FactOutput(BaseModel):
    item_code: str = Field(
        description=(
            "Matching checklist question code like 'Q1', or empty string '' for an important "
            "site-visit risk/planning fact that does not map to a single question."
        )
    )
    option_codes: list[str] = Field(
        description=(
            "For Radio questions, list with the single matching option code (e.g. ['O2']); "
            "for Checkbox questions, list of all applicable option codes; "
            "for Freetext or general facts, empty list []."
        )
    )
    proposed_text: str = Field(
        description="Concise proposed answer text for Freetext questions, or empty string '' if not Freetext."
    )
    fact: str = Field(description="Short factual statement grounded directly in the cited transcript quotes.")
    speaker_role: SpeakerRole = Field(
        description="Who stated this fact: 'consultant', 'homeowner', or 'unknown'."
    )
    confidence: float = Field(description="Confidence score between 0.0 and 1.0.")
    citations: list[_CitationOutput] = Field(
        description="One or more exact transcript segment citations supporting this fact."
    )
    note: str = Field(
        description=(
            "Optional context such as homeowner uncertainty, consultant correction, or contradiction "
            "with an earlier statement. Use empty string '' if none."
        )
    )


class _TranscriptExtractionOutput(BaseModel):
    facts: list[_FactOutput] = Field(
        description="All checklist-relevant facts and planning risks explicitly supported by the transcript."
    )


def normalize_segments(transcript: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw = transcript["segments"] if isinstance(transcript, dict) else transcript
    segments: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw):
        segments.append(
            {
                "index": idx,
                "timeSeconds": float(seg.get("timeSeconds", seg.get("time", 0.0))),
                "speaker": str(seg.get("speaker", "Unknown")),
                "text": str(seg.get("text", "")),
            }
        )
    return segments


def extract_checklist_questions(checklist: dict[str, Any]) -> list[ChecklistQuestion]:
    questions: list[ChecklistQuestion] = []
    for block in checklist.get("blocks", []):
        block_name = block.get("name", "")
        for segment in block.get("segments", []):
            seg_name = segment.get("name", "")
            for item in segment.get("items", []):
                itype = item.get("type")
                if itype not in QUESTION_TYPES:
                    continue
                options = tuple(
                    ChecklistOption(
                        code=f"O{o_idx + 1}",
                        part_id=part["id"],
                        text=part.get("text", ""),
                    )
                    for o_idx, part in enumerate(item.get("parts", []))
                )
                questions.append(
                    ChecklistQuestion(
                        code=f"Q{len(questions) + 1}",
                        item_id=item["id"],
                        item_type=itype,
                        block=block_name,
                        segment=seg_name,
                        title=item.get("title", ""),
                        description=item.get("description", ""),
                        options=options,
                    )
                )
    return questions


def canonical_checklist(node: Any) -> Any:
    """The checklist without runtime `result` fields: what a cache key must cover."""
    if isinstance(node, dict):
        return {k: canonical_checklist(v) for k, v in node.items() if k != "result"}
    if isinstance(node, list):
        return [canonical_checklist(v) for v in node]
    return node


def _facts_cache_key(segments: list[dict[str, Any]], meeting_name: str, checklist: dict[str, Any]) -> str:
    """SHA-256 over every prompt input (segments, meeting name, whole checklist), so no other request shares it."""
    payload = {
        "segments": [(s["index"], s["timeSeconds"], s["speaker"], s["text"]) for s in segments],
        "meeting": meeting_name,
        "checklist": canonical_checklist(checklist),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _facts_mac(cache_key: str, facts: list[Any]) -> str:
    blob = cache_key + "\n" + json.dumps(facts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hmac.new(cache_mac_key(), blob.encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_signed_facts(raw: bytes, cache_key: str) -> list[Any] | None:
    """Cached facts only if this server signed them for exactly this cache key."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("facts"), list):
        return None
    if not hmac.compare_digest(str(doc.get("mac", "")), _facts_mac(cache_key, doc["facts"])):
        logger.warning("ignoring a transcript cache file with a bad signature")
        return None
    return doc["facts"]


def _signed_facts_doc(cache_key: str, facts: list[Any]) -> bytes:
    doc = {"v": 1, "mac": _facts_mac(cache_key, facts), "facts": facts}
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _rebuild_cached_facts(
    facts: Any, segments: list[dict[str, Any]], questions: list[ChecklistQuestion]
) -> list[dict[str, Any]]:
    """Rebuild every field of a cached fact from the checklist and transcript; drop anything that doesn't fit."""
    if not isinstance(facts, list):
        return []
    by_item = {q.item_id: q for q in questions}
    rebuilt: list[dict[str, Any]] = []
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        item_id = fact.get("item_id")
        question = by_item.get(item_id) if item_id else None
        if item_id and question is None:
            continue
        allowed_parts = [o.part_id for o in question.options] if question else []
        cached_parts = fact.get("proposed_part_ids") or []
        if not isinstance(cached_parts, list) or any(pid not in allowed_parts for pid in cached_parts):
            continue
        evidence = []
        for ev in fact.get("evidence") or []:
            idx = ev.get("segment") if isinstance(ev, dict) else None
            quote = ev.get("quote") if isinstance(ev, dict) else None
            if not (isinstance(idx, int) and isinstance(quote, str) and 0 <= idx < len(segments)):
                continue
            matched = _find_verbatim_substring(quote, segments[idx]["text"])
            if matched is not None:
                evidence.append(
                    {"kind": "transcript", "segment": idx, "time": segments[idx]["timeSeconds"], "quote": matched}
                )
        if not evidence:
            continue
        try:
            confidence = max(0.0, min(1.0, float(fact.get("confidence", 0.0))))
        except (TypeError, ValueError):
            continue
        entry: dict[str, Any] = {
            "item_id": question.item_id if question else None,
            "item_title": question.title if question else None,
            "item_type": question.item_type if question else None,
            "proposed_part_ids": list(cached_parts),
            "proposed_text": str(fact["proposed_text"])[:2000] if fact.get("proposed_text") else None,
            "fact": str(fact.get("fact") or "")[:2000],
            "speaker_role": str(fact.get("speaker_role") or "unknown")[:40],
            "confidence": round(confidence, 3),
            "evidence": evidence,
        }
        if fact.get("note"):
            entry["note"] = str(fact["note"])[:2000]
        rebuilt.append(entry)
    return rebuilt


def _format_transcript(segments: list[dict[str, Any]]) -> str:
    lines = []
    for seg in segments:
        lines.append(
            f"[SEG {seg['index']} | {seg['timeSeconds']:.2f}s | {seg['speaker']}] {seg['text']}"
        )
    return "\n".join(lines)


def _build_prompt(
    questions: list[ChecklistQuestion],
    segments: list[dict[str, Any]],
    meeting_name: str = "",
) -> str:
    q_lines = []
    for q in questions:
        desc = f" — {q.description}" if q.description else ""
        if q.options:
            opts = ", ".join(f"{o.code}={o.text}" for o in q.options)
            q_lines.append(
                f"- {q.code} ({q.item_type}) [{q.block} > {q.segment}] {q.title}{desc} | Options: {opts}"
            )
        else:
            q_lines.append(
                f"- {q.code} ({q.item_type}) [{q.block} > {q.segment}] {q.title}{desc}"
            )

    header = f"Meeting: {meeting_name}\n\n" if meeting_name else ""
    return (
        "You are an expert German solar PV and heat pump site-visit analyst.\n"
        "Extract factual answers and planning-relevant observations from the site-visit transcript.\n\n"
        "Checklist questions:\n"
        + "\n".join(q_lines)
        + "\n\nRules:\n"
        "1. NEVER invent or assume answers not explicitly stated in the transcript. If a question is never discussed, omit it.\n"
        "2. Every single fact MUST cite one or more exact [SEG <index>] indices and copy a verbatim quote from that segment.\n"
        "3. When the same question appears in multiple checklist blocks (e.g. Grid operator registration for both PV system and Heat pump), "
        "emit a fact for each matching Q-code.\n"
        "4. Preserve disagreements, corrections, and changed minds: if a speaker revises an earlier preference or estimate later in the visit "
        "(e.g. changing target schedule or system scope after hearing technical constraints), or the consultant corrects a homeowner's technical guess "
        "(e.g. roof construction, electrical setup, or heating components), emit separate facts for each statement and explain the change/correction in 'note'.\n"
        "5. For Radio questions, pick the single matching option code in option_codes (e.g. ['O2']). "
        "For Checkbox questions, include all applicable option codes. For Freetext questions, put a concise grounded answer in proposed_text.\n"
        "6. Also emit general planning/risk facts (item_code='') for critical domain issues not captured by a single choice question "
        "(e.g. electrical panel or grid-connection constraints, tight access dimensions or ceiling height, suspected hazardous materials, "
        "roof condition or shading, existing energy/utility installations, or open follow-up requirements).\n\n"
        + header
        + "Transcript:\n"
        + _format_transcript(segments)
    )


def _find_verbatim_substring(quote: str, text: str) -> str | None:
    q = quote.strip().strip('"').strip("'")
    if not q:
        return None
    idx = text.find(q)
    if idx != -1:
        return text[idx : idx + len(q)]
    lower_idx = text.lower().find(q.lower())
    if lower_idx != -1:
        return text[lower_idx : lower_idx + len(q)]
    return None


def _ground_citation(
    citation: _CitationOutput, segments: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if not segments:
        return None
    n = len(segments)
    seg_idx = citation.segment

    # 1. Exact/case-insensitive substring match on the cited segment
    if 0 <= seg_idx < n:
        matched = _find_verbatim_substring(citation.quote, segments[seg_idx]["text"])
        if matched is not None:
            return {
                "kind": "transcript",
                "segment": seg_idx,
                "time": segments[seg_idx]["timeSeconds"],
                "quote": matched,
            }

    # 2. Check nearby segments (+/- 3) in case of slight index drift
    if 0 <= seg_idx < n:
        for offset in (1, -1, 2, -2, 3, -3):
            cand = seg_idx + offset
            if 0 <= cand < n:
                matched = _find_verbatim_substring(citation.quote, segments[cand]["text"])
                if matched is not None:
                    return {
                        "kind": "transcript",
                        "segment": cand,
                        "time": segments[cand]["timeSeconds"],
                        "quote": matched,
                    }

    # 3. Search entire transcript for a long enough quote (>= 12 chars)
    cleaned = citation.quote.strip().strip('"').strip("'")
    if len(cleaned) >= 12:
        for cand_seg in segments:
            matched = _find_verbatim_substring(cleaned, cand_seg["text"])
            if matched is not None:
                return {
                    "kind": "transcript",
                    "segment": cand_seg["index"],
                    "time": cand_seg["timeSeconds"],
                    "quote": matched,
                }

    return None


def _call_gemini_transcript(
    client: genai.Client,
    prompt: str,
    model: str,
) -> _TranscriptExtractionOutput:
    schema = _TranscriptExtractionOutput.model_json_schema()
    last_err: Exception | None = None
    models_to_try = [model, model, FALLBACK_MODEL if model != FALLBACK_MODEL else model]

    for attempt, current_model in enumerate(models_to_try):
        try:
            interaction = client.interactions.create(
                model=current_model,
                store=False,
                input=prompt,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            if not interaction.output_text:
                raise RuntimeError(f"Empty output_text from {current_model}")
            return _TranscriptExtractionOutput.model_validate_json(interaction.output_text)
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
        f"Gemini transcript extraction failed after retries: {last_err}; check GEMINI_API_KEY and quota."
    ) from last_err


def _cache_file_name(key: str, model: str) -> str:
    safe_model = model.replace("/", "_").replace(":", "_")
    return f"{key}_{safe_model}_{PROMPT_VERSION}.json"


def extract_transcript_facts(
    transcript: dict[str, Any] | list[dict[str, Any]],
    checklist: dict[str, Any],
    *,
    client: genai.Client | None = None,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Extract checklist-grounded facts with verified segment IDs, timestamps, and verbatim quotes."""
    segments = normalize_segments(transcript)
    if not segments:
        return []

    meeting_name = transcript.get("meetingName", "") if isinstance(transcript, dict) else ""
    questions = extract_checklist_questions(checklist)
    q_by_code = {q.code: q for q in questions}

    cache_key = _facts_cache_key(segments, meeting_name, checklist)
    cache_name = _cache_file_name(cache_key, model)
    if use_cache and cache_dir is not None:
        raw = read_file_under(cache_dir, cache_name)
        cached = _verify_signed_facts(raw, cache_key) if raw is not None else None
        if cached is not None:
            return _rebuild_cached_facts(cached, segments, questions)

    if client is None:
        _load_dotenv_if_needed()
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is not set; add it to .env or environment.")
        client = genai.Client()

    prompt = _build_prompt(questions, segments, meeting_name=meeting_name)
    parsed = _call_gemini_transcript(client, prompt, model)

    grounded_facts: list[dict[str, Any]] = []
    for raw_fact in parsed.facts:
        evidence: list[dict[str, Any]] = []
        seen_cites: set[tuple[int, str]] = set()
        for cite in raw_fact.citations:
            grounded = _ground_citation(cite, segments)
            if grounded is None:
                continue
            key = (grounded["segment"], grounded["quote"])
            if key not in seen_cites:
                seen_cites.add(key)
                evidence.append(grounded)

        # Drop any ungrounded fact rather than hallucinating evidence.
        if not evidence:
            continue

        code = raw_fact.item_code.strip()
        question = q_by_code.get(code) if code else None
        if code and question is None:
            # Unknown question code — keep as a general fact instead of emitting a bad item_id.
            logger.debug("ignoring unknown question code %s", code)

        part_ids: list[str] = []
        if question is not None and question.options:
            opt_map = {o.code: o.part_id for o in question.options}
            for o_code in raw_fact.option_codes:
                pid = opt_map.get(o_code.strip())
                if pid and pid not in part_ids:
                    part_ids.append(pid)
            if question.item_type == "Radio" and len(part_ids) > 1:
                part_ids = part_ids[:1]

        proposed_text = raw_fact.proposed_text.strip() or None
        confidence = max(0.0, min(1.0, float(raw_fact.confidence)))
        note = raw_fact.note.strip() or None

        entry: dict[str, Any] = {
            "item_id": question.item_id if question else None,
            "item_title": question.title if question else None,
            "item_type": question.item_type if question else None,
            "proposed_part_ids": part_ids,
            "proposed_text": proposed_text,
            "fact": raw_fact.fact.strip(),
            "speaker_role": raw_fact.speaker_role,
            "confidence": round(confidence, 3),
            "evidence": evidence,
        }
        if note:
            entry["note"] = note
        grounded_facts.append(entry)

    if use_cache and cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_file_under(cache_dir, cache_name, _signed_facts_doc(cache_key, grounded_facts))

    return grounded_facts


def validate_facts_against_transcript(
    facts: list[dict[str, Any]],
    transcript: dict[str, Any] | list[dict[str, Any]],
    checklist: dict[str, Any],
) -> list[str]:
    """Return validation errors if any fact has bad item/part IDs or ungrounded citations."""
    segments = normalize_segments(transcript)
    valid_items: dict[str, set[str]] = {}
    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                valid_items[item["id"]] = {p["id"] for p in item.get("parts", [])}

    errors: list[str] = []
    if not facts:
        errors.append("No facts extracted from transcript.")
        return errors

    for idx, f in enumerate(facts):
        iid = f.get("item_id")
        if iid is not None:
            if iid not in valid_items:
                errors.append(f"fact[{idx}] unknown item_id {iid}")
            else:
                for pid in f.get("proposed_part_ids", []):
                    if pid not in valid_items[iid]:
                        errors.append(f"fact[{idx}] unknown part_id {pid} for item {iid}")
        ev_list = f.get("evidence", [])
        if not ev_list:
            errors.append(f"fact[{idx}] has empty evidence")
        for ev in ev_list:
            if ev.get("kind") != "transcript":
                errors.append(f"fact[{idx}] invalid evidence kind {ev.get('kind')}")
                continue
            sidx = ev.get("segment")
            if not isinstance(sidx, int) or not (0 <= sidx < len(segments)):
                errors.append(f"fact[{idx}] invalid segment index {sidx}")
                continue
            seg = segments[sidx]
            if ev.get("time") != seg["timeSeconds"]:
                errors.append(f"fact[{idx}] time mismatch on seg {sidx}: {ev.get('time')} != {seg['timeSeconds']}")
            quote = ev.get("quote", "")
            if not quote or quote not in seg["text"]:
                errors.append(f"fact[{idx}] quote not verbatim in seg {sidx}: {quote!r}")
    return errors


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    reonic = REPO_ROOT / "data" / "reonic"
    parser = argparse.ArgumentParser(description="Extract grounded checklist facts from a visit transcript.")
    parser.add_argument(
        "--transcript",
        type=Path,
        default=reonic / "transcript-1.json",
        help="Path to transcript JSON (default: data/reonic/transcript-1.json)",
    )
    parser.add_argument(
        "--checklist",
        type=Path,
        default=reonic / "checklist.example.en.json",
        help="Path to checklist JSON (default: data/reonic/checklist.example.en.json)",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini model ID (default: {DEFAULT_MODEL})")
    parser.add_argument("--no-cache", action="store_true", help="Bypass SHA-256 disk cache")
    args = parser.parse_args()

    transcript = json.loads(args.transcript.read_text(encoding="utf-8"))
    checklist = json.loads(args.checklist.read_text(encoding="utf-8"))
    facts = extract_transcript_facts(
        transcript,
        checklist,
        model=args.model,
        use_cache=not args.no_cache,
    )
    errors = validate_facts_against_transcript(facts, transcript, checklist)

    mapped = [f for f in facts if f["item_id"] is not None]
    general = [f for f in facts if f["item_id"] is None]
    unique_items = len({f["item_id"] for f in mapped})
    total_cites = sum(len(f["evidence"]) for f in facts)

    print(
        f"TRANSCRIPT_FACTS model={args.model} file={args.transcript.name} "
        f"facts={len(facts)} mapped_facts={len(mapped)} unique_items={unique_items} "
        f"general_facts={len(general)} citations={total_cites} errors={len(errors)}"
    )
    for err in errors:
        print(f"  ERROR: {err}")
    for f in facts[:12]:
        ev0 = f["evidence"][0]
        label = f["item_title"] or "(general)"
        print(
            f"  - [{label}] {f['fact']} "
            f"(seg={ev0['segment']} @{ev0['time']}s: \"{ev0['quote'][:90]}\")"
        )
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(_main())
