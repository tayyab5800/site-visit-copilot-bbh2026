import base64
import io
import json
import logging
import time
import wave
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as server_main
import server.pipeline.voice as voice_mod
from server.main import app

client = TestClient(app)


def _make_wav_24k(duration_s: float = 0.2) -> bytes:
    buf = io.BytesIO()
    nframes = int(24000 * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x01\x00" * nframes)
    return buf.getvalue()


class _FakeGradiumWS:
    """Minimal async WebSocket double implementing Gradium's STT wire protocol."""

    def __init__(self, events: list[dict[str, Any]], capture: dict[str, Any]):
        self._events = list(events)
        self._capture = capture
        self.sent: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))
        self._capture["sent"] = self.sent

    async def recv(self) -> str:
        return json.dumps(self._events.pop(0))

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._events:
            raise StopAsyncIteration
        return json.dumps(self._events.pop(0))


def test_decode_audio_to_pcm24k_fast_wav_path():
    wav_bytes = _make_wav_24k(0.25)
    pcm, duration = voice_mod.decode_audio_to_pcm24k(wav_bytes)
    assert len(pcm) == 24000 // 4 * 2
    assert duration == pytest.approx(0.25, abs=0.01)

    with pytest.raises(ValueError):
        voice_mod.decode_audio_to_pcm24k(b"")


def test_group_words_to_segments_splits_on_punctuation_and_pauses():
    words = [
        {"text": "Old", "start_s": 0.0, "stop_s": 0.2},
        {"text": "meter", "start_s": 0.25, "stop_s": 0.5},
        {"text": "cabinet.", "start_s": 0.55, "stop_s": 0.9},
        {"text": "Frankfurt", "start_s": 1.1, "stop_s": 1.4},
        {"text": "pan", "start_s": 1.45, "stop_s": 1.6},
        {"text": "tiles", "start_s": 1.65, "stop_s": 1.9},
        {"text": "Garage", "start_s": 2.8, "stop_s": 3.1},
        {"text": "has", "start_s": 3.15, "stop_s": 3.3},
        {"text": "asbestos", "start_s": 3.35, "stop_s": 3.8},
    ]
    segs = voice_mod.group_words_to_segments(words)
    assert len(segs) == 3
    assert segs[0] == {"timeSeconds": 0.0, "speaker": voice_mod.DEFAULT_SPEAKER, "text": "Old meter cabinet."}
    assert segs[1] == {"timeSeconds": 1.1, "speaker": voice_mod.DEFAULT_SPEAKER, "text": "Frankfurt pan tiles"}
    assert segs[2] == {"timeSeconds": 2.8, "speaker": voice_mod.DEFAULT_SPEAKER, "text": "Garage has asbestos"}


