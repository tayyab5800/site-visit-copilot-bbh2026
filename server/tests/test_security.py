from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server import security
from server.main import app
from server.pipeline.concepts import _sanitize_cached_map
from server.pipeline.transcript import _revalidate_cached_facts
from server.store import _clickhouse_endpoint

TOKEN = "t" * 40
UNKNOWN_VISIT = "00000000-0000-4000-8000-000000000000"
client = TestClient(app)


@pytest.fixture
def real_auth(monkeypatch):
    app.dependency_overrides.pop(security.require_api_token, None)
    monkeypatch.setenv(security.TOKEN_ENV, TOKEN)
    monkeypatch.setattr(security, "_TOKEN", None)


def _fake_visit(visit_id: str, **fields) -> None:
    with server_main.VISITS_LOCK:
        server_main.VISITS[visit_id] = {"visit_id": visit_id, "state": "done", **fields}


def _drop_visit(visit_id: str) -> None:
    with server_main.VISITS_LOCK:
        server_main.VISITS.pop(visit_id, None)


def test_requests_without_a_valid_token_get_401(real_auth) -> None:
    res = client.get(f"/visits/{UNKNOWN_VISIT}")
    assert res.status_code == 401
    assert res.headers.get("www-authenticate") == "Bearer"
    wrong = client.get(f"/visits/{UNKNOWN_VISIT}", headers={"Authorization": "Bearer " + "x" * 40})
    assert wrong.status_code == 401


def test_valid_token_passes_and_health_stays_public(real_auth) -> None:
    ok = client.get(f"/visits/{UNKNOWN_VISIT}", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 404
    assert client.get("/health").status_code == 200


def test_short_token_fails_closed_with_503(monkeypatch) -> None:
    app.dependency_overrides.pop(security.require_api_token, None)
    monkeypatch.setenv(security.TOKEN_ENV, "short")
    monkeypatch.setattr(security, "_TOKEN", None)
    res = client.get(f"/visits/{UNKNOWN_VISIT}", headers={"Authorization": "Bearer short"})
    assert res.status_code == 503


def test_generated_token_file_is_owner_only(monkeypatch, tmp_path: Path) -> None:
    token_file = tmp_path / ".secrets" / "api_token"
    monkeypatch.delenv(security.TOKEN_ENV, raising=False)
    monkeypatch.setattr(security, "_env_file_value", lambda key: "")
    monkeypatch.setattr(security, "TOKEN_FILE", token_file)
    monkeypatch.setattr(security, "_TOKEN", None)
    assert len(security.api_token()) >= security.MIN_TOKEN_CHARS
    assert token_file.stat().st_mode & 0o777 == 0o600


def test_burst_of_new_visits_gets_429() -> None:
    statuses = [
        client.post("/visits", content=b"x", headers={"content-type": "text/plain"}).status_code
        for _ in range(11)
    ]
    assert 429 not in statuses[:10]
    assert statuses[10] == 429


def test_photo_route_serves_only_registered_photos(monkeypatch, tmp_path: Path) -> None:
    uploads = tmp_path / "uploads"
    monkeypatch.setattr(server_main, "UPLOADS_DIR", uploads)
    visit_id = "11111111-1111-4111-8111-111111111111"
    visit_dir = uploads / visit_id
    visit_dir.mkdir(parents=True)
    photo = visit_dir / "roof.jpeg"
    photo.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64)
    (visit_dir / "transcript.json").write_text("{}", encoding="utf-8")
    _fake_visit(visit_id, photo_paths=[photo])
    try:
        ok = client.get(f"/visits/{visit_id}/photos/roof.jpeg")
        assert ok.status_code == 200
        assert ok.headers["content-type"] == "image/jpeg"
        assert ok.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in ok.headers["content-security-policy"]
        assert client.get(f"/visits/{visit_id}/photos/transcript.json").status_code == 404
    finally:
        _drop_visit(visit_id)


