import copy
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.datastructures import UploadFile

from server.pipeline.photos import triage_photos
from server.pipeline.resolve import resolve_visit
from server.pipeline.transcript import extract_transcript_facts
from server.pipeline.voice import (
    DEFAULT_LANGUAGE,
    GradiumConfigError,
    GradiumVoiceError,
    transcribe_audio_bytes_async,
    transcribe_audio_file,
)
from server.sms import VonageConfigError, VonageSendError, draft_homeowner_sms, send_vonage_sms
from server.store import query_most_missed_items, record_visit

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("server")

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
REONIC_DIR = DATA_DIR / "reonic"
UPLOADS_DIR = DATA_DIR / "uploads"
CHECKLIST_PATH = REONIC_DIR / "checklist.example.en.json"
DEMO_VISIT_PATH = REONIC_DIR / "demo_visit.json"
SAMPLE_PATH = REONIC_DIR / "result.sample.json"
IMAGES_DIR = REONIC_DIR / "images"

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

app = FastAPI(title="Site Visit Copilot API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory store for created and sample visits until ClickHouse analytics lands in T15.
VISITS: dict[str, dict[str, Any]] = {}
VISITS_LOCK = threading.Lock()


class ItemPatchRequest(BaseModel):
    value: Any = None
    note: str | None = None


class AskHomeownerRequest(BaseModel):
    action: Literal["draft", "send"] = "draft"
    message: str | None = None


def _load_json(path: Path, hint: str) -> dict[str, Any]:
    if not path.is_file():
        logger.error("missing %s; %s", path.name, hint)
        raise HTTPException(status_code=404, detail=f"Missing {path.name}; {hint}")
    return json.loads(path.read_text(encoding="utf-8"))


def _missing_result(item: dict[str, Any]) -> dict[str, Any]:
    itype = item.get("type")
    if itype == "Image":
        value: Any = {part["id"]: [] for part in item.get("parts", [])}
    elif itype == "Checkbox":
        value = []
    else:
        value = None
    return {
        "value": value,
        "status": "missing",
        "confidence": 0.0,
        "evidence": [],
    }


def init_empty_checklist(template: dict[str, Any]) -> dict[str, Any]:
    checklist = copy.deepcopy(template)
    for block in checklist.get("blocks", []):
        for segment in block.get("segments", []):
            for item in segment.get("items", []):
                if item.get("type") in FILLABLE_TYPES:
                    item["result"] = _missing_result(item)
                else:
                    item.pop("result", None)
    return checklist


def _is_safe_segment(name: str) -> bool:
    return bool(name) and Path(name).name == name and "/" not in name and "\\" not in name and ".." not in name


def _sanitize_upload_filename(raw_name: str | None, default: str = "photo.jpeg") -> str:
    base = Path(raw_name or default).name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).lstrip(".")
    return cleaned or default


def _save_upload_bytes(upload_dir: Path, raw_name: str | None, content: bytes) -> Path:
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_upload_filename(raw_name)
    stem = Path(safe_name).stem or "photo"
    suffix = Path(safe_name).suffix or ".jpeg"

    candidate = upload_dir / f"{stem}{suffix}"
    counter = 2
    while candidate.exists():
        candidate = upload_dir / f"{stem}_{counter}{suffix}"
        counter += 1

    root = upload_dir.resolve()
    resolved = candidate.resolve()
    if resolved.parent != root:
        raise HTTPException(status_code=400, detail="Invalid upload filename.")
    resolved.write_bytes(content)
    return resolved


def _find_checklist_item(template: dict[str, Any], item_id: str) -> dict[str, Any] | None:
    for block in template.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                if item.get("id") == item_id:
                    return item
    return None