def test_transcribe_audio_bytes_streams_caches_and_hides_api_key(monkeypatch, tmp_path: Path, caplog):
    secret_key = "gd_test_secret_key_never_log"
    monkeypatch.setattr(voice_mod, "_load_dotenv_if_needed", lambda: None)
    monkeypatch.setenv("GRADIUM_API_KEY", secret_key)

    capture: dict[str, Any] = {"calls": 0}

    def fake_connect(url, additional_headers=None, **kwargs):
        capture["calls"] += 1
        capture["url"] = url
        capture["headers"] = additional_headers or {}
        events = [
            {"type": "ready", "model_name": "test-asr", "sample_rate": 24000, "frame_size": 1920},
            {"type": "text", "text": "Meter", "start_s": 0.0},
            {"type": "end_text", "stop_s": 0.3},
            {"type": "text", "text": "cabinet", "start_s": 0.32},
            {"type": "end_text", "stop_s": 0.65},
            {"type": "text", "text": "is", "start_s": 0.68},
            {"type": "end_text", "stop_s": 0.8},
            {"type": "text", "text": "old.", "start_s": 0.82},
            {"type": "end_text", "stop_s": 1.1},
            {"type": "step", "total_duration_s": 1.2, "vad": [{"horizon_s": 1.0, "inactivity_prob": 0.9}]},
            {"type": "text", "text": "Needs", "start_s": 1.4},
            {"type": "end_text", "stop_s": 1.7},
            {"type": "text", "text": "replacement.", "start_s": 1.72},
            {"type": "end_text", "stop_s": 2.2},
            {"type": "end_of_stream"},
        ]
        return _FakeGradiumWS(events, capture)

    monkeypatch.setattr(voice_mod.websockets, "connect", fake_connect)

    wav_bytes = _make_wav_24k(0.2)
    with caplog.at_level(logging.INFO):
        first = voice_mod.transcribe_audio_bytes(
            wav_bytes,
            filename="site_note.wav",
            language="en,de",
            cache_dir=tmp_path,
        )
        second = voice_mod.transcribe_audio_bytes(
            wav_bytes,
            filename="renamed_note.wav",
            language="en,de",
            cache_dir=tmp_path,
        )

    assert capture["calls"] == 1
    assert capture["headers"] == {"x-api-key": secret_key}
    assert capture["sent"][0]["type"] == "setup"
    assert capture["sent"][0]["json_config"] == {"language": "en,de"}
    assert capture["sent"][-1] == {"type": "end_of_stream"}

    assert first["meetingName"] == "site_note"
    assert first["source"] == "gradium_stt"
    assert len(first["segments"]) == 2
    assert first["segments"][0]["text"] == "Meter cabinet is old."
    assert first["segments"][1]["text"] == "Needs replacement."
    assert second["meetingName"] == "renamed_note"
    assert second["segments"] == first["segments"]
    assert secret_key not in caplog.text
    assert secret_key not in json.dumps(first)


