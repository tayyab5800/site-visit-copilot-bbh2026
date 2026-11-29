import argparse
import base64
import http.client
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import Any

from server.pipeline.concepts import checklist_structure_fingerprint
from server.pipeline.photos import REPO_ROOT, _load_dotenv_if_needed
from server.security import DATA_DIR, confined_path

logger = logging.getLogger("server.store")

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}
DEFAULT_CLICKHOUSE_URL = "http://127.0.0.1:8123"
# Analytics only ever go to a local ClickHouse or a ClickHouse Cloud service, never to another host.
# "clickhouse" is the service name inside docker-compose.yml.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "clickhouse"})
# Only visits on the server's own checklist feed the shared analytics; uploaded checklists never do.
TRUSTED_CHECKLIST_PATH = REPO_ROOT / "data" / "reonic" / "checklist.example.en.json"
_TRUSTED_FINGERPRINT: str | None = None


def is_trusted_checklist(checklist: dict[str, Any]) -> bool:
    global _TRUSTED_FINGERPRINT
    if _TRUSTED_FINGERPRINT is None:
        if not TRUSTED_CHECKLIST_PATH.is_file():
            return False
        trusted = json.loads(TRUSTED_CHECKLIST_PATH.read_text(encoding="utf-8"))
        _TRUSTED_FINGERPRINT = checklist_structure_fingerprint(trusted)
    return checklist_structure_fingerprint(checklist) == _TRUSTED_FINGERPRINT
TABLE_NAME = "visit_item_results"
MAX_FALLBACK_ROWS = 5000

_SCHEMA_READY = False
_UNREACHABLE_UNTIL = 0.0
_STORE_LOCK = threading.Lock()
# Bounded in-process fallback mirror used only if ClickHouse is unreachable during offline runs/tests.
_FALLBACK_ROWS: deque[dict[str, Any]] = deque(maxlen=MAX_FALLBACK_ROWS)


@dataclass(frozen=True)
class ClickHouseConfig:
    url: str
    user: str
    password: str
    timeout_s: float = 2.0


def load_clickhouse_config() -> ClickHouseConfig:
    _load_dotenv_if_needed()
    url = (os.environ.get("CLICKHOUSE_URL") or DEFAULT_CLICKHOUSE_URL).strip().rstrip("/")
    user = (os.environ.get("CLICKHOUSE_USER") or "default").strip()
    password = os.environ.get("CLICKHOUSE_PASSWORD") or ""
    return ClickHouseConfig(url=url, user=user, password=password)


def _clickhouse_endpoint(url: str) -> tuple[str, str, int]:
    """Scheme, host and port from CLICKHOUSE_URL, limited to local or ClickHouse Cloud hosts."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise OSError("CLICKHOUSE_URL must be an http(s) URL")
    if host not in _LOCAL_HOSTS and not (scheme == "https" and host.endswith(".clickhouse.cloud")):
        raise OSError("CLICKHOUSE_URL must point to localhost or a *.clickhouse.cloud host")
    return scheme, host, parts.port or (8443 if scheme == "https" else 8123)


def _ch_request(
    sql: str,
    *,
    body: bytes | None = None,
    config: ClickHouseConfig | None = None,
) -> str:
    cfg = config or load_clickhouse_config()
    scheme, host, port = _clickhouse_endpoint(cfg.url)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if cfg.user or cfg.password:
        token = base64.b64encode(f"{cfg.user}:{cfg.password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=cfg.timeout_s)
    try:
        conn.request("POST", "/?" + urllib.parse.urlencode({"query": sql}), body=body or b"", headers=headers)
        resp = conn.getresponse()
        payload = resp.read().decode("utf-8")
    except http.client.HTTPException as exc:
        raise OSError(f"clickhouse request failed ({type(exc).__name__})") from exc
    finally:
        conn.close()
    if resp.status >= 400:
        raise OSError(f"clickhouse returned HTTP {resp.status}")
    return payload


def extract_item_rows(visit_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Build one analytics row per fillable checklist item result for a visit."""
    visit_id = str(visit_result.get("visitId") or "")
    checklist = visit_result.get("checklist") or {}
    checklist_type = str(checklist.get("type") or "")
    rows: list[dict[str, Any]] = []

    for block in checklist.get("blocks", []):
        block_name = str(block.get("name") or "")
        for seg in block.get("segments", []):
            seg_name = str(seg.get("name") or "")
            for item in seg.get("items", []):
                itype = item.get("type")
                if itype not in FILLABLE_TYPES:
                    continue
                res = item.get("result") or {}
                required = bool(item.get("required")) or any(
                    bool(p.get("required")) for p in item.get("parts", [])
                )
                rows.append(
                    {
                        "visit_id": visit_id,
                        "checklist_type": checklist_type,
                        "block_name": block_name,
                        "segment_name": seg_name,
                        "item_id": str(item.get("id") or ""),
                        "item_title": str(item.get("title") or ""),
                        "item_type": str(itype),
                        "required": 1 if required else 0,
                        "status": str(res.get("status") or "missing"),
                        "confidence": round(float(res.get("confidence", 0.0)), 4),
                        "evidence_count": len(res.get("evidence") or []),
                    }
                )
    return rows


