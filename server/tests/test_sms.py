import io
import json
import logging
from typing import Any

from fastapi.testclient import TestClient

import server.main as server_main
import server.sms as sms_mod
from server.main import app

client = TestClient(app)


def _sample_visit_with_missing() -> dict[str, Any]:
    return {
        "visitId": "visit-sms-test",
        "checklist": {
            "type": "PV",
            "blocks": [
                {
                    "name": "PV",
                    "segments": [
                        {
                            "name": "Meter cabinet",
                            "items": [
                                {
                                    "id": "i-meter-num",
                                    "type": "Freetext",
                                    "title": "Meter cabinet number",
                                    "required": True,
                                    "result": {
                                        "value": None,
                                        "status": "missing",
                                        "confidence": 0.0,
                                        "evidence": [],
                                    },
                                },
                                {
                                    "id": "i-offer",
                                    "type": "Radio",
                                    "title": "Competing offer received?",
                                    "required": True,
                                    "parts": [
                                        {"id": "p-yes", "text": "Yes"},
                                        {"id": "p-no", "text": "No"},
                                    ],
                                    "result": {
                                        "value": None,
                                        "status": "missing",
                                        "confidence": 0.0,
                                        "evidence": [],
                                    },
                                },
                                {
                                    "id": "i-photos",
                                    "type": "Image",
                                    "title": "Meter photos",
                                    "parts": [
                                        {"id": "slot-180", "title": "Meter 1.8.0", "required": True},
                                        {"id": "slot-house", "title": "House view", "required": True},
                                    ],
                                    "result": {
                                        "value": {"slot-180": ["img1.jpeg"], "slot-house": []},
                                        "status": "filled",
                                        "confidence": 0.9,
                                        "evidence": [],
                                    },
                                },
                            ],
                        }
                    ],
                }
            ],
        },
        "photos": [
            {"file": "img1.jpeg", "shows": "Meter with glare", "quality": "glare", "slots": ["slot-180"]},
        ],
        "flags": [
            {
                "level": "missing",
                "text": "Unusable photo quality detected (glare): retake required.",
                "itemIds": ["i-photos"],
                "evidence": [{"kind": "photo", "file": "img1.jpeg"}],
            },
            {
                "level": "missing",
                "text": "Missing required checklist answers: Meter cabinet number, Competing offer received?.",
                "itemIds": ["i-meter-num", "i-offer"],
                "evidence": [],
            },
            {
                "level": "missing",
                "text": "Missing required site-visit photos: House view.",
                "itemIds": ["i-photos"],
                "evidence": [],
            },
        ],
    }


def test_draft_homeowner_sms_is_concise_and_lists_missing_items(monkeypatch):
    monkeypatch.setattr(sms_mod, "_load_dotenv_if_needed", lambda: None)
    monkeypatch.setenv("VONAGE_API_KEY", "test-key")
    monkeypatch.setenv("VONAGE_API_SECRET", "test-secret")
    monkeypatch.setenv("VONAGE_TO_NUMBER", "+49 170 0000001")
    monkeypatch.setenv("VONAGE_FROM", "SiteVisit")

    draft = sms_mod.draft_homeowner_sms(_sample_visit_with_missing())

    assert draft["status"] == "draft"
    assert draft["configured"] is True
    assert draft["from"] == "SiteVisit"
    assert draft["charCount"] == len(draft["message"])
    assert draft["charCount"] <= 120
    assert "Meter cabinet number" in draft["missingItems"]
    assert "Competing offer received" in draft["missingItems"]
    assert "clear Meter 1.8.0 photo" in draft["missingItems"]
    assert "House view photo" in draft["missingItems"]
    assert "0000001" not in json.dumps(draft)