def test_voice_transcribe_endpoint_and_visit_audio_upload(monkeypatch, tmp_path: Path):
    fake_transcript = {
        "meetingName": "memo",
        "source": "gradium_stt",
        "model": "test-asr",
        "language": "en,de",
        "durationSeconds": 0.2,
        "segments": [
            {
                "timeSeconds": 0.0,
                "speaker": voice_mod.DEFAULT_SPEAKER,
                "text": "The meter cabinet is old and needs replacement.",
            }
        ],
    }

    async def fake_transcribe_async(audio_bytes, *, filename=None, language="en,de", use_cache=True, **kwargs):
        assert len(audio_bytes) > 0
        return dict(fake_transcript)

    monkeypatch.setattr(server_main, "transcribe_audio_bytes_async", fake_transcribe_async)
    monkeypatch.setattr(server_main, "transcribe_audio_file", lambda path, **kwargs: dict(fake_transcript))
    monkeypatch.setattr(server_main, "UPLOADS_DIR", tmp_path / "uploads")

    wav_bytes = _make_wav_24k(0.2)

    # 1. Direct upload to POST /voice/transcribe
    res = client.post("/voice/transcribe", files={"audio": ("memo.wav", wav_bytes, "audio/wav")})
    assert res.status_code == 200
    body = res.json()
    assert body["source"] == "gradium_stt"
    assert len(body["segments"]) == 1
    assert "meter cabinet" in body["segments"][0]["text"].lower()

    # Empty audio rejected with 400
    bad = client.post("/voice/transcribe", files={"audio": ("empty.wav", b"", "audio/wav")})
    assert bad.status_code == 400

    # 2. Audio upload via POST /visits feeds transcribed segments into extract_transcript_facts
    seen_transcript: dict[str, Any] = {}

    def fake_extract(transcript, template, use_cache=True):
        seen_transcript["transcript"] = transcript
        return [
            {
                "item_id": "i-cab-replace",
                "item_type": "Radio",
                "proposed_part_ids": ["p-yes"],
                "proposed_text": None,
                "fact": "Meter cabinet is old and needs replacement.",
                "speaker_role": "consultant",
                "confidence": 0.9,
                "evidence": [
                    {
                        "kind": "transcript",
                        "segment": 0,
                        "time": 0.0,
                        "quote": "The meter cabinet is old and needs replacement.",
                    }
                ],
                "note": "",
            }
        ]

    monkeypatch.setattr(server_main, "extract_transcript_facts", fake_extract)

    checklist = {
        "type": "PV",
        "blocks": [
            {
                "name": "PV",
                "segments": [
                    {
                        "name": "Meter cabinet",
                        "items": [
                            {
                                "id": "i-cab-replace",
                                "type": "Radio",
                                "title": "Meter cabinet replacement",
                                "required": True,
                                "parts": [
                                    {"id": "p-yes", "text": "Yes"},
                                    {"id": "p-no", "text": "No"},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }

    post_res = client.post(
        "/visits",
        files={
            "audio": ("memo.wav", wav_bytes, "audio/wav"),
            "checklist": ("checklist.json", json.dumps(checklist).encode("utf-8"), "application/json"),
        },
    )
    assert post_res.status_code == 202
    visit_id = post_res.json()["visitId"]

    deadline = time.monotonic() + 5.0
    final_data = None
    while time.monotonic() < deadline:
        poll = client.get(f"/visits/{visit_id}")
        if poll.status_code == 200:
            final_data = poll.json()
            break
        time.sleep(0.05)

    assert final_data is not None
    assert seen_transcript["transcript"]["segments"] == fake_transcript["segments"]
    item = final_data["checklist"]["blocks"][0]["segments"][0]["items"][0]
    assert item["result"]["status"] == "filled"
    assert item["result"]["value"] == "p-yes"
    assert any(f["level"] == "risk" and "meter cabinet" in f["text"].lower() for f in final_data["flags"])


def test_synthesize_speech_bytes_streams_wav_and_hides_api_key(monkeypatch, tmp_path: Path, caplog):
    test_marker = "test-gradium-token-never-logged"
    monkeypatch.setattr(voice_mod, "_load_dotenv_if_needed", lambda: None)
    monkeypatch.setenv("GRADIUM_API_KEY", test_marker)
    monkeypatch.delenv("GRADIUM_TTS_URL", raising=False)

    # 0.5 s of 16-bit mono PCM at 48 kHz = 48000 bytes split across 2 audio frames
    half_sec_pcm = b"\x02\x00" * 24000
    chunk_a = base64.b64encode(half_sec_pcm[:24000]).decode("ascii")
    chunk_b = base64.b64encode(half_sec_pcm[24000:]).decode("ascii")

    capture: dict[str, Any] = {"calls": 0}

    def fake_connect(url, additional_headers=None, **kwargs):
        capture["calls"] += 1
        capture["url"] = url
        capture["headers"] = additional_headers or {}
        events = [
            {"type": "ready", "model_name": "test-tts", "sample_rate": 48000, "frame_size": 3840},
            {"type": "audio", "audio": chunk_a},
            {"type": "audio", "audio": chunk_b},
            {"type": "end_of_stream"},
        ]
        return _FakeGradiumWS(events, capture)

    monkeypatch.setattr(voice_mod.websockets, "connect", fake_connect)

    with pytest.raises(ValueError):
        voice_mod.synthesize_speech_bytes("   ")

    with caplog.at_level(logging.INFO):
        duration_s = voice_mod.synthesize_speech_to_file(
            "Installer voice note: cellar passage is 74 cm wide and meter serial is 1EMH001234.",
            tmp_path,
            "notes/en_note.wav",
            language="en-us",
        )

    assert capture["calls"] == 1
    assert capture["url"] == voice_mod.DEFAULT_GRADIUM_TTS_URL
    assert capture["headers"] == {"x-api-key": test_marker}
    assert capture["sent"][0] == {
        "type": "setup",
        "model_name": "default",
        "voice_id": voice_mod.TTS_VOICES["en-us"][0],
        "output_format": "pcm",
    }
    assert capture["sent"][1]["type"] == "text"
    assert "74 cm" in capture["sent"][1]["text"]
    assert capture["sent"][2] == {"type": "end_of_stream"}

    assert duration_s == pytest.approx(0.5, abs=0.01)
    saved = tmp_path / "notes" / "en_note.wav"
    assert saved.is_file()
    with wave.open(io.BytesIO(saved.read_bytes()), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 48000
        assert wf.getnframes() == 24000

    assert test_marker not in caplog.text

    # Reject non-gradium TTS URL overrides (SSRF protection)
    monkeypatch.setenv("GRADIUM_TTS_URL", "wss://example.com/tts")
    with pytest.raises(voice_mod.GradiumConfigError):
        voice_mod.synthesize_speech_bytes("hello")
