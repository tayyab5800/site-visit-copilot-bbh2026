import argparse
import json
import logging
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import httpx
import uvicorn

from server.eval.runner import _grade_item, _index_items
from server.pipeline.photos import REPO_ROOT
from server.security import api_token, confined_path, write_file_under

logger = logging.getLogger("eval.e2e")

DATA_ROOT = REPO_ROOT / "data"
DEFAULT_UNSEEN2_DIR = REPO_ROOT / "data" / "reonic" / "testcases" / "unseen-2"
_LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def _data_file(rel: str | Path) -> Path:
    return confined_path(DATA_ROOT, REPO_ROOT / rel)


def _validate_local_base_url(base_url: str) -> str:
    parsed = urlparse(base_url.strip())
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in _LOCAL_HOSTS:
        raise ValueError("e2e --base-url must point to http://127.0.0.1 or http://localhost.")
    return base_url.rstrip("/")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _ensure_api_server(base_url: str | None) -> Iterator[str]:
    """Use caller's local URL if given; otherwise run the real FastAPI app on an ephemeral localhost port."""
    if base_url:
        yield _validate_local_base_url(base_url)
        return

    from server.main import app

    port = _pick_free_port()
    url = f"http://127.0.0.1:{port}"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name="e2e-uvicorn")
    thread.start()

    deadline = time.monotonic() + 15.0
    ready = False
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{url}/health", timeout=1.0)
            if resp.status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)

    if not ready:
        server.should_exit = True
        raise RuntimeError("Local FastAPI server did not become healthy within 15 s.")

    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _clean_label(text: str) -> str:
    without_parens = re.sub(r"\s*\([^)]*\)", "", text)
    return re.sub(r"\s+", " ", without_parens).strip().rstrip("?:.")


def _submit_and_poll_visit(
    base_url: str,
    headers: dict[str, str],
    manifest: dict[str, Any],
    *,
    poll_timeout_s: float = 360.0,
) -> tuple[dict[str, Any], str, float]:
    """Drop one visit bundle onto POST /visits multipart and poll GET /visits/{id} until 200."""
    checklist_path = _data_file(manifest["checklist_path"])
    transcript_path = _data_file(manifest["transcript_path"])
    audio_path = _data_file(manifest["audio_path"]) if manifest.get("audio_path") else None
    all_photo_entries = list(manifest.get("photos", [])) + list(manifest.get("extra_bundle_photos", []))
    photo_paths = [_data_file(p["path"]) for p in all_photo_entries]

    files: list[tuple[str, tuple[str, bytes, str]]] = [
        ("checklist", (checklist_path.name, checklist_path.read_bytes(), "application/json")),
        ("transcript", (transcript_path.name, transcript_path.read_bytes(), "application/json")),
    ]
    if audio_path is not None:
        files.append(("audio", (audio_path.name, audio_path.read_bytes(), "audio/wav")))
    for p in photo_paths:
        files.append(("photos", (p.name, p.read_bytes(), "image/jpeg")))

    t0 = time.monotonic()
    visit_id: str | None = None
    with httpx.Client(timeout=60.0) as client:
        for attempt in range(20):
            resp = client.post(f"{base_url}/visits", headers=headers, files=files)
            if resp.status_code == 202:
                visit_id = str(resp.json()["visitId"])
                break
            if resp.status_code == 429:
                wait_s = min(8.0, 2.0 + attempt)
                logger.info("visit %s throttled (429), retrying in %.1fs", manifest["id"], wait_s)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"POST /visits failed for {manifest['id']} with HTTP {resp.status_code}")

        if not visit_id:
            raise RuntimeError(f"POST /visits stayed throttled for {manifest['id']}")

        deadline = time.monotonic() + poll_timeout_s
        while time.monotonic() < deadline:
            poll = client.get(f"{base_url}/visits/{visit_id}", headers=headers)
            if poll.status_code == 200:
                return poll.json(), visit_id, round(time.monotonic() - t0, 1)
            if poll.status_code == 202:
                time.sleep(1.5)
                continue
            raise RuntimeError(f"GET /visits/{visit_id} failed for {manifest['id']} with HTTP {poll.status_code}")

    raise TimeoutError(f"Timed out waiting for visit {manifest['id']} after {poll_timeout_s:.0f}s")


