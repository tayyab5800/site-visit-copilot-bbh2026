import copy
import json
import logging
import re
import secrets
import shutil
import time
import threading
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import FormData, UploadFile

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
from server.security import (
    SESSION_COOKIE,
    SESSION_TTL_S,
    api_token,
    cache_mac_key,
    check_login_password,
    check_rate,
    create_session,
    end_session,
    login_password,
    rate_limit,
    require_auth,
)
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

# Upload, concurrency, and memory caps (T24/T26 hardening).
MAX_PHOTO_BYTES = 15 * 1024 * 1024
MAX_PHOTOS_PER_VISIT = 30
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_MULTIPART_BYTES = 200 * 1024 * 1024
MAX_MULTIPART_FIELDS = 20
MAX_CONCURRENT_RUNS = 2
MAX_VISITS_IN_MEMORY = 50
_READ_CHUNK_BYTES = 64 * 1024
_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}

_VISIT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SMS_PER_HOUR = 5
SMS_PER_DAY = 20
SMS_PER_VISIT_HOUR = 3
SMS_APPROVAL_TTL_S = 600
MAX_SMS_APPROVALS = 200


def _delete_upload_dir(visit_id: str) -> None:
    """Remove data/uploads/<visitId>/ for a visit that left memory (only real upload folders, never symlinks)."""
    if not _VISIT_ID_RE.match(visit_id):
        return
    target = UPLOADS_DIR / visit_id
    if target.is_symlink() or not target.is_dir() or target.resolve().parent != UPLOADS_DIR.resolve():
        return
    shutil.rmtree(target, ignore_errors=True)


def _cleanup_orphan_uploads() -> None:
    """Visits live in memory only, so upload folders left from an earlier process can never be read again."""
    if not UPLOADS_DIR.is_dir():
        return
    removed = 0
    for child in UPLOADS_DIR.iterdir():
        if child.is_dir() and not child.is_symlink() and _VISIT_ID_RE.match(child.name):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("removed %d upload folders from an earlier run", removed)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _cleanup_orphan_uploads()
    try:
        # Create the local secret files at startup (service token, installer password, cache key).
        api_token()
        login_password()
        cache_mac_key()
    except (RuntimeError, OSError) as exc:
        logger.error("server secrets unavailable: %s", exc)
    yield


# No CORS: the browser reaches the API only through the web app's same-origin proxy, signed in by cookie.
app = FastAPI(
    title="Site Visit Copilot API",
    lifespan=_lifespan,
    dependencies=[Depends(require_auth), Depends(rate_limit("all", 600, 60))],
)


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    logger.info("rejected invalid request %s %s (%d errors)", request.method, request.url.path, len(exc.errors()))
    return JSONResponse(status_code=422, content={"detail": "Invalid request."})


@app.exception_handler(Exception)
async def _unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled server error: %s", exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error."})


# Bounded in-memory visit cache (capped at MAX_VISITS_IN_MEMORY); analytics persist in ClickHouse.
VISITS: dict[str, dict[str, Any]] = {}
VISITS_LOCK = threading.Lock()
_ACTIVE_PIPELINE_RUNS = 0
_SAMPLE_RECORDED = False
_PIPELINE_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_RUNS, thread_name_prefix="visit-pipeline")
# One standalone voice transcription at a time (ffmpeg decode + Gradium call).
_VOICE_SLOT = threading.BoundedSemaphore(1)


class ItemPatchRequest(BaseModel):
    value: Any = None
    note: str | None = None


class AskHomeownerRequest(BaseModel):
    action: Literal["draft", "approve", "send"] = "draft"
    message: str | None = None
    approvalId: str | None = None


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=200)


# Server-issued, single-use approvals: a send delivers exactly the text the installer approved for that visit.
_SMS_APPROVALS: dict[str, dict[str, Any]] = {}
_SMS_APPROVALS_LOCK = threading.Lock()


