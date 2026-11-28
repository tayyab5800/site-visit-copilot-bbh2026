import copy
import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("server")

REPO_ROOT = Path(__file__).resolve().parent.parent
REONIC_DIR = REPO_ROOT / "data" / "reonic"
CHECKLIST_PATH = REONIC_DIR / "checklist.example.en.json"
SAMPLE_PATH = REONIC_DIR / "result.sample.json"
IMAGES_DIR = REONIC_DIR / "images"

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}

app = FastAPI(title="Site Visit Copilot API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory store for created visits until ClickHouse persistence lands in T15.
VISITS: dict[str, dict[str, Any]] = {}


def _load_json(path: Path, hint: str) -> dict[str, Any]:
    if not path.is_file():
        logger.error("missing %s; %s", path.relative_to(REPO_ROOT), hint)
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


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/visits")
async def create_visit(request: Request) -> dict[str, Any]:
    template: dict[str, Any] | None = None
    content_type = request.headers.get("content-type", "")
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
            if isinstance(payload, dict) and isinstance(payload.get("checklist"), dict):
                template = payload["checklist"]

    if template is None:
        template = _load_json(
            CHECKLIST_PATH,
            "place Reonic's data pack in data/reonic/.",
        )

    visit_id = str(uuid4())
    result = {
        "visitId": visit_id,
        "checklist": init_empty_checklist(template),
        "photos": [],
        "flags": [],
    }
    VISITS[visit_id] = result
    logger.info("created empty visit %s", visit_id)
    return result


@app.get("/visits/sample")
def get_sample_visit() -> dict[str, Any]:
    return _load_json(
        SAMPLE_PATH,
        "generate data/reonic/result.sample.json (T18).",
    )


@app.get("/visits/{visit_id}")
def get_visit(visit_id: str) -> dict[str, Any]:
    visit = VISITS.get(visit_id)
    if visit is None:
        raise HTTPException(
            status_code=404,
            detail="Visit not found; create one with POST /visits or fetch GET /visits/sample.",
        )
    return visit


@app.get("/visits/{visit_id}/photos/{file}")
def get_visit_photo(visit_id: str, file: str) -> FileResponse:
    del visit_id  # All sample/eval photos currently live in data/reonic/images/.
    if not file or Path(file).name != file or "/" in file or "\\" in file or ".." in file:
        raise HTTPException(
            status_code=400,
            detail="Invalid photo filename; pass a bare filename without path separators.",
        )
    images_root = IMAGES_DIR.resolve()
    photo_path = (images_root / file).resolve()
    if photo_path.parent != images_root or not photo_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Photo not found in data/reonic/images/.",
        )
    return FileResponse(photo_path)