def _fetch_sms_draft(base_url: str, headers: dict[str, str], visit_id: str) -> dict[str, Any]:
    """Request an SMS draft only (action='draft'; NEVER approve or send)."""
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{base_url}/visits/{visit_id}/ask",
            headers={**headers, "Content-Type": "application/json"},
            json={"action": "draft"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"POST /visits/{visit_id}/ask (draft) returned HTTP {resp.status_code}")
        return resp.json()


def _grade_e2e_visit(
    manifest: dict[str, Any],
    result: dict[str, Any],
    sms_draft: dict[str, Any] | None,
    elapsed_s: float,
) -> dict[str, Any]:
    items_by_id = _index_items(result["checklist"])
    expected_items: dict[str, dict[str, Any]] = manifest.get("expected_items", {})

    # 1. Item accuracy
    item_pass = 0
    item_total = 0
    item_misses: list[dict[str, Any]] = []
    for iid, spec in expected_items.items():
        item = items_by_id.get(iid)
        item_total += 1
        if item is None:
            item_misses.append({"id": iid, "title": spec.get("title", iid), "detail": "item_id not in checklist"})
            continue
        ok, detail = _grade_item(item, spec)
        if ok:
            item_pass += 1
        else:
            item_misses.append({"id": iid, "title": item.get("title", iid), "detail": detail})

    # 2. Voice-note facts reaching checklist
    voice_ids: list[str] = list(manifest.get("voice_expected_item_ids") or [])
    voice_pass = 0
    voice_misses: list[str] = []
    for iid in voice_ids:
        item = items_by_id.get(iid)
        spec = expected_items.get(iid)
        if item is not None and spec is not None:
            ok, detail = _grade_item(item, spec)
            if ok:
                voice_pass += 1
            else:
                voice_misses.append(f"{spec.get('title', iid)}: {detail}")

    # 3. Photo slot & quality accuracy (graded on the visit's 3 owned unseen photos)
    pred_by_file = {str(p.get("file") or ""): p for p in result.get("photos") or []}
    owned_photos: list[dict[str, Any]] = list(manifest.get("photos") or [])
    slot_ok = 0
    qual_ok = 0
    photo_details: list[dict[str, Any]] = []
    for entry in owned_photos:
        fname = entry["filename"]
        pred = pred_by_file.get(fname)
        exp_slots = list(entry.get("expected_slots") or [])
        exp_qual = str(entry.get("expected_quality") or "ok")
        if pred is None:
            photo_details.append({"file": fname, "slot_ok": False, "qual_ok": False, "note": "missing from response"})
            continue
        pred_slots = list(pred.get("slots") or [])
        pred_qual = str(pred.get("quality") or "ok")
        is_slot = (len(pred_slots) == 0) if not exp_slots else any(s in pred_slots for s in exp_slots)
        is_qual = pred_qual == exp_qual
        if is_slot:
            slot_ok += 1
        if is_qual:
            qual_ok += 1
        photo_details.append(
            {
                "file": fname,
                "slot_ok": is_slot,
                "qual_ok": is_qual,
                "expected_quality": exp_qual,
                "predicted_quality": pred_qual,
                "shows": str(pred.get("shows") or "")[:70],
            }
        )

    # 4. Flags check (domain risk flags + photo-quality missing flags)
    flags = list(result.get("flags") or [])
    flag_texts = [
        str(f.get("text") or "").lower()
        for f in flags
        if f.get("level") == "risk"
        or (f.get("level") == "missing" and "photo quality" in str(f.get("text") or "").lower())
    ]
    exp_risks = list(manifest.get("expected_risk_keywords") or [])
    risk_hits = [kw for kw in exp_risks if any(kw.lower() in ft for ft in flag_texts)]
    risk_missing = [kw for kw in exp_risks if kw not in risk_hits]

    # 5. Handoff ready teams check
    handoff = list(result.get("handoff") or [])
    ready_teams = [str(row.get("team") or "") for row in handoff if row.get("status") == "ready"]
    not_ready_details = [
        f"{row.get('label')}: {row.get('status')} ({row.get('summary')}) — {'; '.join(row.get('notes') or [])}"
        for row in handoff
        if row.get("status") != "ready"
    ]
    complete_flag = bool(manifest.get("complete"))
    complete_ready_ok = (len(ready_teams) == len(handoff) and len(handoff) == 5) if complete_flag else None

    # 6. Homeowner SMS draft check (draft only, never send)
    sms_ok = False
    sms_summary = "n/a"
    if complete_flag:
        if sms_draft is not None:
            missing_in_draft = list(sms_draft.get("missingItems") or [])
            sms_ok = len(missing_in_draft) == 0
            sms_summary = "0 missing (ready to sync)" if sms_ok else f"FAIL ({len(missing_in_draft)} missing)"
        else:
            sms_ok = bool(complete_ready_ok)
            sms_summary = "ready to sync" if sms_ok else "blocked"
    elif sms_draft is not None:
        draft_missing = list(sms_draft.get("missingItems") or [])
        draft_missing_low = [m.lower() for m in draft_missing]
        draft_msg = str(sms_draft.get("message") or "")
        # Expected missing REQUIRED answers from our answer key
        expected_req_missing = [
            _clean_label(spec["title"])
            for spec in expected_items.values()
            if spec.get("status") == "missing" and spec.get("required")
        ]
        matched_req = [
            lbl
            for lbl in expected_req_missing
            if any(lbl.lower() in m or m in lbl.lower() for m in draft_missing_low)
        ]
        poor_expected = sum(1 for p in owned_photos if p.get("expected_quality", "ok") != "ok")
        retakes_in_draft = sum(1 for m in draft_missing_low if m.startswith("clear "))
        # Also verify draft matches the Homeowner handoff row labels
        ho_row = next((r for r in handoff if r.get("team") == "homeowner"), None)
        ho_labels = [str(it.get("label") or "").lower() for it in (ho_row or {}).get("items") or []]
        exact_ho_match = set(draft_missing_low) == set(ho_labels) if ho_row is not None else True

        sms_ok = (
            sms_draft.get("status") == "draft"
            and 0 < len(draft_msg) <= 120
            and len(matched_req) == len(expected_req_missing)
            and retakes_in_draft >= poor_expected
            and exact_ho_match
        )
        sms_summary = (
            f"PASS ({len(matched_req)}/{len(expected_req_missing)} req, {retakes_in_draft} retake, {len(draft_msg)}ch)"
            if sms_ok
            else f"FAIL ({len(matched_req)}/{len(expected_req_missing)} req, {retakes_in_draft}/{poor_expected} retake, ho={exact_ho_match})"
        )

    return {
        "id": manifest["id"],
        "label": manifest.get("label", manifest["id"]),
        "language": manifest.get("language", "en"),
        "checklist_kind": manifest.get("checklist_kind", "reonic-example"),
        "complete": complete_flag,
        "item_pass": item_pass,
        "item_total": item_total,
        "item_misses": item_misses,
        "photo_slot_ok": slot_ok,
        "photo_qual_ok": qual_ok,
        "photo_total": len(owned_photos),
        "photo_details": photo_details,
        "voice_pass": voice_pass,
        "voice_total": len(voice_ids),
        "voice_misses": voice_misses,
        "risk_hits": len(risk_hits),
        "risk_total": len(exp_risks),
        "risk_missing": risk_missing,
        "ready_count": len(ready_teams),
        "team_total": len(handoff),
        "ready_teams": ready_teams,
        "not_ready_details": not_ready_details,
        "complete_ready_ok": complete_ready_ok,
        "sms_ok": sms_ok,
        "sms_summary": sms_summary,
        "sms_draft_message": (sms_draft or {}).get("message", ""),
        "elapsed_s": elapsed_s,
    }


