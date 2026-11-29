import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as server_main
from server import security
from server.main import app

client = TestClient(app)


def _mini_checklist() -> dict[str, Any]:
    return {
        "type": "PV",
        "blocks": [
            {
                "name": "PV",
                "segments": [
                    {
                        "name": "Basics",
                        "items": [
                            {
                                "id": "i-note",
                                "type": "Freetext",
                                "title": "Notes",
                                "required": False,
                                "parts": [],
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _jpeg_bytes(size: int = 32) -> bytes:
    return b"\xff\xd8\xff\xe0" + b"\x00" * max(0, size - 4)


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _webp_bytes() -> bytes:
    return b"RIFF\x18\x00\x00\x00WEBP" + b"\x00" * 12


def _heic_bytes() -> bytes:
    return b"\x00\x00\x00\x18ftypheic" + b"\x00" * 12


def test_image_magic_bytes_detection_and_415_rejection(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(server_main, "triage_photos", lambda paths, tpl, **kw: [])
    monkeypatch.setattr(server_main, "extract_transcript_facts", lambda tx, tpl, **kw: [])

    assert server_main._detect_image_extension(_jpeg_bytes()) == ".jpeg"
    assert server_main._detect_image_extension(_png_bytes()) == ".png"
    assert server_main._detect_image_extension(_webp_bytes()) == ".webp"
    assert server_main._detect_image_extension(_heic_bytes()) == ".heic"
    assert server_main._detect_image_extension(b"<html><script>alert(1)</script></html>") is None

    checklist_bytes = json.dumps(_mini_checklist()).encode("utf-8")

    # Spoofed .jpg filename containing HTML/text bytes -> 415 on POST /visits
    res = client.post(
        "/visits",
        files=[
            ("checklist", ("cl.json", checklist_bytes, "application/json")),
            ("photos", ("spoofed.jpg", b"<html>not an image</html>", "image/jpeg")),
        ],
    )
    assert res.status_code == 415

    # Non-image uploaded to POST /visits/{id}/photos -> 415
    empty = client.post("/visits", json={"checklist": _mini_checklist()})
    assert empty.status_code == 200
    visit_id = empty.json()["visitId"]
    bad_add = client.post(
        f"/visits/{visit_id}/photos",
        files=[("photos", ("evil.png", b"#!/bin/sh\necho hi", "image/png"))],
    )
    assert bad_add.status_code == 415

    # Non-audio uploaded to POST /voice/transcribe -> 415
    bad_audio = client.post(
        "/voice/transcribe",
        files={"audio": ("fake.wav", b"not audio at all", "audio/wav")},
    )
    assert bad_audio.status_code == 415


def test_upload_size_and_count_caps_return_413(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(server_main, "MAX_PHOTO_BYTES", 1024)
    monkeypatch.setattr(server_main, "MAX_PHOTOS_PER_VISIT", 2)
    monkeypatch.setattr(server_main, "MAX_JSON_BYTES", 512)
    monkeypatch.setattr(server_main, "MAX_AUDIO_BYTES", 1024)
    monkeypatch.setattr(server_main, "triage_photos", lambda paths, tpl, **kw: [])

    cl_bytes = json.dumps(_mini_checklist()).encode("utf-8")

    # 1. Oversized photo -> 413
    big_photo = client.post(
        "/visits",
        files=[
            ("checklist", ("cl.json", cl_bytes, "application/json")),
            ("photos", ("big.jpeg", _jpeg_bytes(2048), "image/jpeg")),
        ],
    )
    assert big_photo.status_code == 413

    # 2. Too many photos (> MAX_PHOTOS_PER_VISIT) -> 413
    too_many = client.post(
        "/visits",
        files=[
            ("checklist", ("cl.json", cl_bytes, "application/json")),
            ("photos", ("a.jpeg", _jpeg_bytes(32), "image/jpeg")),
            ("photos", ("b.jpeg", _jpeg_bytes(32), "image/jpeg")),
            ("photos", ("c.jpeg", _jpeg_bytes(32), "image/jpeg")),
        ],
    )
    assert too_many.status_code == 413

    # 2b. Exceeding Starlette max_files (MAX_PHOTOS_PER_VISIT + 2 = 4) -> 400 from parser before handler
    way_too_many = client.post(
        "/visits",
        files=[("photos", (f"p{i}.jpeg", _jpeg_bytes(32), "image/jpeg")) for i in range(6)],
    )
    assert way_too_many.status_code == 400
    assert "too many files" in way_too_many.json()["detail"].lower()

    # 3. Oversized transcript JSON -> 413
    big_tx = json.dumps({"segments": [{"timeSeconds": 0, "speaker": "A", "text": "x" * 1000}]}).encode("utf-8")
    big_json_res = client.post(
        "/visits",
        files=[
            ("checklist", ("cl.json", cl_bytes, "application/json")),
            ("transcript", ("tx.json", big_tx, "application/json")),
        ],
    )
    assert big_json_res.status_code == 413

    # 4. Oversized voice audio -> 413
    big_wav = b"RIFF\x00\x08\x00\x00WAVE" + b"\x00" * 2048
    big_audio = client.post("/voice/transcribe", files={"audio": ("big.wav", big_wav, "audio/wav")})
    assert big_audio.status_code == 413


def test_concurrency_cap_returns_429_when_busy_and_releases_slots(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(server_main, "MAX_CONCURRENT_RUNS", 2)

    started = threading.Barrier(2, timeout=3.0)
    release = threading.Event()

    def slow_extract(transcript: Any, template: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        started.wait()
        release.wait(timeout=5.0)
        return []

    monkeypatch.setattr(server_main, "extract_transcript_facts", slow_extract)
    cl_bytes = json.dumps(_mini_checklist()).encode("utf-8")
    tx_bytes = json.dumps({"segments": [{"timeSeconds": 0.0, "speaker": "A", "text": "hi"}]}).encode("utf-8")

    try:
        r1 = client.post(
            "/visits",
            files=[
                ("checklist", ("cl.json", cl_bytes, "application/json")),
                ("transcript", ("t1.json", tx_bytes, "application/json")),
            ],
        )
        r2 = client.post(
            "/visits",
            files=[
                ("checklist", ("cl.json", cl_bytes, "application/json")),
                ("transcript", ("t2.json", tx_bytes, "application/json")),
            ],
        )
        assert r1.status_code == 202
        assert r2.status_code == 202

        # 3rd concurrent run must be rejected with 429
        r3 = client.post(
            "/visits",
            files=[
                ("checklist", ("cl.json", cl_bytes, "application/json")),
                ("transcript", ("t3.json", tx_bytes, "application/json")),
            ],
        )
        assert r3.status_code == 429
    finally:
        release.set()

    # Wait for the 2 runs to finish and release slots
    for vid in (r1.json()["visitId"], r2.json()["visitId"]):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            poll = client.get(f"/visits/{vid}")
            if poll.status_code == 200:
                break
            time.sleep(0.05)
        assert poll.status_code == 200

    # Slot must be available immediately after GET /visits/{id} returns 200
    monkeypatch.setattr(server_main, "extract_transcript_facts", lambda tx, tpl, **kw: [])
    r4 = client.post(
        "/visits",
        files=[
            ("checklist", ("cl.json", cl_bytes, "application/json")),
            ("transcript", ("t4.json", tx_bytes, "application/json")),
        ],
    )
    assert r4.status_code == 202

    # Poll r4 to 200 so _PIPELINE_EXECUTOR finishes before monkeypatch teardown
    deadline = time.monotonic() + 5.0
    r4_poll = None
    while time.monotonic() < deadline:
        r4_poll = client.get(f"/visits/{r4.json()['visitId']}")
        if r4_poll.status_code == 200:
            break
        time.sleep(0.05)
    assert r4_poll is not None and r4_poll.status_code == 200


def test_in_memory_visits_capped_at_50(monkeypatch) -> None:
    monkeypatch.setattr(server_main, "MAX_VISITS_IN_MEMORY", 50)
    # This test is about the memory cap, so the per-minute visit limit is lifted here.
    monkeypatch.setattr(security.LIMITER, "allow", lambda *args, **kwargs: True)
    with server_main.VISITS_LOCK:
        saved = dict(server_main.VISITS)
        server_main.VISITS.clear()

    try:
        cl = _mini_checklist()
        created_ids = []
        for _ in range(55):
            res = client.post("/visits", json={"checklist": cl})
            assert res.status_code == 200
            created_ids.append(res.json()["visitId"])

        with server_main.VISITS_LOCK:
            assert len(server_main.VISITS) == 50
            # Oldest 5 were evicted, newest 50 remain
            assert created_ids[0] not in server_main.VISITS
            assert created_ids[-1] in server_main.VISITS
    finally:
        with server_main.VISITS_LOCK:
            server_main.VISITS.clear()
            server_main.VISITS.update(saved)


def test_pipeline_failure_hides_raw_exception_from_client_and_logs_details(
    monkeypatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    failure_detail = "pipeline-failure-detail-98765"
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")

    def boom(transcript: Any, template: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError(failure_detail)

    monkeypatch.setattr(server_main, "extract_transcript_facts", boom)
    cl_bytes = json.dumps(_mini_checklist()).encode("utf-8")
    tx_bytes = json.dumps({"segments": [{"timeSeconds": 0.0, "speaker": "A", "text": "boom"}]}).encode("utf-8")

    with caplog.at_level(logging.ERROR):
        post_res = client.post(
            "/visits",
            files=[
                ("checklist", ("cl.json", cl_bytes, "application/json")),
                ("transcript", ("tx.json", tx_bytes, "application/json")),
            ],
        )
        assert post_res.status_code == 202
        visit_id = post_res.json()["visitId"]

        deadline = time.monotonic() + 5.0
        fail_res = None
        while time.monotonic() < deadline:
            res = client.get(f"/visits/{visit_id}")
            if res.status_code != 202:
                fail_res = res
                break
            time.sleep(0.05)

    assert fail_res is not None
    assert fail_res.status_code == 500
    assert failure_detail not in fail_res.text
    assert "failed" in fail_res.json()["detail"].lower()
    # Full detail went to the server log
    assert failure_detail in caplog.text


def test_sample_visit_records_analytics_only_once_per_process(monkeypatch, tmp_path: Path) -> None:
    demo_dir = tmp_path / "reonic"
    demo_dir.mkdir(parents=True)
    cl_path = demo_dir / "checklist.json"
    cl_path.write_text(json.dumps(_mini_checklist()), encoding="utf-8")
    demo_path = demo_dir / "demo_visit.json"
    demo_path.write_text(
        json.dumps({"visitId": "sample", "checklist": "checklist.json", "photos": []}),
        encoding="utf-8",
    )

    recorded: list[str] = []

    def fake_record(result: dict[str, Any]) -> dict[str, Any]:
        recorded.append(str(result.get("visitId")))
        return {"backend": "fallback", "rows": 1}

    monkeypatch.setattr(server_main, "REONIC_DIR", demo_dir)
    monkeypatch.setattr(server_main, "DEMO_VISIT_PATH", demo_path)
    monkeypatch.setattr(server_main, "IMAGES_DIR", demo_dir / "images")
    monkeypatch.setattr(server_main, "_SAMPLE_RECORDED", False)
    monkeypatch.setattr(server_main, "record_visit", fake_record)

    for _ in range(10):
        res = client.get("/visits/sample")
        assert res.status_code == 200
        assert res.json()["visitId"] == "sample"

    assert recorded == ["sample"]


def test_multipart_content_length_rejected_before_body_read(monkeypatch) -> None:
    from starlette.requests import Request

    form_called = False

    async def fail_if_form_called(self, *args, **kwargs):
        nonlocal form_called
        form_called = True
        raise AssertionError("request.form() must not be called when Content-Length check fails")

    monkeypatch.setattr(Request, "form", fail_if_form_called)

    over_200mb = str(server_main.MAX_MULTIPART_BYTES + 1)
    mp_headers = {
        "Content-Type": "multipart/form-data; boundary=---testboundary",
        "Content-Length": over_200mb,
    }

    # 1. POST /visits with Content-Length > 200 MB -> 413 before body is read
    r_visits = client.post("/visits", headers=mp_headers)
    assert r_visits.status_code == 413
    assert not form_called

    # 2. POST /visits/{id}/photos with Content-Length > 200 MB -> 413 before body is read
    r_photos = client.post("/visits/any-id/photos", headers=mp_headers)
    assert r_photos.status_code == 413
    assert not form_called

    # 3. POST /voice/transcribe with Content-Length > 200 MB -> 413 before body is read
    r_voice = client.post("/voice/transcribe", headers=mp_headers)
    assert r_voice.status_code == 413
    assert not form_called

    # 4. Missing Content-Length (streaming/chunked upload without Content-Length) -> 411 before body is read
    def empty_stream():
        yield b""

    for path in ("/visits", "/visits/any-id/photos", "/voice/transcribe"):
        r_missing = client.post(
            path,
            content=empty_stream(),
            headers={"Content-Type": "multipart/form-data; boundary=---testboundary"},
        )
        assert r_missing.status_code == 411, f"Expected 411 for missing Content-Length on {path}, got {r_missing.status_code}"
        assert not form_called


def test_load_json_404_hides_filename_from_client_and_logs_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing_file = tmp_path / "secret-demo-checklist.json"
    with caplog.at_level(logging.ERROR):
        with pytest.raises(server_main.HTTPException) as exc_info:
            server_main._load_json(missing_file, "place data pack in data/reonic/.")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Demo data is missing on this server; see the README."
    assert missing_file.name not in str(exc_info.value.detail)
    assert missing_file.name in caplog.text


def test_add_visit_photos_offloads_triage_to_threadpool(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")
    threadpool_calls: list[Any] = []
    real_run_in_threadpool = server_main.run_in_threadpool

    async def spy_threadpool(func, *args, **kwargs):
        threadpool_calls.append(func)
        return await real_run_in_threadpool(func, *args, **kwargs)

    def fake_triage(paths, tpl, **kw):
        return [{"file": paths[0].name, "shows": "Roof", "quality": "ok", "slots": []}]

    monkeypatch.setattr(server_main, "run_in_threadpool", spy_threadpool)
    monkeypatch.setattr(server_main, "triage_photos", fake_triage)

    empty = client.post("/visits", json={"checklist": _mini_checklist()})
    assert empty.status_code == 200
    visit_id = empty.json()["visitId"]

    res = client.post(
        f"/visits/{visit_id}/photos",
        files=[("photos", ("roof.jpeg", _jpeg_bytes(64), "image/jpeg"))],
    )
    assert res.status_code == 200
    assert threadpool_calls == [fake_triage]