def _build_override_result(item: dict[str, Any], value: Any, note: str | None) -> dict[str, Any]:
    itype = item.get("type")
    if itype not in FILLABLE_TYPES:
        raise HTTPException(status_code=400, detail=f"Item {item['id']} ({itype}) is not editable.")

    valid_parts = {p["id"] for p in item.get("parts", [])}
    override_note = note if note is not None else "Set by installer"

    if itype == "Radio":
        if value is None or value == "":
            return {
                "value": None,
                "status": "missing",
                "confidence": 0.0,
                "evidence": [],
                "note": note or "Cleared by installer",
            }
        if not isinstance(value, str) or value not in valid_parts:
            raise HTTPException(status_code=400, detail=f"Invalid Radio part id for item {item['id']}.")
        return {
            "value": value,
            "status": "filled",
            "confidence": 1.0,
            "evidence": [],
            "note": override_note,
        }

    if itype == "Checkbox":
        if value is None:
            value = []
        if not isinstance(value, list) or not all(isinstance(v, str) and v in valid_parts for v in value):
            raise HTTPException(status_code=400, detail=f"Invalid Checkbox part ids for item {item['id']}.")
        deduped = list(dict.fromkeys(value))
        if not deduped:
            return {
                "value": [],
                "status": "missing",
                "confidence": 0.0,
                "evidence": [],
                "note": note or "Cleared by installer",
            }
        return {
            "value": deduped,
            "status": "filled",
            "confidence": 1.0,
            "evidence": [],
            "note": override_note,
        }

    if itype == "Freetext":
        text = "" if value is None else str(value).strip()
        if not text:
            return {
                "value": None,
                "status": "missing",
                "confidence": 0.0,
                "evidence": [],
                "note": note or "Cleared by installer",
            }
        return {
            "value": text,
            "status": "filled",
            "confidence": 1.0,
            "evidence": [],
            "note": override_note,
        }

    # Image item override
    if not isinstance(value, dict) or not all(
        k in valid_parts and isinstance(v, list) and all(isinstance(f, str) for f in v)
        for k, v in value.items()
    ):
        raise HTTPException(status_code=400, detail=f"Invalid Image slot map for item {item['id']}.")
    normalized = {pid: list(value.get(pid, [])) for pid in valid_parts}
    has_any = any(normalized.values())
    return {
        "value": normalized,
        "status": "filled" if has_any else "missing",
        "confidence": 1.0 if has_any else 0.0,
        "evidence": [],
        "note": override_note if has_any else (note or "Cleared by installer"),
    }


def _merge_transcripts(
    base_transcript: dict[str, Any] | list[dict[str, Any]] | None,
    voice_transcript: dict[str, Any],
) -> dict[str, Any]:
    if base_transcript is None:
        return voice_transcript
    base_segments = (
        list(base_transcript.get("segments", []))
        if isinstance(base_transcript, dict)
        else list(base_transcript)
    )
    offset = float(base_segments[-1].get("timeSeconds", 0.0)) + 1.0 if base_segments else 0.0
    voice_segments = [
        {
            **seg,
            "timeSeconds": round(offset + float(seg.get("timeSeconds", 0.0)), 2),
        }
        for seg in voice_transcript.get("segments", [])
    ]
    merged: dict[str, Any] = (
        dict(base_transcript) if isinstance(base_transcript, dict) else {"meetingName": "Site visit"}
    )
    merged["segments"] = base_segments + voice_segments
    return merged