def ensure_schema(config: ClickHouseConfig | None = None) -> bool:
    """Create the ClickHouse visit_item_results analytics table if missing."""
    global _SCHEMA_READY
    ddl = f"""
    CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
        recorded_at DateTime64(3) DEFAULT now64(3),
        visit_id String,
        checklist_type String,
        block_name String,
        segment_name String,
        item_id String,
        item_title String,
        item_type String,
        required UInt8,
        status LowCardinality(String),
        confidence Float32,
        evidence_count UInt16
    ) ENGINE = MergeTree()
    ORDER BY (visit_id, item_id, recorded_at)
    """
    try:
        _ch_request(ddl, config=config)
        _SCHEMA_READY = True
        return True
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.debug("clickhouse unavailable during schema init: %s", exc)
        return False


def record_visit(
    visit_result: dict[str, Any],
    *,
    config: ClickHouseConfig | None = None,
) -> dict[str, Any]:
    """Insert one analytics row per fillable item result into ClickHouse (graceful offline fallback)."""
    global _UNREACHABLE_UNTIL
    if not is_trusted_checklist(visit_result.get("checklist") or {}):
        logger.info("analytics skipped for visit=%s: uploaded checklist", visit_result.get("visitId"))
        return {"backend": "skipped", "rows": 0}
    rows = extract_item_rows(visit_result)
    if not rows:
        return {"backend": "none", "rows": 0}

    with _STORE_LOCK:
        _FALLBACK_ROWS.extend(rows)

    if config is None and time.monotonic() < _UNREACHABLE_UNTIL:
        return {"backend": "fallback", "rows": len(rows)}

    try:
        if not _SCHEMA_READY:
            if not ensure_schema(config=config):
                if config is None:
                    _UNREACHABLE_UNTIL = time.monotonic() + 15.0
                return {"backend": "fallback", "rows": len(rows)}
        ndjson = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode("utf-8") + b"\n"
        _ch_request(f"INSERT INTO {TABLE_NAME} FORMAT JSONEachRow", body=ndjson, config=config)
        _UNREACHABLE_UNTIL = 0.0
        logger.info("clickhouse recorded %d item rows for visit=%s", len(rows), visit_result.get("visitId"))
        return {"backend": "clickhouse", "rows": len(rows)}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if config is None:
            _UNREACHABLE_UNTIL = time.monotonic() + 15.0
        logger.warning("clickhouse insert skipped (offline/unreachable: %s); kept in-memory fallback", exc)
        return {"backend": "fallback", "rows": len(rows)}


def _query_fallback_most_missed(limit: int) -> list[dict[str, Any]]:
    with _STORE_LOCK:
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in _FALLBACK_ROWS:
            latest[(row["visit_id"], row["item_id"])] = row

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in latest.values():
        key = (row["item_title"], row["item_type"])
        agg = grouped.setdefault(
            key,
            {
                "item_title": row["item_title"],
                "item_type": row["item_type"],
                "missing_count": 0,
                "conflict_count": 0,
                "needs_human_count": 0,
                "total_visits": 0,
            },
        )
        agg["total_visits"] += 1
        st = row["status"]
        if st == "missing":
            agg["missing_count"] += 1
        elif st == "conflict":
            agg["conflict_count"] += 1
        elif st == "needs_human":
            agg["needs_human_count"] += 1

    items = []
    for agg in grouped.values():
        if agg["missing_count"] or agg["conflict_count"] or agg["needs_human_count"]:
            agg["missing_pct"] = round(100.0 * agg["missing_count"] / agg["total_visits"], 1)
            items.append(agg)
    items.sort(
        key=lambda r: (-r["missing_count"], -r["needs_human_count"], -r["total_visits"], r["item_title"])
    )
    return items[:limit]


