import argparse
import json
import logging
import re
from pathlib import Path
from typing import Any

from server.eval.second_checklist import build_second_checklist
from server.pipeline.photos import DEFAULT_MODEL, REPO_ROOT, triage_photos
from server.pipeline.resolve import run_visit_pipeline
from server.security import confined_path, write_bytes_no_follow

logger = logging.getLogger("eval.runner")

DEFAULT_TESTCASES_DIR = REPO_ROOT / "data" / "reonic" / "testcases"
DEFAULT_DEMO_VISIT_PATH = REPO_ROOT / "data" / "reonic" / "demo_visit.json"
DATA_ROOT = REPO_ROOT / "data"


def _data_file(rel: str | Path) -> Path:
    """A repo-relative path from a test case: it must stay inside data/ and pass through no symlink."""
    return confined_path(DATA_ROOT, REPO_ROOT / rel)
FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext", "Image"}

_FLAG_TAG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("meter_cabinet", re.compile(r"meter\s+cabinet|zählerschrank", re.IGNORECASE)),
    ("asbestos", re.compile(r"asbest|eternit|fibre\s+cement|fiber\s+cement", re.IGNORECASE)),
    ("main_fuse", re.compile(r"main\s+fuse|service\s+connection\s+box|hausanschluss|\bhak\b", re.IGNORECASE)),
    ("roof_obstacles", re.compile(r"roof\s+obstacles|shading|tile\s+condition", re.IGNORECASE)),
    ("existing_systems", re.compile(r"existing\s+energy\s+hardware|existing\s+pv|solar\s+thermal|wallbox", re.IGNORECASE)),
    ("neighbour_distance", re.compile(r"neighbou?r|acoustic|noise", re.IGNORECASE)),
    ("hot_water", re.compile(r"hot[-\s]?water|instantaneous|combi\s+boiler", re.IGNORECASE)),
    ("tight_access", re.compile(r"tight\s+delivery\s+access|low\s+ceiling|stairs", re.IGNORECASE)),
    ("scaffolding", re.compile(r"scaffolding|gerüst", re.IGNORECASE)),
    ("heritage", re.compile(r"heritage|listed\s+building|monument", re.IGNORECASE)),
    ("photo_quality", re.compile(r"photo\s+quality|glare|blurry|dark|finger", re.IGNORECASE)),
)


def _format_item_value(item: dict[str, Any], val: Any) -> Any:
    pmap = _part_label_map(item)
    itype = item.get("type")
    if itype == "Radio" and isinstance(val, str):
        return pmap.get(val, val)
    if itype == "Checkbox" and isinstance(val, list):
        return [pmap.get(v, v) for v in val]
    if itype == "Image" and isinstance(val, dict):
        return {pmap.get(k, k): len(v) for k, v in val.items() if v}
    return val


def _classify_flag_tag(flag: dict[str, Any]) -> str:
    lvl = str(flag.get("level") or "")
    txt = str(flag.get("text") or "")
    if lvl == "conflict":
        return "conflict"
    if lvl == "missing":
        return "missing"
    for tag, pattern in _FLAG_TAG_RULES:
        if pattern.search(txt):
            return f"risk:{tag}"
    return f"risk:{txt[:48].lower()}"