def _execute_visit_pipeline(visit_id: str) -> None:
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            return
        template = copy.deepcopy(record["template"])
        photo_paths = list(record["photo_paths"])
        transcript = copy.deepcopy(record["transcript"])
        audio_path = record.get("audio_path")
        audio_language = str(record.get("audio_language") or DEFAULT_LANGUAGE)
        upload_dir = record.get("upload_dir")

    try:
        logger.info(
            "pipeline start visit=%s photos=%d transcript=%s audio=%s",
            visit_id,
            len(photo_paths),
            bool(transcript),
            bool(audio_path),
        )
        if audio_path is not None:
            voice_transcript = transcribe_audio_file(audio_path, language=audio_language, use_cache=True)
            transcript = _merge_transcripts(transcript, voice_transcript)
            if upload_dir is not None:
                (upload_dir / "transcript.json").write_text(
                    json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
        photo_results = triage_photos(photo_paths, template, use_cache=True) if photo_paths else []
        transcript_facts = (
            extract_transcript_facts(transcript, template, use_cache=True) if transcript else []
        )
        with VISITS_LOCK:
            current = VISITS.get(visit_id)
            if current is None:
                return
            current["transcript"] = transcript
            overrides = copy.deepcopy(current["overrides"])
            result = resolve_visit(
                template,
                photo_results,
                transcript_facts,
                visit_id=visit_id,
                overrides=overrides,
            )
            current["photo_results"] = photo_results
            current["transcript_facts"] = transcript_facts
            current["result"] = result
            current["state"] = "done"
            current["error"] = None
        record_visit(result)
        logger.info("pipeline done visit=%s flags=%d", visit_id, len(result["flags"]))
    except Exception as exc:
        logger.exception("pipeline failed visit=%s error=%s", visit_id, exc)
        with VISITS_LOCK:
            current = VISITS.get(visit_id)
            if current is not None:
                current["state"] = "failed"
                current["error"] = str(exc)


async def _parse_json_form_field(field: Any, field_name: str) -> Any:
    if field is None:
        return None
    if isinstance(field, UploadFile):
        raw = await field.read()
        if not raw.strip():
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON in {field_name} upload.") from exc
    if isinstance(field, str):
        if not field.strip():
            return None
        try:
            return json.loads(field)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON in {field_name} field.") from exc
    return None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/analytics/most-missed")
def get_most_missed_items(limit: int = 10) -> dict[str, Any]:
    return query_most_missed_items(limit=limit)


@app.post("/voice/transcribe")
async def transcribe_voice_note(request: Request) -> dict[str, Any]:
    form = await request.form()
    upload = next(
        (form.get(k) for k in ("audio", "voice", "file") if isinstance(form.get(k), UploadFile)),
        None,
    )
    if upload is None:
        raise HTTPException(
            status_code=400,
            detail="No audio file uploaded; send multipart field 'audio', 'voice', or 'file'.",
        )

    content = await upload.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded audio file was empty.")

    lang_field = form.get("language")
    language = lang_field.strip() if isinstance(lang_field, str) and lang_field.strip() else DEFAULT_LANGUAGE

    try:
        return await transcribe_audio_bytes_async(
            content,
            filename=upload.filename,
            language=language,
            use_cache=True,
        )
    except (ValueError, GradiumConfigError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GradiumVoiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/visits")
async def create_visit(request: Request) -> Any:
    content_type = request.headers.get("content-type", "").lower()

    if "multipart/form-data" in content_type:
        form = await request.form()
        template = await _parse_json_form_field(form.get("checklist"), "checklist")
        if template is None:
            template = _load_json(CHECKLIST_PATH, "place Reonic's data pack in data/reonic/.")
        elif not isinstance(template, dict):
            raise HTTPException(status_code=400, detail="Checklist must be a JSON object.")

        transcript = await _parse_json_form_field(form.get("transcript"), "transcript")
        if transcript is not None and not isinstance(transcript, (dict, list)):
            raise HTTPException(status_code=400, detail="Transcript must be a JSON object or segment list.")

        visit_id = str(uuid4())
        upload_dir = UPLOADS_DIR / visit_id
        upload_dir.mkdir(parents=True, exist_ok=True)

        if transcript is not None:
            (upload_dir / "transcript.json").write_text(
                json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

        audio_upload = next(
            (form.get(k) for k in ("audio", "voice") if isinstance(form.get(k), UploadFile)),
            None,
        )
        audio_path: Path | None = None
        if audio_upload is not None:
            audio_content = await audio_upload.read()
            if audio_content:
                audio_path = _save_upload_bytes(
                    upload_dir,
                    audio_upload.filename or "voice_note.wav",
                    audio_content,
                )
        lang_field = form.get("language")
        audio_language = (
            lang_field.strip() if isinstance(lang_field, str) and lang_field.strip() else DEFAULT_LANGUAGE
        )

        photo_uploads = [
            item
            for key in ("photos", "photo")
            for item in form.getlist(key)
            if isinstance(item, UploadFile)
        ]
        photo_paths: list[Path] = []
        for upload in photo_uploads:
            content = await upload.read()
            if not content:
                continue
            photo_paths.append(_save_upload_bytes(upload_dir, upload.filename, content))

        with VISITS_LOCK:
            VISITS[visit_id] = {
                "visit_id": visit_id,
                "state": "running",
                "template": template,
                "photo_paths": photo_paths,
                "transcript": transcript,
                "audio_path": audio_path,
                "audio_language": audio_language,
                "photo_results": [],
                "transcript_facts": [],
                "overrides": {},
                "result": None,
                "error": None,
                "upload_dir": upload_dir,
            }

        thread = threading.Thread(target=_execute_visit_pipeline, args=(visit_id,), daemon=True)
        thread.start()
        logger.info(
            "queued visit %s (photos=%d, transcript=%s, audio=%s)",
            visit_id,
            len(photo_paths),
            bool(transcript),
            bool(audio_path),
        )
        return JSONResponse(status_code=202, content={"visitId": visit_id, "status": "running"})

    # JSON or empty body (preserves T6 empty-visit contract and supports JSON transcript runs)
    template = None
    transcript = None
    if "application/json" in content_type:
        body = await request.body()
        if body.strip():
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid JSON body; send valid JSON or an empty request.",
                ) from exc
            if isinstance(payload, dict):
                if isinstance(payload.get("checklist"), dict):
                    template = payload["checklist"]
                if isinstance(payload.get("transcript"), (dict, list)):
                    transcript = payload["transcript"]

    if template is None:
        template = _load_json(CHECKLIST_PATH, "place Reonic's data pack in data/reonic/.")

    visit_id = str(uuid4())
    if transcript is not None:
        upload_dir = UPLOADS_DIR / visit_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / "transcript.json").write_text(
            json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with VISITS_LOCK:
            VISITS[visit_id] = {
                "visit_id": visit_id,
                "state": "running",
                "template": template,
                "photo_paths": [],
                "transcript": transcript,
                "photo_results": [],
                "transcript_facts": [],
                "overrides": {},
                "result": None,
                "error": None,
                "upload_dir": upload_dir,
            }
        thread = threading.Thread(target=_execute_visit_pipeline, args=(visit_id,), daemon=True)
        thread.start()
        return JSONResponse(status_code=202, content={"visitId": visit_id, "status": "running"})

    result = {
        "visitId": visit_id,
        "checklist": init_empty_checklist(template),
        "photos": [],
        "flags": [],
    }
    with VISITS_LOCK:
        VISITS[visit_id] = {
            "visit_id": visit_id,
            "state": "done",
            "template": template,
            "photo_paths": [],
            "transcript": None,
            "photo_results": [],
            "transcript_facts": [],
            "overrides": {},
            "result": result,
            "error": None,
            "upload_dir": None,
        }
    logger.info("created empty visit %s", visit_id)
    return result


@app.get("/visits/sample")
def get_sample_visit() -> dict[str, Any]:
    if not DEMO_VISIT_PATH.is_file():
        return _load_json(SAMPLE_PATH, "create data/reonic/demo_visit.json or result.sample.json.")

    demo = json.loads(DEMO_VISIT_PATH.read_text(encoding="utf-8"))
    visit_id = str(demo.get("visitId") or "sample")
    checklist_file = REONIC_DIR / demo.get("checklist", "checklist.example.en.json")
    template = _load_json(checklist_file, "place Reonic's data pack in data/reonic/.")

    transcript_name = demo.get("transcript")
    transcript = (
        _load_json(REONIC_DIR / transcript_name, "missing transcript in data/reonic/.")
        if transcript_name
        else None
    )

    photo_paths: list[Path] = []
    for fname in demo.get("photos", []):
        p = IMAGES_DIR / fname
        if p.is_file():
            photo_paths.append(p)
        else:
            logger.warning("demo_visit photo missing: %s", fname)

    photo_results = triage_photos(photo_paths, template, use_cache=True) if photo_paths else []
    transcript_facts = (
        extract_transcript_facts(transcript, template, use_cache=True) if transcript else []
    )
    result = resolve_visit(
        template,
        photo_results,
        transcript_facts,
        visit_id=visit_id,
    )

    with VISITS_LOCK:
        VISITS[visit_id] = {
            "visit_id": visit_id,
            "state": "done",
            "template": template,
            "photo_paths": photo_paths,
            "transcript": transcript,
            "photo_results": photo_results,
            "transcript_facts": transcript_facts,
            "overrides": {},
            "result": result,
            "error": None,
            "upload_dir": None,
        }
    record_visit(result)
    logger.info("served sample visit %s (photos=%d, flags=%d)", visit_id, len(photo_results), len(result["flags"]))
    return result


@app.get("/visits/{visit_id}")
def get_visit(visit_id: str) -> Any:
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail="Visit not found; create one with POST /visits or fetch GET /visits/sample.",
            )
        state = record["state"]
        error = record["error"]
        result = record["result"]

    if state == "running":
        return JSONResponse(status_code=202, content={"visitId": visit_id, "status": "running"})
    if state == "failed":
        raise HTTPException(status_code=500, detail=f"Visit pipeline failed: {error}")
    return result


@app.patch("/visits/{visit_id}/items/{item_id}")
def patch_visit_item(visit_id: str, item_id: str, body: ItemPatchRequest) -> dict[str, Any]:
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Visit not found.")
        if record["state"] == "running":
            raise HTTPException(status_code=409, detail="Visit is still running; wait for completion before editing.")
        if record["state"] == "failed":
            raise HTTPException(status_code=500, detail=f"Visit pipeline failed: {record['error']}")

        item = _find_checklist_item(record["template"], item_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"Checklist item {item_id} not found.")

        override = _build_override_result(item, body.value, body.note)
        record["overrides"][item_id] = override
        result = resolve_visit(
            record["template"],
            record["photo_results"],
            record["transcript_facts"],
            visit_id=visit_id,
            overrides=record["overrides"],
        )
        record["result"] = result

    record_visit(result)
    logger.info("patched item %s on visit %s (status=%s)", item_id, visit_id, override["status"])
    return result


@app.post("/visits/{visit_id}/photos")
async def add_visit_photos(visit_id: str, request: Request) -> dict[str, Any]:
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Visit not found.")
        if record["state"] == "running":
            raise HTTPException(status_code=409, detail="Visit is still running; wait before adding photos.")
        if record["state"] == "failed":
            raise HTTPException(status_code=500, detail=f"Visit pipeline failed: {record['error']}")
        template = copy.deepcopy(record["template"])
        upload_dir = record["upload_dir"] or (UPLOADS_DIR / visit_id)

    form = await request.form()
    uploads = [
        item
        for key in ("photos", "photo")
        for item in form.getlist(key)
        if isinstance(item, UploadFile)
    ]
    if not uploads:
        raise HTTPException(status_code=400, detail="No photo uploaded; send multipart field 'photos' or 'photo'.")

    new_paths: list[Path] = []
    for upload in uploads:
        content = await upload.read()
        if not content:
            continue
        new_paths.append(_save_upload_bytes(upload_dir, upload.filename, content))

    if not new_paths:
        raise HTTPException(status_code=400, detail="Uploaded photo file(s) were empty.")

    # Triage ONLY the newly added photo(s); reuse cached/existing results for all prior photos and transcript.
    new_photo_results = triage_photos(new_paths, template, use_cache=True)

    with VISITS_LOCK:
        current = VISITS.get(visit_id)
        if current is None:
            raise HTTPException(status_code=404, detail="Visit not found.")
        current["upload_dir"] = upload_dir
        current["photo_paths"].extend(new_paths)
        current["photo_results"].extend(new_photo_results)
        result = resolve_visit(
            current["template"],
            current["photo_results"],
            current["transcript_facts"],
            visit_id=visit_id,
            overrides=current["overrides"],
        )
        current["result"] = result

    record_visit(result)
    logger.info("added %d photo(s) to visit %s (total=%d)", len(new_paths), visit_id, len(result["photos"]))
    return result


@app.post("/visits/{visit_id}/ask")
def ask_homeowner(visit_id: str, body: AskHomeownerRequest | None = None) -> dict[str, Any]:
    req = body or AskHomeownerRequest()
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail="Visit not found; load GET /visits/sample or create one with POST /visits.",
            )
        if record["state"] == "running":
            raise HTTPException(status_code=409, detail="Visit is still running; wait before drafting an SMS.")
        if record["state"] == "failed":
            raise HTTPException(status_code=500, detail=f"Visit pipeline failed: {record['error']}")
        result = copy.deepcopy(record["result"])

    if req.action == "draft":
        draft = draft_homeowner_sms(result)
        logger.info("drafted homeowner sms visit=%s missing=%d chars=%d", visit_id, len(draft["missingItems"]), draft["charCount"])
        return draft

    if not req.message or not req.message.strip():
        raise HTTPException(status_code=400, detail="Message text is required to send SMS.")

    try:
        sent = send_vonage_sms(req.message)
    except (ValueError, VonageConfigError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except VonageSendError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    response = {"visitId": visit_id, **sent}
    with VISITS_LOCK:
        current = VISITS.get(visit_id)
        if current is not None:
            current["last_sms"] = response
    return response


@app.get("/visits/{visit_id}/photos/{file}")
def get_visit_photo(visit_id: str, file: str) -> FileResponse:
    if not _is_safe_segment(visit_id) or not _is_safe_segment(file):
        raise HTTPException(
            status_code=400,
            detail="Invalid visit id or photo filename; pass bare names without path separators.",
        )

    # 1. Serve visit-specific uploads from data/uploads/<visitId>/<file> first.
    upload_visit_dir = (UPLOADS_DIR / visit_id).resolve()
    if upload_visit_dir.parent == UPLOADS_DIR.resolve():
        upload_photo = (upload_visit_dir / file).resolve()
        if upload_photo.parent == upload_visit_dir and upload_photo.is_file():
            return FileResponse(upload_photo)

    # 2. Fall back to Reonic's local images directory for sample/demo visits.
    images_root = IMAGES_DIR.resolve()
    photo_path = (images_root / file).resolve()
    if photo_path.parent == images_root and photo_path.is_file():
        return FileResponse(photo_path)

    raise HTTPException(
        status_code=404,
        detail="Photo not found in visit uploads or data/reonic/images/.",
    )