def test_evicted_visit_loses_its_upload_folder(monkeypatch, tmp_path: Path) -> None:
    uploads = tmp_path / "uploads"
    monkeypatch.setattr(server_main, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(server_main, "MAX_VISITS_IN_MEMORY", 1)
    old_id = "22222222-2222-4222-8222-222222222222"
    new_id = "33333333-3333-4333-8333-333333333333"
    (uploads / old_id).mkdir(parents=True)
    with server_main.VISITS_LOCK:
        saved = dict(server_main.VISITS)
        server_main.VISITS.clear()
        server_main._store_visit_locked(old_id, {"state": "done"})
        server_main._store_visit_locked(new_id, {"state": "done"})
    try:
        assert old_id not in server_main.VISITS
        assert not (uploads / old_id).exists()
    finally:
        with server_main.VISITS_LOCK:
            server_main.VISITS.clear()
            server_main.VISITS.update(saved)


def test_second_voice_note_while_busy_gets_429() -> None:
    wav = b"RIFF" + (100).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 92
    assert server_main._VOICE_SLOT.acquire(blocking=False)
    try:
        res = client.post("/voice/transcribe", files={"audio": ("note.wav", wav, "audio/wav")})
        assert res.status_code == 429
    finally:
        server_main._VOICE_SLOT.release()


def test_sms_sends_are_capped_per_hour(monkeypatch) -> None:
    visit_id = "44444444-4444-4444-8444-444444444444"
    monkeypatch.setattr(server_main, "send_vonage_sms", lambda message: {"messageId": "m-1", "status": "sent"})
    _fake_visit(visit_id, result={"visitId": visit_id, "checklist": {"blocks": []}, "photos": [], "flags": []})
    try:
        codes = [
            client.post(f"/visits/{visit_id}/ask", json={"action": "send", "message": "Hello"}).status_code
            for _ in range(server_main.SMS_PER_HOUR + 1)
        ]
        assert codes[:-1] == [200] * server_main.SMS_PER_HOUR
        assert codes[-1] == 429
    finally:
        _drop_visit(visit_id)


def test_validation_errors_do_not_echo_input() -> None:
    res = client.patch("/visits/x/items/y", content=b"not json", headers={"content-type": "application/json"})
    assert res.status_code == 422
    assert res.json() == {"detail": "Invalid request."}


def test_confined_path_blocks_escapes_and_symlinks(tmp_path: Path) -> None:
    base = tmp_path / "data"
    (base / "ok").mkdir(parents=True)
    assert security.confined_path(base, "ok/file.json") == (base / "ok" / "file.json").resolve()
    with pytest.raises(ValueError):
        security.confined_path(base, "../outside.json")
    (base / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        security.confined_path(base, "link/file.json")


def test_clickhouse_only_reaches_local_or_cloud_hosts() -> None:
    assert _clickhouse_endpoint("http://127.0.0.1:8123") == ("http", "127.0.0.1", 8123)
    assert _clickhouse_endpoint("https://abc.eu-central-1.aws.clickhouse.cloud:8443")[2] == 8443
    for bad in ("http://169.254.169.254/latest", "file:///etc/passwd", "http://abc.clickhouse.cloud:8123"):
        with pytest.raises(OSError):
            _clickhouse_endpoint(bad)


def test_cached_facts_need_verbatim_quotes_and_known_items() -> None:
    segments = [{"index": 0, "timeSeconds": 1.0, "speaker": "A", "text": "The meter cabinet is old."}]
    good = {
        "item_id": None,
        "proposed_part_ids": [],
        "evidence": [{"kind": "transcript", "segment": 0, "time": 1.0, "quote": "meter cabinet is old"}],
    }
    fake = {**good, "evidence": [{"kind": "transcript", "segment": 0, "time": 1.0, "quote": "no asbestos at all"}]}
    unknown_item = {**good, "item_id": "not-in-this-checklist"}
    assert _revalidate_cached_facts([good, fake, unknown_item], segments, []) == [good]


def test_cached_concept_map_keeps_only_known_ids() -> None:
    checklist = {"blocks": [{"segments": [{"items": [{"id": "item-1", "parts": [{"id": "part-1"}]}]}]}]}
    cached = {"heritage": {"item_ids": ["item-1", "evil"], "yes_part_ids": ["part-1", "x"]}}
    assert _sanitize_cached_map(cached, checklist) == {
        "heritage": {"item_ids": ["item-1"], "yes_part_ids": ["part-1"]}
    }


@pytest.mark.skipif(not server_main.DEMO_VISIT_PATH.is_file(), reason="data/reonic/ demo visit not present")
def test_signatures_wait_for_a_person() -> None:
    result = client.get("/visits/sample").json()
    signatures = [
        item
        for block in result["checklist"]["blocks"]
        for seg in block["segments"]
        for item in seg["items"]
        if item["type"] == "Signature"
    ]
    assert signatures
    assert all(item["result"]["status"] == "needs_human" for item in signatures)