def _index_items(checklist: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                out[item["id"]] = item
    return out


def _part_label_map(item: dict[str, Any]) -> dict[str, str]:
    return {p["id"]: p.get("text") or p.get("title") or p["id"] for p in item.get("parts", [])}


def _grade_item(item: dict[str, Any], spec: dict[str, Any]) -> tuple[bool, str]:
    """Grade one resolved checklist item against an expected ground-truth spec."""
    res = item.get("result") or {}
    actual_status = res.get("status", "missing")
    actual_val = res.get("value")
    itype = item.get("type")
    pmap = _part_label_map(item)

    exp_status = spec.get("status", "filled")

    if exp_status == "missing":
        ok = actual_status == "missing"
        if ok:
            return True, "missing OK"
        return False, f"expected missing, got {actual_status} ({actual_val!r})"

    if exp_status == "conflict":
        if actual_status != "conflict":
            return False, f"expected conflict, got {actual_status} ({pmap.get(actual_val, actual_val)!r})"
        exp_part = spec.get("part_id")
        if exp_part and actual_val != exp_part:
            return (
                False,
                f"conflict detected, but final value {pmap.get(actual_val, actual_val)!r} != {pmap.get(exp_part, exp_part)!r}",
            )
        return True, f"conflict OK ({pmap.get(actual_val, actual_val)})"

    # Expected filled
    if itype == "Radio":
        exp_part = spec.get("part_id")
        ok = actual_status == "filled" and actual_val == exp_part
        if ok:
            return True, f"filled={pmap.get(actual_val, actual_val)}"
        return (
            False,
            f"expected filled={pmap.get(exp_part, exp_part)!r}, got {actual_status}={pmap.get(actual_val, actual_val)!r}",
        )

    if itype == "Checkbox":
        exp_parts = set(spec.get("part_ids", []))
        actual_parts = set(actual_val or []) if isinstance(actual_val, list) else set()
        ok = actual_status == "filled" and actual_parts == exp_parts
        if ok:
            return True, "checkbox OK"
        exp_lbl = sorted(pmap.get(p, p) for p in exp_parts)
        act_lbl = sorted(pmap.get(p, p) for p in actual_parts)
        return False, f"expected filled={exp_lbl}, got {actual_status}={act_lbl}"

    if itype == "Freetext":
        if actual_status != "filled" or not isinstance(actual_val, str) or not actual_val.strip():
            return False, f"expected filled freetext, got {actual_status}={actual_val!r}"
        low = actual_val.lower()
        missing_kw = [kw for kw in spec.get("keywords", []) if kw.lower() not in low]
        if missing_kw:
            return False, f"missing keyword(s) {missing_kw} in {actual_val!r}"
        return True, "freetext OK"

    return False, f"unsupported eval item type {itype}"


def evaluate_visit_case(
    case_path: Path,
    *,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> dict[str, Any]:
    case = json.loads(case_path.read_text(encoding="utf-8"))
    checklist_path = _data_file(case["checklist_path"])
    transcript_path = _data_file(case["transcript_path"])
    photo_paths = [_data_file(p) for p in case.get("photo_paths", [])]

    checklist = json.loads(checklist_path.read_text(encoding="utf-8"))
    transcript = json.loads(transcript_path.read_text(encoding="utf-8"))

    result = run_visit_pipeline(
        checklist,
        photo_paths,
        transcript,
        visit_id=case["id"],
        model=model,
        use_cache=use_cache,
    )

    items_by_id = _index_items(result["checklist"])
    expected_items: dict[str, dict[str, Any]] = case.get("expected_items", {})

    passed = 0
    total = 0
    filled_ok = 0
    filled_total = 0
    missing_ok = 0
    missing_total = 0
    conflict_ok = 0
    conflict_total = 0
    misses: list[dict[str, Any]] = []

    for item_id, spec in expected_items.items():
        if spec.get("debatable"):
            continue
        item = items_by_id.get(item_id)
        if item is None:
            total += 1
            misses.append({"item_id": item_id, "title": "(missing from checklist)", "detail": "item_id not found"})
            continue

        ok, detail = _grade_item(item, spec)
        total += 1
        exp_st = spec.get("status", "filled")
        if exp_st == "missing":
            missing_total += 1
            if ok:
                missing_ok += 1
        elif exp_st == "conflict":
            conflict_total += 1
            if ok:
                conflict_ok += 1
        else:
            filled_total += 1
            if ok:
                filled_ok += 1

        if ok:
            passed += 1
        else:
            misses.append(
                {
                    "item_id": item_id,
                    "title": item.get("title", item_id),
                    "expected_status": exp_st,
                    "detail": detail,
                }
            )

    # Check expected risk flag keywords (informational — also surfaces T22 gap on custom checklist)
    risk_texts = [f["text"].lower() for f in result["flags"] if f["level"] == "risk"]
    exp_risks: list[str] = case.get("expected_risk_keywords", [])
    risk_hits = [kw for kw in exp_risks if any(kw.lower() in rt for rt in risk_texts)]

    max_conf = max(
        (
            float(it["result"].get("confidence", 0.0))
            for it in items_by_id.values()
            if "result" in it
        ),
        default=0.0,
    )

    unexpected_fills: list[dict[str, Any]] = []
    for item_id, item in items_by_id.items():
        if item_id in expected_items:
            continue
        if item.get("type") not in FILLABLE_TYPES:
            continue
        res = item.get("result") or {}
        st = res.get("status", "missing")
        if st in ("filled", "conflict"):
            unexpected_fills.append(
                {
                    "item_id": item_id,
                    "title": item.get("title", item_id),
                    "status": st,
                    "value": _format_item_value(item, res.get("value")),
                    "confidence": round(float(res.get("confidence", 0.0)), 2),
                }
            )

    return {
        "id": case["id"],
        "label": case.get("label", case["id"]),
        "language": case.get("language", "en"),
        "checklist_kind": case.get("checklist_kind", "reonic-example"),
        "passed": passed,
        "total": total,
        "accuracy": (passed / total) if total else 0.0,
        "filled_ok": filled_ok,
        "filled_total": filled_total,
        "missing_ok": missing_ok,
        "missing_total": missing_total,
        "conflict_ok": conflict_ok,
        "conflict_total": conflict_total,
        "risk_hits": len(risk_hits),
        "risk_total": len(exp_risks),
        "risk_missing": [kw for kw in exp_risks if kw not in risk_hits],
        "max_confidence": max_conf,
        "misses": misses,
        "unexpected_fills": unexpected_fills,
    }


def evaluate_cross_checklist_flags(
    demo_visit_path: Path = DEFAULT_DEMO_VISIT_PATH,
    second_checklist_path: Path | None = None,
    *,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run the same demo visit on both checklists and compare domain risk + conflict flags (T22)."""
    demo_visit_path = confined_path(DATA_ROOT, demo_visit_path.absolute())
    demo = json.loads(demo_visit_path.read_text(encoding="utf-8"))
    reonic_dir = demo_visit_path.parent
    example_checklist = json.loads(
        confined_path(reonic_dir, demo.get("checklist", "checklist.example.en.json")).read_text(encoding="utf-8")
    )
    if second_checklist_path is not None and second_checklist_path.is_file():
        second_checklist = json.loads(second_checklist_path.read_text(encoding="utf-8"))
    else:
        second_checklist = build_second_checklist()

    transcript_name = demo.get("transcript")
    transcript = (
        json.loads(confined_path(reonic_dir, transcript_name).read_text(encoding="utf-8"))
        if transcript_name
        else None
    )
    images_dir = reonic_dir / "images"
    photo_paths = [confined_path(images_dir, fname) for fname in demo.get("photos", [])]
    photo_paths = [p for p in photo_paths if p.is_file()]

    ex_res = run_visit_pipeline(
        example_checklist,
        photo_paths,
        transcript,
        visit_id="demo-example-cl",
        model=model,
        use_cache=use_cache,
    )
    sec_res = run_visit_pipeline(
        second_checklist,
        photo_paths,
        transcript,
        visit_id="demo-second-cl",
        model=model,
        use_cache=use_cache,
    )

    ex_flags = [f for f in ex_res["flags"] if f.get("level") in ("risk", "conflict")]
    sec_flags = [f for f in sec_res["flags"] if f.get("level") in ("risk", "conflict")]
    ex_tags = sorted({_classify_flag_tag(f) for f in ex_flags})
    sec_tags = sorted({_classify_flag_tag(f) for f in sec_flags})
    only_example = sorted(set(ex_tags) - set(sec_tags))
    only_second = sorted(set(sec_tags) - set(ex_tags))

    return {
        "same_flags": ex_tags == sec_tags,
        "example_tags": ex_tags,
        "second_tags": sec_tags,
        "only_in_example": only_example,
        "only_in_second": only_second,
        "example_flags": [{"level": f["level"], "tag": _classify_flag_tag(f), "text": f["text"]} for f in ex_flags],
        "second_flags": [{"level": f["level"], "tag": _classify_flag_tag(f), "text": f["text"]} for f in sec_flags],
    }


def evaluate_unseen_photos(
    manifest_path: Path,
    *,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    checklist_path = _data_file(manifest["checklist_path"])
    checklist = json.loads(checklist_path.read_text(encoding="utf-8"))

    entries: list[dict[str, Any]] = manifest.get("photos", [])
    photo_paths = [_data_file(e["path"]) for e in entries]
    results = triage_photos(photo_paths, checklist, model=model, use_cache=use_cache)

    primary_ok = 0
    any_ok = 0
    quality_ok = 0
    rows: list[dict[str, Any]] = []

    for entry, pred in zip(entries, results, strict=True):
        expected_slots = list(entry.get("expected_slots", []))
        primary_slot = expected_slots[0] if expected_slots else None
        pred_slots = list(pred.get("slots", []))

        if primary_slot is None:
            is_primary = len(pred_slots) == 0
            is_any = len(pred_slots) == 0
        else:
            is_primary = primary_slot in pred_slots
            is_any = any(s in pred_slots for s in expected_slots)

        exp_quality = entry.get("expected_quality", "ok")
        pred_quality = pred.get("quality", "ok")
        is_qual = pred_quality == exp_quality

        if is_primary:
            primary_ok += 1
        if is_any:
            any_ok += 1
        if is_qual:
            quality_ok += 1

        rows.append(
            {
                "file": Path(entry["path"]).name,
                "description": entry.get("description", ""),
                "primary_ok": is_primary,
                "any_slot_ok": is_any,
                "quality_ok": is_qual,
                "expected_quality": exp_quality,
                "predicted_quality": pred_quality,
                "shows": pred.get("shows", ""),
            }
        )

    total = len(entries)
    return {
        "total": total,
        "primary_ok": primary_ok,
        "any_slot_ok": any_ok,
        "quality_ok": quality_ok,
        "primary_accuracy": (primary_ok / total) if total else 0.0,
        "any_slot_accuracy": (any_ok / total) if total else 0.0,
        "quality_accuracy": (quality_ok / total) if total else 0.0,
        "photos": rows,
    }


def format_report(
    visit_reports: list[dict[str, Any]],
    photo_report: dict[str, Any] | None,
    cross_checklist: dict[str, Any] | None = None,
) -> str:
    lines: list[str] = []
    lines.append("=== SITE VISIT COPILOT — EVAL ACCURACY TABLE ===")
    lines.append(
        f"{'Visit':<28} {'Lang':<4} {'Checklist':<15} {'Item Acc':<14} {'Filled':<9} {'Missing':<9} {'Conflict':<9} {'Risks':<7}"
    )
    lines.append("-" * 102)

    tot_pass = 0
    tot_items = 0
    second_cl_rows: list[dict[str, Any]] = []

    for r in visit_reports:
        tot_pass += r["passed"]
        tot_items += r["total"]
        if r["checklist_kind"] != "reonic-example":
            second_cl_rows.append(r)
        acc_str = f"{r['passed']}/{r['total']} ({r['accuracy']*100:5.1f}%)"
        filled_str = f"{r['filled_ok']}/{r['filled_total']}"
        miss_str = f"{r['missing_ok']}/{r['missing_total']}"
        conf_str = f"{r['conflict_ok']}/{r['conflict_total']}"
        risk_str = f"{r['risk_hits']}/{r['risk_total']}"
        lines.append(
            f"{r['id']:<28} {r['language']:<4} {r['checklist_kind']:<15} {acc_str:<14} {filled_str:<9} {miss_str:<9} {conf_str:<9} {risk_str:<7}"
        )

    lines.append("-" * 102)
    overall_pct = (tot_pass / tot_items * 100.0) if tot_items else 0.0
    lines.append(f"{'OVERALL VISITS':<49} {tot_pass}/{tot_items} ({overall_pct:5.1f}%)")
    if second_cl_rows:
        s_pass = sum(r["passed"] for r in second_cl_rows)
        s_tot = sum(r["total"] for r in second_cl_rows)
        s_pct = (s_pass / s_tot * 100.0) if s_tot else 0.0
        lines.append(f"{'SECOND CHECKLIST SUBSET':<49} {s_pass}/{s_tot} ({s_pct:5.1f}%)")

    # Show per-visit misses transparently
    any_misses = any(r["misses"] for r in visit_reports)
    if any_misses:
        lines.append("")
        lines.append("--- Per-item misses ---")
        for r in visit_reports:
            for m in r["misses"]:
                lines.append(f"  [{r['id']}] {m['title']}: {m['detail']}")

    # Show risk flag gaps (e.g. custom checklist before T22)
    risk_gaps = [r for r in visit_reports if r["risk_missing"]]
    if risk_gaps:
        lines.append("")
        lines.append("--- Expected risk flag gaps ---")
        for r in risk_gaps:
            lines.append(f"  [{r['id']}] missed risk keywords: {r['risk_missing']}")

    # Print unexpected fills outside the answer key (for human review, not scored)
    lines.append("")
    lines.append("--- Unexpected fills (outside answer key; for review, not scored) ---")
    for r in visit_reports:
        unexp = r.get("unexpected_fills") or []
        if not unexp:
            lines.append(f"  [{r['id']}] none")
        else:
            lines.append(f"  [{r['id']}] ({len(unexp)} item{'s' if len(unexp) != 1 else ''}):")
            for u in unexp:
                lines.append(
                    f"    - {u['title']} [{u['status']}, conf={u['confidence']}]: {u['value']!r}"
                )

    if cross_checklist is not None:
        lines.append("")
        lines.append("=== SAME-VISIT CROSS-CHECKLIST FLAG COMPARISON (T22) ===")
        verdict = "SAME FLAGS" if cross_checklist["same_flags"] else "DIFFERENT FLAGS"
        lines.append(
            f"Demo visit (example vs second checklist): {verdict} "
            f"(example={len(cross_checklist['example_tags'])}, second={len(cross_checklist['second_tags'])})"
        )
        if cross_checklist["only_in_example"]:
            lines.append(f"  Only in example checklist: {cross_checklist['only_in_example']}")
        if cross_checklist["only_in_second"]:
            lines.append(f"  Only in second checklist:  {cross_checklist['only_in_second']}")
        lines.append("  Example checklist risk/conflict flags:")
        for fl in cross_checklist["example_flags"]:
            lines.append(f"    - [{fl['tag']}] {fl['text']}")
        lines.append("  Second checklist risk/conflict flags:")
        for fl in cross_checklist["second_flags"]:
            lines.append(f"    - [{fl['tag']}] {fl['text']}")

    if photo_report is not None:
        lines.append("")
        lines.append("=== UNSEEN GENERATED PHOTOS (Gemini Image Model) ===")
        t = photo_report["total"]
        lines.append(
            f"Primary slot: {photo_report['primary_ok']}/{t} ({photo_report['primary_accuracy']*100:.1f}%) | "
            f"Acceptable slot: {photo_report['any_slot_ok']}/{t} ({photo_report['any_slot_accuracy']*100:.1f}%) | "
            f"Quality: {photo_report['quality_ok']}/{t} ({photo_report['quality_accuracy']*100:.1f}%)"
        )
        for p in photo_report["photos"]:
            s_mark = "OK" if p["any_slot_ok"] else "MISS"
            q_mark = "OK" if p["quality_ok"] else f"MISS({p['predicted_quality']}!={p['expected_quality']})"
            lines.append(
                f"  - {p['file']:<30} slot={s_mark:<4} quality={q_mark:<12} shows={p['shows'][:60]}"
            )

    return "\n".join(lines)


def run_eval(
    testcases_dir: Path = DEFAULT_TESTCASES_DIR,
    *,
    model: str = DEFAULT_MODEL,
    use_cache: bool = True,
    write_report: bool = True,
) -> dict[str, Any]:
    testcases_dir = confined_path(DATA_ROOT, Path(testcases_dir).absolute())
    visits_dir = testcases_dir / "visits"
    if not visits_dir.is_dir():
        raise FileNotFoundError(
            f"No testcases found at {visits_dir}; run 'python -m server.eval.generate' first."
        )

    case_paths = [confined_path(visits_dir, p.name) for p in sorted(visits_dir.glob("*.json"))]
    visit_reports = [evaluate_visit_case(p, model=model, use_cache=use_cache) for p in case_paths]

    photos_manifest = testcases_dir / "unseen_photos.json"
    photo_report = (
        evaluate_unseen_photos(photos_manifest, model=model, use_cache=use_cache)
        if photos_manifest.is_file()
        else None
    )

    second_cl_path = testcases_dir / "checklist.custom.json"
    cross_checklist = (
        evaluate_cross_checklist_flags(
            DEFAULT_DEMO_VISIT_PATH,
            second_cl_path if second_cl_path.is_file() else None,
            model=model,
            use_cache=use_cache,
        )
        if DEFAULT_DEMO_VISIT_PATH.is_file()
        else None
    )

    payload = {
        "model": model,
        "visits": visit_reports,
        "cross_checklist_flags": cross_checklist,
        "unseen_photos": photo_report,
    }
    if write_report:
        write_bytes_no_follow(
            confined_path(testcases_dir, "eval_report.json"),
            (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        )
    return payload


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Run Site Visit Copilot accuracy eval suite.")
    parser.add_argument("--dir", type=Path, default=DEFAULT_TESTCASES_DIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    payload = run_eval(args.dir, model=args.model, use_cache=not args.no_cache)
    print(format_report(payload["visits"], payload["unseen_photos"], payload.get("cross_checklist_flags")))
    return 0