def query_most_missed_items(
    limit: int = 10,
    *,
    config: ClickHouseConfig | None = None,
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Return the most frequently missed checklist items across recorded visits."""
    safe_limit = max(1, min(100, int(limit)))
    sql = f"""
    SELECT
        item_title,
        item_type,
        countIf(latest_status = 'missing') AS missing_count,
        countIf(latest_status = 'conflict') AS conflict_count,
        countIf(latest_status = 'needs_human') AS needs_human_count,
        count() AS total_visits,
        round(100.0 * countIf(latest_status = 'missing') / count(), 1) AS missing_pct
    FROM (
        SELECT
            visit_id,
            item_id,
            any(item_title) AS item_title,
            any(item_type) AS item_type,
            argMax(status, recorded_at) AS latest_status
        FROM {TABLE_NAME}
        GROUP BY visit_id, item_id
    )
    GROUP BY item_title, item_type
    HAVING missing_count > 0 OR conflict_count > 0 OR needs_human_count > 0
    ORDER BY missing_count DESC, needs_human_count DESC, total_visits DESC, item_title ASC
    LIMIT {safe_limit}
    FORMAT JSON
    """
    try:
        if not _SCHEMA_READY:
            ensure_schema(config=config)
        raw = _ch_request(sql, config=config)
        parsed = json.loads(raw)
        items = [
            {
                "item_title": r["item_title"],
                "item_type": r["item_type"],
                "missing_count": int(r["missing_count"]),
                "conflict_count": int(r["conflict_count"]),
                "needs_human_count": int(r["needs_human_count"]),
                "total_visits": int(r["total_visits"]),
                "missing_pct": float(r["missing_pct"]),
            }
            for r in parsed.get("data", [])
        ]
        return {"backend": "clickhouse", "items": items}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        if not allow_fallback:
            raise RuntimeError(f"ClickHouse query failed: {exc}") from exc
        logger.warning("clickhouse query fell back to in-memory mirror (%s)", exc)
        return {"backend": "fallback", "items": _query_fallback_most_missed(safe_limit)}


def _seed_cached_visits() -> int:
    """Record cached Reonic demo + test visits into ClickHouse for analytics demonstration."""
    from server.pipeline.resolve import run_visit_pipeline

    reonic = REPO_ROOT / "data" / "reonic"
    seeded = 0

    demo_path = reonic / "demo_visit.json"
    if demo_path.is_file():
        demo = json.loads(demo_path.read_text(encoding="utf-8"))
        cl = json.loads(confined_path(reonic, demo["checklist"]).read_text(encoding="utf-8"))
        tx = json.loads(confined_path(reonic, demo["transcript"]).read_text(encoding="utf-8"))
        photos = [confined_path(reonic / "images", p) for p in demo.get("photos", [])]
        photos = [p for p in photos if p.is_file()]
        res = run_visit_pipeline(cl, photos, tx, visit_id="demo-sample", use_cache=True)
        record_visit(res)
        seeded += 1

    visits_dir = reonic / "testcases" / "visits"
    if visits_dir.is_dir():
        for case_path in sorted(visits_dir.glob("*.json")):
            case = json.loads(confined_path(visits_dir, case_path.name).read_text(encoding="utf-8"))
            cl = json.loads(confined_path(DATA_DIR, REPO_ROOT / case["checklist_path"]).read_text(encoding="utf-8"))
            tx = json.loads(confined_path(DATA_DIR, REPO_ROOT / case["transcript_path"]).read_text(encoding="utf-8"))
            res = run_visit_pipeline(cl, [], tx, visit_id=case["id"], use_cache=True)
            record_visit(res)
            seeded += 1

    return seeded


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="ClickHouse analytics store & most-missed-items query.")
    parser.add_argument("--seed", action="store_true", help="Record cached demo and eval visits into ClickHouse")
    parser.add_argument("--limit", type=int, default=10, help="Number of top missed items to return")
    parser.add_argument("--strict", action="store_true", help="Fail if ClickHouse is unreachable (no fallback)")
    args = parser.parse_args()

    if args.seed:
        n = _seed_cached_visits()
        print(f"SEEDED visits={n}")

    report = query_most_missed_items(limit=args.limit, allow_fallback=not args.strict)
    print(f"MOST_MISSED_ITEMS backend={report['backend']} rows={len(report['items'])}")
    for r in report["items"]:
        print(
            f"  - {r['item_title']} ({r['item_type']}): "
            f"missing={r['missing_count']}/{r['total_visits']} ({r['missing_pct']}%) "
            f"needs_human={r['needs_human_count']} conflict={r['conflict_count']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