def test_ask_homeowner_draft_and_send_masks_phone_from_response_and_logs(monkeypatch, caplog):
    secret_phone = "491709998877"
    monkeypatch.setattr(sms_mod, "_load_dotenv_if_needed", lambda: None)
    monkeypatch.setenv("VONAGE_API_KEY", "vonage-key-test")
    monkeypatch.setenv("VONAGE_API_SECRET", "vonage-secret-test")
    monkeypatch.setenv("VONAGE_TO_NUMBER", f"+{secret_phone}")
    monkeypatch.setenv("VONAGE_FROM", "SiteVisit")

    captured: dict[str, Any] = {}

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=10.0):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        body = json.dumps(
            {
                "message-count": "1",
                "messages": [
                    {
                        "to": secret_phone,
                        "message-id": "msg-test-12345",
                        "status": "0",
                        "remaining-balance": "1.90",
                    }
                ],
            }
        ).encode("utf-8")
        return _FakeResp(body)

    monkeypatch.setattr(sms_mod.urllib.request, "urlopen", fake_urlopen)

    visit = _sample_visit_with_missing()
    visit_id = visit["visitId"]
    with server_main.VISITS_LOCK:
        server_main.VISITS[visit_id] = {
            "visit_id": visit_id,
            "state": "done",
            "template": visit["checklist"],
            "photo_paths": [],
            "transcript": None,
            "photo_results": visit["photos"],
            "transcript_facts": [],
            "overrides": {},
            "result": visit,
            "error": None,
            "upload_dir": None,
        }

    try:
        with caplog.at_level(logging.INFO):
            draft_res = client.post(f"/visits/{visit_id}/ask", json={"action": "draft"})
            assert draft_res.status_code == 200
            draft_data = draft_res.json()
            assert draft_data["status"] == "draft"
            assert draft_data["charCount"] <= 120

            approve_res = client.post(
                f"/visits/{visit_id}/ask",
                json={"action": "approve", "message": draft_data["message"]},
            )
            assert approve_res.status_code == 200
            send_res = client.post(
                f"/visits/{visit_id}/ask",
                json={"action": "send", "approvalId": approve_res.json()["approvalId"]},
            )
            assert send_res.status_code == 200
            sent_data = send_res.json()
    finally:
        with server_main.VISITS_LOCK:
            server_main.VISITS.pop(visit_id, None)

    assert sent_data["status"] == "sent"
    assert sent_data["provider"] == "vonage"
    assert sent_data["messageId"] == "msg-test-12345"
    assert sent_data["from"] == "SiteVisit"
    assert captured["url"] == sms_mod.VONAGE_SMS_URL
    assert captured["payload"]["to"] == secret_phone
    assert captured["payload"]["from"] == "SiteVisit"
    assert captured["payload"]["api_key"] == "vonage-key-test"
    assert captured["payload"]["api_secret"] == "vonage-secret-test"
    assert captured["payload"]["text"] == draft_data["message"]

    # Zero phone numbers or secrets in API responses or logs.
    assert secret_phone not in json.dumps(draft_data)
    assert secret_phone not in json.dumps(sent_data)
    assert "vonage-secret-test" not in json.dumps(sent_data)
    assert secret_phone not in caplog.text
    assert "vonage-secret-test" not in caplog.text


def test_ask_homeowner_error_paths(monkeypatch):
    monkeypatch.setattr(sms_mod, "_load_dotenv_if_needed", lambda: None)
    monkeypatch.delenv("VONAGE_API_KEY", raising=False)
    monkeypatch.delenv("VONAGE_API_SECRET", raising=False)
    monkeypatch.delenv("VONAGE_TO_NUMBER", raising=False)

    visit = _sample_visit_with_missing()
    visit_id = "visit-sms-errors"
    visit["visitId"] = visit_id
    with server_main.VISITS_LOCK:
        server_main.VISITS[visit_id] = {
            "visit_id": visit_id,
            "state": "done",
            "template": visit["checklist"],
            "photo_paths": [],
            "transcript": None,
            "photo_results": visit["photos"],
            "transcript_facts": [],
            "overrides": {},
            "result": visit,
            "error": None,
            "upload_dir": None,
        }

    try:
        def approve(message: str) -> str:
            res = client.post(f"/visits/{visit_id}/ask", json={"action": "approve", "message": message})
            assert res.status_code == 200
            return res.json()["approvalId"]

        # Empty message can't even be approved, so it never reaches Vonage
        empty_res = client.post(f"/visits/{visit_id}/ask", json={"action": "approve", "message": "   "})
        assert empty_res.status_code == 400

        # Missing Vonage env vars -> 400 with generic client message (no env key names leaked)
        cfg_res = client.post(f"/visits/{visit_id}/ask", json={"action": "send", "approvalId": approve("Hello")})
        assert cfg_res.status_code == 400
        assert "not configured" in cfg_res.json()["detail"].lower()
        assert "VONAGE_API_KEY" not in cfg_res.json()["detail"]

        # Non-zero Vonage status -> 502 with generic client message (no raw upstream error leaked)
        monkeypatch.setenv("VONAGE_API_KEY", "k")
        monkeypatch.setenv("VONAGE_API_SECRET", "s")
        monkeypatch.setenv("VONAGE_TO_NUMBER", "491700000001")

        class _ErrResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_reject(req, timeout=10.0):
            return _ErrResp(
                json.dumps(
                    {"message-count": "1", "messages": [{"status": "29", "error-text": "Non White-listed Destination"}]}
                ).encode("utf-8")
            )

        monkeypatch.setattr(sms_mod.urllib.request, "urlopen", fake_reject)
        rej_res = client.post(f"/visits/{visit_id}/ask", json={"action": "send", "approvalId": approve("Hello")})
        assert rej_res.status_code == 502
        assert "delivery failed" in rej_res.json()["detail"].lower()
        assert "Non White-listed Destination" not in rej_res.json()["detail"]
    finally:
        with server_main.VISITS_LOCK:
            server_main.VISITS.pop(visit_id, None)