def _issue_sms_approval(visit_id: str, message: str) -> str:
    now = time.time()
    approval_id = secrets.token_urlsafe(16)
    with _SMS_APPROVALS_LOCK:
        for aid in [aid for aid, a in _SMS_APPROVALS.items() if a["expires"] <= now]:
            del _SMS_APPROVALS[aid]
        while len(_SMS_APPROVALS) >= MAX_SMS_APPROVALS:
            _SMS_APPROVALS.pop(next(iter(_SMS_APPROVALS)))
        _SMS_APPROVALS[approval_id] = {"visit_id": visit_id, "message": message, "expires": now + SMS_APPROVAL_TTL_S}
    return approval_id


def _redeem_sms_approval(approval_id: str | None, visit_id: str) -> str:
    """Return the approved text and burn the approval; refuse unknown, expired or other-visit approvals."""
    with _SMS_APPROVALS_LOCK:
        approval = _SMS_APPROVALS.get(approval_id or "")
        if approval is None or approval["visit_id"] != visit_id or approval["expires"] <= time.time():
            raise HTTPException(status_code=400, detail="Approve the SMS text before sending it.")
        del _SMS_APPROVALS[approval_id]
    return approval["message"]


def _load_json(path: Path, hint: str) -> dict[str, Any]:
    if not path.is_file():
        logger.error("missing %s; %s", path.name, hint)
        raise HTTPException(
            status_code=404,
            detail="Demo data is missing on this server; see the README.",
        )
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


def _detect_image_extension(data: bytes) -> str | None:
    """Verify uploaded image bytes against JPEG, PNG, WebP, or HEIC magic headers."""
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return ".jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIC_BRANDS:
        return ".heic"
    return None


def _detect_audio_extension(data: bytes) -> str | None:
    """Verify uploaded audio bytes against common audio container magic headers."""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    if len(data) >= 3 and data[:3] == b"ID3":
        return ".mp3"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return ".mp3"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] not in _HEIC_BRANDS:
        return ".m4a"
    if len(data) >= 4 and data[:4] == b"OggS":
        return ".ogg"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return ".flac"
    if len(data) >= 12 and data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC"):
        return ".aiff"
    return None


def _format_size_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)} MB"
    return f"{max_bytes} bytes"