def format_markdown_report(rows: list[dict[str, Any]]) -> str:
    lines: list[str] = [
        "# Unseen-2 End-to-End Evaluation Report",
        "",
        "| Visit | Lang | Checklist | Items | Photos (slot / qual) | Voice | Flags | Ready teams | SMS check | Run time |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    tot_item_pass = sum(r["item_pass"] for r in rows)
    tot_item_total = sum(r["item_total"] for r in rows)
    tot_slot_ok = sum(r["photo_slot_ok"] for r in rows)
    tot_qual_ok = sum(r["photo_qual_ok"] for r in rows)
    tot_photos = sum(r["photo_total"] for r in rows)
    tot_voice_pass = sum(r["voice_pass"] for r in rows)
    tot_voice_total = sum(r["voice_total"] for r in rows)
    tot_risk_hits = sum(r["risk_hits"] for r in rows)
    tot_risk_total = sum(r["risk_total"] for r in rows)
    complete_rows = [r for r in rows if r["complete"]]
    complete_pass = sum(1 for r in complete_rows if r["complete_ready_ok"])
    incomp_rows = [r for r in rows if not r["complete"]]
    sms_pass = sum(1 for r in incomp_rows if r["sms_ok"])
    tot_time = round(sum(r["elapsed_s"] for r in rows), 1)

    for r in rows:
        item_pct = (r["item_pass"] / r["item_total"] * 100.0) if r["item_total"] else 0.0
        item_cell = f"{r['item_pass']}/{r['item_total']} ({item_pct:.0f}%)"
        photo_cell = f"{r['photo_slot_ok']}/{r['photo_total']} / {r['photo_qual_ok']}/{r['photo_total']}"
        voice_cell = f"{r['voice_pass']}/{r['voice_total']}" if r["voice_total"] else "—"
        flag_cell = f"{r['risk_hits']}/{r['risk_total']}" if r["risk_total"] else "0 risks"
        ready_cell = f"{r['ready_count']}/{r['team_total']}" + (" (complete)" if r["complete"] else "")
        lines.append(
            f"| `{r['id']}` | {r['language']} | {r['checklist_kind']} | {item_cell} | {photo_cell} | "
            f"{voice_cell} | {flag_cell} | {ready_cell} | {r['sms_summary']} | {r['elapsed_s']:.1f}s |"
        )

    overall_item_pct = (tot_item_pass / tot_item_total * 100.0) if tot_item_total else 0.0
    overall_slot_pct = (tot_slot_ok / tot_photos * 100.0) if tot_photos else 0.0
    overall_qual_pct = (tot_qual_ok / tot_photos * 100.0) if tot_photos else 0.0
    overall_voice_pct = (tot_voice_pass / tot_voice_total * 100.0) if tot_voice_total else 0.0
    overall_risk_pct = (tot_risk_hits / tot_risk_total * 100.0) if tot_risk_total else 0.0

    n_en = sum(1 for r in rows if r["language"] == "en")
    n_reonic = sum(1 for r in rows if r["checklist_kind"] == "reonic-example")
    lines.append(
        f"| **TOTAL ({len(rows)} visits)** | {n_en} EN / {len(rows) - n_en} DE | "
        f"{n_reonic} Reonic / {len(rows) - n_reonic} Custom | "
        f"**{tot_item_pass}/{tot_item_total} ({overall_item_pct:.1f}%)** | "
        f"**{tot_slot_ok}/{tot_photos} ({overall_slot_pct:.1f}%) / {tot_qual_ok}/{tot_photos} ({overall_qual_pct:.1f}%)** | "
        f"**{tot_voice_pass}/{tot_voice_total} ({overall_voice_pct:.1f}%)** | "
        f"**{tot_risk_hits}/{tot_risk_total} ({overall_risk_pct:.1f}%)** | "
        f"**{complete_pass}/{len(complete_rows)} complete ready** | "
        f"**{sms_pass}/{len(incomp_rows)} drafts OK** | **{tot_time:.1f}s sum** |"
    )

    # Transparent diagnostics section (misses, non-ready details on complete visits, sample SMS drafts)
    lines.append("")
    lines.append("## Diagnostics")
    any_issue = False
    for r in rows:
        if r["item_misses"] or r["voice_misses"] or r["risk_missing"] or (r["complete"] and not r["complete_ready_ok"]):
            any_issue = True
            lines.append(f"- **`{r['id']}`**:")
            for m in r["item_misses"]:
                lines.append(f"  - Item miss `{m['title']}`: {m['detail']}")
            for vm in r["voice_misses"]:
                lines.append(f"  - Voice miss: {vm}")
            if r["risk_missing"]:
                lines.append(f"  - Missing risk flags: {r['risk_missing']}")
            if r["complete"] and r["not_ready_details"]:
                lines.append(f"  - Complete visit non-ready teams: {r['not_ready_details']}")
        for pd in r["photo_details"]:
            if not pd["slot_ok"] or not pd["qual_ok"]:
                any_issue = True
                lines.append(
                    f"- **`{r['id']}` photo `{pd['file']}`**: slot_ok={pd['slot_ok']}, "
                    f"qual={pd.get('predicted_quality')} (expected {pd.get('expected_quality')})"
                )
    if not any_issue:
        lines.append("- Zero misses across all items, photos, voice notes, flags, and complete-visit handoffs.")

    lines.append("")
    lines.append("## Sample Homeowner SMS Drafts (draft only, never sent)")
    for r in incomp_rows:
        lines.append(f"- `{r['id']}`: `{r['sms_draft_message']}`")

    return "\n".join(lines) + "\n"


def run_e2e(
    unseen_dir: Path = DEFAULT_UNSEEN2_DIR,
    *,
    base_url: str | None = None,
    concurrency: int = 2,
) -> tuple[list[dict[str, Any]], str]:
    unseen_dir = confined_path(DATA_ROOT, Path(unseen_dir).absolute())
    visits_dir = unseen_dir / "visits"
    if not visits_dir.is_dir():
        raise FileNotFoundError(
            f"No unseen-2 manifests at {visits_dir}; run 'python -m server.eval.generate_unseen2' first."
        )

    manifest_paths = [confined_path(visits_dir, p.name) for p in sorted(visits_dir.glob("*.json"))]
    manifests = [json.loads(p.read_text(encoding="utf-8")) for p in manifest_paths]
    if not manifests:
        raise FileNotFoundError(f"No visit manifest JSON files found in {visits_dir}")

    # Token is read from APP_API_TOKEN or data/.secrets/api_token and NEVER printed or logged.
    headers = {"Authorization": f"Bearer {api_token()}"}

    with _ensure_api_server(base_url) as api_url:
        logger.info("running e2e over %d visits against %s (concurrency=%d)", len(manifests), api_url, concurrency)

        def _run_one(m: dict[str, Any]) -> dict[str, Any]:
            result, visit_id, elapsed_s = _submit_and_poll_visit(api_url, headers, m)
            sms_draft = _fetch_sms_draft(api_url, headers, visit_id)
            row = _grade_e2e_visit(m, result, sms_draft, elapsed_s)
            logger.info(
                "done %s items=%d/%d photos=%d/%d voice=%d/%d ready=%d/%d time=%.1fs",
                row["id"],
                row["item_pass"],
                row["item_total"],
                row["photo_slot_ok"],
                row["photo_total"],
                row["voice_pass"],
                row["voice_total"],
                row["ready_count"],
                row["team_total"],
                row["elapsed_s"],
            )
            return row

        workers = max(1, min(int(concurrency), 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(_run_one, manifests))

    report_md = format_markdown_report(rows)
    write_file_under(unseen_dir, "report.md", report_md.encode("utf-8"))
    write_file_under(
        unseen_dir,
        "e2e_report.json",
        (json.dumps(rows, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )
    logger.info("wrote report to %s", (unseen_dir / "report.md").relative_to(REPO_ROOT))
    return rows, report_md


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Run one-drop end-to-end evaluation across unseen-2 visits.")
    parser.add_argument("--dir", type=Path, default=DEFAULT_UNSEEN2_DIR)
    parser.add_argument("--base-url", type=str, default=None, help="Optional running local API URL (http://127.0.0.1:8000)")
    parser.add_argument("--concurrency", type=int, default=2, help="Concurrent visit drops (max 2)")
    args = parser.parse_args()

    _rows, report_md = run_e2e(args.dir, base_url=args.base_url, concurrency=args.concurrency)
    print(report_md)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