async def _read_upload_bounded(upload: UploadFile, max_bytes: int, label: str) -> bytes:
    """Stream an UploadFile in chunks, rejecting payloads over max_bytes with HTTP 413."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            logger.warning("rejected oversized %s upload (> %d bytes)", label, max_bytes)
            raise HTTPException(
                status_code=413,
                detail=f"{label} exceeds the {_format_size_limit(max_bytes)} size limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _check_multipart_content_length(request: Request) -> None:
    """Reject missing (411), invalid (400), or >200 MB (413) multipart uploads before parsing body."""
    raw_cl = request.headers.get("content-length")
    if raw_cl is None or not raw_cl.strip():
        logger.warning("rejected multipart upload without Content-Length on %s", request.url.path)
        raise HTTPException(
            status_code=411,
            detail="Content-Length header is required for multipart uploads.",
        )
    try:
        content_length = int(raw_cl.strip())
    except ValueError as exc:
        logger.warning("rejected multipart upload with invalid Content-Length on %s", request.url.path)
        raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from exc
    if content_length < 0:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header.")
    if content_length > MAX_MULTIPART_BYTES:
        logger.warning(
            "rejected oversized multipart upload (%d bytes > %d) on %s",
            content_length,
            MAX_MULTIPART_BYTES,
            request.url.path,
        )
        raise HTTPException(
            status_code=413,
            detail=f"Upload exceeds the {_format_size_limit(MAX_MULTIPART_BYTES)} size limit.",
        )


async def _parse_multipart_form(request: Request) -> FormData:
    """Enforce Content-Length cap before Starlette spools multipart files and cap file/field counts."""
    _check_multipart_content_length(request)
    return await request.form(
        max_files=MAX_PHOTOS_PER_VISIT + 2,
        max_fields=MAX_MULTIPART_FIELDS,
    )


async def _read_body_bounded(request: Request, max_bytes: int, label: str) -> bytes:
    """Stream raw request body bytes, rejecting payloads over max_bytes with HTTP 413."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                logger.warning("rejected oversized %s by content-length (> %d bytes)", label, max_bytes)
                raise HTTPException(
                    status_code=413,
                    detail=f"{label} exceeds the {_format_size_limit(max_bytes)} size limit.",
                )
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            logger.warning("rejected oversized %s body (> %d bytes)", label, max_bytes)
            raise HTTPException(
                status_code=413,
                detail=f"{label} exceeds the {_format_size_limit(max_bytes)} size limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _acquire_pipeline_slot() -> bool:
    global _ACTIVE_PIPELINE_RUNS
    with VISITS_LOCK:
        if _ACTIVE_PIPELINE_RUNS >= MAX_CONCURRENT_RUNS:
            return False
        _ACTIVE_PIPELINE_RUNS += 1
        return True


def _release_pipeline_slot_locked() -> None:
    global _ACTIVE_PIPELINE_RUNS
    _ACTIVE_PIPELINE_RUNS = max(0, _ACTIVE_PIPELINE_RUNS - 1)


def _release_pipeline_slot() -> None:
    with VISITS_LOCK:
        _release_pipeline_slot_locked()


def _store_visit_locked(visit_id: str, record: dict[str, Any]) -> None:
    """Insert or refresh a visit in VISITS while enforcing MAX_VISITS_IN_MEMORY."""
    if visit_id in VISITS:
        VISITS.pop(visit_id, None)
    VISITS[visit_id] = record
    while len(VISITS) > MAX_VISITS_IN_MEMORY:
        evict_id = next(
            (
                vid
                for vid, rec in VISITS.items()
                if vid != visit_id and vid != "sample" and rec.get("state") != "running"
            ),
            None,
        )
        if evict_id is None:
            evict_id = next((vid for vid in VISITS if vid != visit_id), None)
        if evict_id is None:
            break
        evicted = VISITS.pop(evict_id, None)
        if evicted is not None and evicted.get("state") != "running":
            _delete_upload_dir(evict_id)
        logger.info("evicted oldest visit %s to stay within %d-visit cap", evict_id, MAX_VISITS_IN_MEMORY)


def _save_upload_bytes(
    upload_dir: Path,
    raw_name: str | None,
    content: bytes,
    *,
    forced_suffix: str | None = None,
) -> Path:
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_upload_filename(raw_name)
    stem = Path(safe_name).stem or "photo"
    raw_suffix = Path(safe_name).suffix.lower()
    if forced_suffix is not None:
        if forced_suffix == ".jpeg" and raw_suffix in (".jpg", ".jpeg"):
            suffix = raw_suffix
        else:
            suffix = forced_suffix
    else:
        suffix = raw_suffix or ".jpeg"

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
    slot_released = False
    result: dict[str, Any] | None = None
    try:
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
            _release_pipeline_slot_locked()
            slot_released = True
        logger.info("pipeline done visit=%s flags=%d", visit_id, len(result["flags"]))
    except Exception:
        logger.exception("pipeline failed visit=%s", visit_id)
        with VISITS_LOCK:
            current = VISITS.get(visit_id)
            if current is not None:
                current["state"] = "failed"
                current["error"] = "Visit analysis failed."
            if not slot_released:
                _release_pipeline_slot_locked()
                slot_released = True
    finally:
        if not slot_released:
            _release_pipeline_slot()

    if result is not None:
        try:
            record_visit(result)
        except Exception:
            logger.exception("analytics record_visit failed visit=%s", visit_id)


async def _parse_json_form_field(field: Any, field_name: str) -> Any:
    if field is None:
        return None
    if isinstance(field, UploadFile):
        raw = await _read_upload_bounded(field, MAX_JSON_BYTES, f"{field_name} JSON")
        if not raw.strip():
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("invalid JSON in %s upload: %s", field_name, exc)
            raise HTTPException(status_code=400, detail=f"Invalid JSON in {field_name} upload.") from exc
    if isinstance(field, str):
        if len(field.encode("utf-8")) > MAX_JSON_BYTES:
            logger.warning("rejected oversized %s field (> %d bytes)", field_name, MAX_JSON_BYTES)
            raise HTTPException(
                status_code=413,
                detail=f"{field_name} JSON exceeds the {_format_size_limit(MAX_JSON_BYTES)} size limit.",
            )
        if not field.strip():
            return None
        try:
            return json.loads(field)
        except json.JSONDecodeError as exc:
            logger.warning("invalid JSON in %s field: %s", field_name, exc)
            raise HTTPException(status_code=400, detail=f"Invalid JSON in {field_name} field.") from exc
    return None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/auth/login", dependencies=[Depends(rate_limit("login", 5, 60))])
def login(body: LoginRequest, response: Response) -> dict[str, bool]:
    try:
        ok = check_login_password(body.password)
    except (RuntimeError, OSError) as exc:
        logger.error("login unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="Sign-in is not configured on the server.") from exc
    if not ok:
        logger.warning("failed sign-in attempt")
        raise HTTPException(status_code=401, detail="Wrong password.")
    response.set_cookie(
        SESSION_COOKIE,
        create_session(),
        max_age=SESSION_TTL_S,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    logger.info("installer signed in")
    return {"signedIn": True}


@app.post("/auth/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    end_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return {"signedIn": False}


@app.get("/auth/session")
def session_status() -> dict[str, bool]:
    return {"signedIn": True}


@app.get("/analytics/most-missed", dependencies=[Depends(rate_limit("analytics", 30, 60))])
def get_most_missed_items(limit: int = 10) -> dict[str, Any]:
    clamped = max(1, min(limit, 100))
    return query_most_missed_items(limit=clamped)


@app.post("/voice/transcribe", dependencies=[Depends(rate_limit("voice", 10, 60))])
async def transcribe_voice_note(request: Request) -> dict[str, Any]:
    form = await _parse_multipart_form(request)
    upload = next(
        (form.get(k) for k in ("audio", "voice", "file") if isinstance(form.get(k), UploadFile)),
        None,
    )
    if upload is None:
        raise HTTPException(
            status_code=400,
            detail="No audio file uploaded; send multipart field 'audio', 'voice', or 'file'.",
        )

    content = await _read_upload_bounded(upload, MAX_AUDIO_BYTES, "Voice audio")
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded audio file was empty.")
    if _detect_audio_extension(content) is None:
        raise HTTPException(
            status_code=415,
            detail="Unsupported audio format; upload WAV, MP3, M4A, OGG, WebM, FLAC, or AIFF audio.",
        )

    lang_field = form.get("language")
    language = lang_field.strip() if isinstance(lang_field, str) and lang_field.strip() else DEFAULT_LANGUAGE

    if not _VOICE_SLOT.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="A voice note is already being transcribed; try again shortly.")
    try:
        return await transcribe_audio_bytes_async(
            content,
            filename=upload.filename,
            language=language,
            use_cache=True,
        )
    except ValueError as exc:
        logger.warning("voice transcribe invalid input: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid audio upload.") from exc
    except GradiumConfigError as exc:
        logger.error("voice transcribe misconfigured: %s", exc)
        raise HTTPException(status_code=400, detail="Voice transcription service is not configured.") from exc
    except GradiumVoiceError as exc:
        logger.error("voice transcription failed: %s", exc)
        raise HTTPException(status_code=502, detail="Voice transcription failed. Please try again.") from exc
    finally:
        _VOICE_SLOT.release()


@app.post("/visits", dependencies=[Depends(rate_limit("visits", 10, 60))])
async def create_visit(request: Request) -> Any:
    content_type = request.headers.get("content-type", "").lower()

    if "multipart/form-data" in content_type:
        form = await _parse_multipart_form(request)
        template = await _parse_json_form_field(form.get("checklist"), "checklist")
        if template is None:
            template = _load_json(CHECKLIST_PATH, "place Reonic's data pack in data/reonic/.")
        elif not isinstance(template, dict):
            raise HTTPException(status_code=400, detail="Checklist must be a JSON object.")

        transcript = await _parse_json_form_field(form.get("transcript"), "transcript")
        if transcript is not None and not isinstance(transcript, (dict, list)):
            raise HTTPException(status_code=400, detail="Transcript must be a JSON object or segment list.")

        audio_upload = next(
            (form.get(k) for k in ("audio", "voice") if isinstance(form.get(k), UploadFile)),
            None,
        )
        audio_payload: tuple[str, bytes, str] | None = None
        if audio_upload is not None:
            audio_content = await _read_upload_bounded(audio_upload, MAX_AUDIO_BYTES, "Voice audio")
            if audio_content:
                audio_ext = _detect_audio_extension(audio_content)
                if audio_ext is None:
                    raise HTTPException(
                        status_code=415,
                        detail="Unsupported audio format; upload WAV, MP3, M4A, OGG, WebM, FLAC, or AIFF audio.",
                    )
                audio_payload = (audio_upload.filename or f"voice_note{audio_ext}", audio_content, audio_ext)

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
        if len(photo_uploads) > MAX_PHOTOS_PER_VISIT:
            raise HTTPException(
                status_code=413,
                detail=f"Too many photos; maximum is {MAX_PHOTOS_PER_VISIT} per visit.",
            )

        validated_photos: list[tuple[str | None, bytes, str]] = []
        for upload in photo_uploads:
            content = await _read_upload_bounded(upload, MAX_PHOTO_BYTES, "Photo")
            if not content:
                continue
            img_ext = _detect_image_extension(content)
            if img_ext is None:
                raise HTTPException(
                    status_code=415,
                    detail="Unsupported photo format; upload JPEG, PNG, WebP, or HEIC images.",
                )
            validated_photos.append((upload.filename, content, img_ext))

        if not _acquire_pipeline_slot():
            raise HTTPException(
                status_code=429,
                detail="Server is busy running other site visits; please retry shortly.",
            )

        visit_id = str(uuid4())
        try:
            upload_dir = UPLOADS_DIR / visit_id
            upload_dir.mkdir(parents=True, exist_ok=True)

            if transcript is not None:
                (upload_dir / "transcript.json").write_text(
                    json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

            audio_path: Path | None = None
            if audio_payload is not None:
                audio_name, audio_bytes, audio_ext = audio_payload
                audio_path = _save_upload_bytes(
                    upload_dir,
                    audio_name,
                    audio_bytes,
                    forced_suffix=audio_ext,
                )

            photo_paths: list[Path] = [
                _save_upload_bytes(upload_dir, raw_name, content, forced_suffix=img_ext)
                for raw_name, content, img_ext in validated_photos
            ]

            with VISITS_LOCK:
                _store_visit_locked(
                    visit_id,
                    {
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
                    },
                )

            _PIPELINE_EXECUTOR.submit(_execute_visit_pipeline, visit_id)
        except Exception:
            _release_pipeline_slot()
            raise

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
        body = await _read_body_bounded(request, MAX_JSON_BYTES, "Request body")
        if body.strip():
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                logger.warning("invalid JSON body on POST /visits: %s", exc)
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
        if not _acquire_pipeline_slot():
            raise HTTPException(
                status_code=429,
                detail="Server is busy running other site visits; please retry shortly.",
            )
        try:
            upload_dir = UPLOADS_DIR / visit_id
            upload_dir.mkdir(parents=True, exist_ok=True)
            (upload_dir / "transcript.json").write_text(
                json.dumps(transcript, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            with VISITS_LOCK:
                _store_visit_locked(
                    visit_id,
                    {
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
                    },
                )
            _PIPELINE_EXECUTOR.submit(_execute_visit_pipeline, visit_id)
        except Exception:
            _release_pipeline_slot()
            raise
        return JSONResponse(status_code=202, content={"visitId": visit_id, "status": "running"})

    result = {
        "visitId": visit_id,
        "checklist": init_empty_checklist(template),
        "photos": [],
        "flags": [],
    }
    with VISITS_LOCK:
        _store_visit_locked(
            visit_id,
            {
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
            },
        )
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

    global _SAMPLE_RECORDED
    should_record = False
    with VISITS_LOCK:
        _store_visit_locked(
            visit_id,
            {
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
            },
        )
        if not _SAMPLE_RECORDED:
            _SAMPLE_RECORDED = True
            should_record = True
    if should_record:
        try:
            record_visit(result)
        except Exception:
            logger.exception("analytics record_visit failed for sample visit=%s", visit_id)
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
        result = record["result"]

    if state == "running":
        return JSONResponse(status_code=202, content={"visitId": visit_id, "status": "running"})
    if state == "failed":
        raise HTTPException(status_code=500, detail="Visit analysis failed. Please try again.")
    return result


@app.patch("/visits/{visit_id}/items/{item_id}", dependencies=[Depends(rate_limit("patch", 120, 60))])
def patch_visit_item(visit_id: str, item_id: str, body: ItemPatchRequest) -> dict[str, Any]:
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Visit not found.")
        if record["state"] == "running":
            raise HTTPException(status_code=409, detail="Visit is still running; wait for completion before editing.")
        if record["state"] == "failed":
            raise HTTPException(status_code=500, detail="Visit analysis failed. Please try again.")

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


@app.post("/visits/{visit_id}/photos", dependencies=[Depends(rate_limit("photos", 20, 60))])
async def add_visit_photos(visit_id: str, request: Request) -> dict[str, Any]:
    _check_multipart_content_length(request)
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Visit not found.")
        if record["state"] == "running":
            raise HTTPException(status_code=409, detail="Visit is still running; wait before adding photos.")
        if record["state"] == "failed":
            raise HTTPException(status_code=500, detail="Visit analysis failed. Please try again.")
        template = copy.deepcopy(record["template"])
        upload_dir = record["upload_dir"] or (UPLOADS_DIR / visit_id)
        existing_photo_count = len(record["photo_paths"])

    form = await _parse_multipart_form(request)
    uploads = [
        item
        for key in ("photos", "photo")
        for item in form.getlist(key)
        if isinstance(item, UploadFile)
    ]
    if not uploads:
        raise HTTPException(status_code=400, detail="No photo uploaded; send multipart field 'photos' or 'photo'.")
    if existing_photo_count + len(uploads) > MAX_PHOTOS_PER_VISIT:
        raise HTTPException(
            status_code=413,
            detail=f"Too many photos; maximum is {MAX_PHOTOS_PER_VISIT} per visit.",
        )

    validated_photos: list[tuple[str | None, bytes, str]] = []
    for upload in uploads:
        content = await _read_upload_bounded(upload, MAX_PHOTO_BYTES, "Photo")
        if not content:
            continue
        img_ext = _detect_image_extension(content)
        if img_ext is None:
            raise HTTPException(
                status_code=415,
                detail="Unsupported photo format; upload JPEG, PNG, WebP, or HEIC images.",
            )
        validated_photos.append((upload.filename, content, img_ext))

    if not validated_photos:
        raise HTTPException(status_code=400, detail="Uploaded photo file(s) were empty.")

    if not _acquire_pipeline_slot():
        raise HTTPException(
            status_code=429,
            detail="Server is busy running other site visits; please retry shortly.",
        )

    try:
        new_paths = [
            _save_upload_bytes(upload_dir, raw_name, content, forced_suffix=img_ext)
            for raw_name, content, img_ext in validated_photos
        ]
        # Triage ONLY the newly added photo(s) off the event loop; reuse existing results for prior photos and transcript.
        new_photo_results = await run_in_threadpool(triage_photos, new_paths, template, use_cache=True)
    except HTTPException:
        raise
    except Exception:
        logger.exception("incremental photo triage failed visit=%s", visit_id)
        raise HTTPException(status_code=500, detail="Photo analysis failed. Please try again.")
    finally:
        _release_pipeline_slot()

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


@app.post("/visits/{visit_id}/ask", dependencies=[Depends(rate_limit("ask", 30, 60))])
def ask_homeowner(
    visit_id: str, request: Request, body: AskHomeownerRequest | None = None
) -> dict[str, Any]:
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
            raise HTTPException(status_code=500, detail="Visit analysis failed. Please try again.")
        result = copy.deepcopy(record["result"])

    if req.action == "draft":
        draft = draft_homeowner_sms(result)
        logger.info("drafted homeowner sms visit=%s missing=%d chars=%d", visit_id, len(draft["missingItems"]), draft["charCount"])
        return draft

    if req.action == "approve":
        message = (req.message or "").strip()
        if not 1 <= len(message) <= 320:
            raise HTTPException(status_code=400, detail="SMS message must be between 1 and 320 characters.")
        approval_id = _issue_sms_approval(visit_id, message)
        logger.info("approved homeowner sms visit=%s chars=%d", visit_id, len(message))
        return {"approvalId": approval_id, "message": message, "expiresInSeconds": SMS_APPROVAL_TTL_S}

    # Each send costs Vonage credit: cap per client per hour, per visit per hour, and per server per day.
    check_rate("sms-hour", request.client.host if request.client else "unknown", SMS_PER_HOUR, 3600)
    check_rate("sms-visit", visit_id, SMS_PER_VISIT_HOUR, 3600)
    check_rate("sms-day", "server", SMS_PER_DAY, 86400)
    message = _redeem_sms_approval(req.approvalId, visit_id)

    try:
        sent = send_vonage_sms(message)
    except ValueError as exc:
        logger.warning("ask homeowner invalid message visit=%s: %s", visit_id, exc)
        raise HTTPException(status_code=400, detail="SMS message must be between 1 and 320 characters.") from exc
    except VonageConfigError as exc:
        logger.error("ask homeowner sms misconfigured visit=%s: %s", visit_id, exc)
        raise HTTPException(status_code=400, detail="SMS delivery is not configured on the server.") from exc
    except VonageSendError as exc:
        logger.error("ask homeowner sms delivery failed visit=%s: %s", visit_id, exc)
        raise HTTPException(status_code=502, detail="SMS delivery failed. Please try again.") from exc

    logger.info("sent homeowner sms visit=%s chars=%d", visit_id, len(message))
    response = {"visitId": visit_id, **sent}
    with VISITS_LOCK:
        current = VISITS.get(visit_id)
        if current is not None:
            current["last_sms"] = response
    return response


_PHOTO_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
}
# Photos are passive images: never sniffed into another type, never run as a document.
_PHOTO_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "private, max-age=300",
}


@app.get("/visits/{visit_id}/photos/{file}")
def get_visit_photo(visit_id: str, file: str) -> FileResponse:
    """Serve one of this visit's photos, and nothing else from its upload folder."""
    if not _is_safe_segment(visit_id) or not _is_safe_segment(file):
        raise HTTPException(status_code=400, detail="Invalid visit id or photo name.")
    with VISITS_LOCK:
        record = VISITS.get(visit_id)
        photo_paths = [Path(p) for p in (record or {}).get("photo_paths") or []]
    match = next((p for p in photo_paths if p.name == file), None)
    if match is None:
        raise HTTPException(status_code=404, detail="Photo not found.")
    resolved = match.resolve()
    allowed_dirs = {(UPLOADS_DIR / visit_id).resolve(), IMAGES_DIR.resolve()}
    media_type = _PHOTO_MEDIA_TYPES.get(resolved.suffix.lower())
    if resolved.parent not in allowed_dirs or media_type is None or not resolved.is_file():
        raise HTTPException(status_code=404, detail="Photo not found.")
    return FileResponse(resolved, media_type=media_type, headers=_PHOTO_HEADERS)
