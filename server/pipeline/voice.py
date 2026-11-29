import argparse
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

from urllib.parse import urlparse

import websockets

from server.pipeline.photos import REPO_ROOT, _load_dotenv_if_needed
from server.security import write_file_under

logger = logging.getLogger("pipeline.voice")

DEFAULT_GRADIUM_STT_URL = "wss://eu.api.gradium.ai/api/speech/asr"
DEFAULT_GRADIUM_TTS_URL = "wss://eu.api.gradium.ai/api/speech/tts"
TTS_SAMPLE_RATE_DEFAULT = 48000
TTS_VOICES: dict[str, tuple[str, ...]] = {
    # Verified Gradium catalog voices (American English + German adult voices).
    "en-us": ("POBHtemksfWQbng0", "_6Aslh2DxfmnRLmP"),  # Garrett, Russell
    "de": ("Kf5m22mROozoMWj3", "3ZKKapPOvuWFcw9f"),  # Mats, Anton
}
TARGET_SAMPLE_RATE = 24000
TARGET_SAMPLE_WIDTH = 2
TARGET_CHANNELS = 1
DEFAULT_FRAME_SAMPLES = 1920
DEFAULT_LANGUAGE = "en,de"
DEFAULT_SPEAKER = "Consultant (voice note)"
DEFAULT_CACHE_DIR = REPO_ROOT / "data" / ".cache" / "voice"
CACHE_VERSION = "v1"

_NO_SPACE_BEFORE_RE = re.compile(r"^[,.;:!?)\]}]+$")
_TERMINAL_PUNCT_RE = re.compile(r"[.!?][\"')\]]*$")


class GradiumConfigError(RuntimeError):
    """Raised when GRADIUM_API_KEY is missing."""


class GradiumVoiceError(RuntimeError):
    """Raised when audio decoding or Gradium STT transcription fails."""


def _load_gradium_api_key() -> str:
    _load_dotenv_if_needed()
    api_key = (os.environ.get("GRADIUM_API_KEY") or "").strip()
    if not api_key:
        raise GradiumConfigError("Missing GRADIUM_API_KEY in .env or environment.")
    return api_key


def _gradium_stt_url() -> str:
    _load_dotenv_if_needed()
    return (os.environ.get("GRADIUM_STT_URL") or DEFAULT_GRADIUM_STT_URL).strip() or DEFAULT_GRADIUM_STT_URL


def _gradium_tts_url() -> str:
    _load_dotenv_if_needed()
    raw = (os.environ.get("GRADIUM_TTS_URL") or DEFAULT_GRADIUM_TTS_URL).strip() or DEFAULT_GRADIUM_TTS_URL
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "wss" or not (host == "gradium.ai" or host.endswith(".gradium.ai")):
        raise GradiumConfigError("GRADIUM_TTS_URL must use wss:// on a gradium.ai host.")
    return raw


def _pcm_to_wav_bytes(
    pcm_bytes: bytes,
    *,
    sample_rate: int = TTS_SAMPLE_RATE_DEFAULT,
    channels: int = TARGET_CHANNELS,
    sample_width: int = TARGET_SAMPLE_WIDTH,
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def decode_audio_to_pcm24k(audio_bytes: bytes) -> tuple[bytes, float]:
    """Decode uploaded audio bytes (WAV, MP3, M4A, WebM, OGG, etc.) to 24 kHz 16-bit mono PCM."""
    if not audio_bytes:
        raise ValueError("Uploaded audio is empty.")

    # Fast zero-subprocess path when input is already 24 kHz 16-bit mono WAV.
    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                if (
                    wf.getnchannels() == TARGET_CHANNELS
                    and wf.getsampwidth() == TARGET_SAMPLE_WIDTH
                    and wf.getframerate() == TARGET_SAMPLE_RATE
                ):
                    pcm = wf.readframes(wf.getnframes())
                    if not pcm:
                        raise ValueError("WAV file contains no audio frames.")
                    duration_s = round(len(pcm) / (TARGET_SAMPLE_RATE * TARGET_SAMPLE_WIDTH), 2)
                    return pcm, duration_s
        except wave.Error:
            pass

    # General conversion via ffmpeg using an isolated temp dir with a fixed filename (no user path input).
    with tempfile.TemporaryDirectory(prefix="bbh_voice_") as tmpdir:
        src_path = Path(tmpdir) / "input_audio"
        src_path.write_bytes(audio_bytes)
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(src_path),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            str(TARGET_CHANNELS),
            "-ar",
            str(TARGET_SAMPLE_RATE),
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
        except FileNotFoundError as exc:
            raise GradiumVoiceError(
                "ffmpeg is required to decode non-24kHz WAV audio formats."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise GradiumVoiceError("Audio conversion with ffmpeg timed out.") from exc

    if proc.returncode != 0 or not proc.stdout:
        err_line = (proc.stderr.decode("utf-8", errors="ignore").strip().splitlines() or ["unsupported audio"])[-1]
        raise GradiumVoiceError(f"Could not decode audio file: {err_line}")

    pcm = proc.stdout
    duration_s = round(len(pcm) / (TARGET_SAMPLE_RATE * TARGET_SAMPLE_WIDTH), 2)
    return pcm, duration_s


def _join_tokens(tokens: list[str]) -> str:
    parts: list[str] = []
    for raw in tokens:
        tok = raw.strip()
        if not tok:
            continue
        if parts and _NO_SPACE_BEFORE_RE.match(tok):
            parts[-1] = parts[-1] + tok
        else:
            parts.append(tok)
    return " ".join(parts).strip()


def group_words_to_segments(
    words: list[dict[str, Any]],
    *,
    vad_breaks: list[float] | None = None,
    speaker: str = DEFAULT_SPEAKER,
    pause_gap_s: float = 0.6,
    max_words: int = 22,
) -> list[dict[str, Any]]:
    """Group timestamped Gradium word events into Reonic-compatible transcript segments."""
    if not words:
        return []

    breaks = sorted(float(t) for t in (vad_breaks or []))
    segments: list[dict[str, Any]] = []
    current_tokens: list[str] = []
    current_start: float | None = None
    prev_stop: float | None = None

    def flush() -> None:
        nonlocal current_tokens, current_start
        text = _join_tokens(current_tokens)
        if text:
            segments.append(
                {
                    "timeSeconds": round(float(current_start or 0.0), 2),
                    "speaker": speaker,
                    "text": text,
                }
            )
        current_tokens = []
        current_start = None

    for item in words:
        tok = str(item.get("text") or "").strip()
        if not tok:
            continue
        start_s = float(item.get("start_s", 0.0))
        stop_s = float(item["stop_s"]) if item.get("stop_s") is not None else start_s

        if current_tokens:
            gap = start_s - prev_stop if prev_stop is not None else 0.0
            has_vad_break = (
                prev_stop is not None
                and len(current_tokens) >= 4
                and any(prev_stop <= b <= start_s + 0.12 for b in breaks)
            )
            if (
                _TERMINAL_PUNCT_RE.search(current_tokens[-1])
                or (gap >= pause_gap_s and len(current_tokens) >= 3)
                or has_vad_break
                or len(current_tokens) >= max_words
            ):
                flush()

        if current_start is None:
            current_start = start_s
        current_tokens.append(tok)
        prev_stop = max(stop_s, start_s)

    flush()
    return segments


async def _stream_pcm_to_gradium(
    pcm_bytes: bytes,
    *,
    api_key: str,
    language: str = DEFAULT_LANGUAGE,
    url: str | None = None,
    timeout_s: float = 45.0,
) -> tuple[list[dict[str, Any]], list[float], str]:
    target_url = url or _gradium_stt_url()
    words: list[dict[str, Any]] = []
    vad_breaks: list[float] = []
    model_name = "default"

    async def _run() -> None:
        nonlocal model_name
        async with websockets.connect(
            target_url,
            additional_headers={"x-api-key": api_key},
            open_timeout=15,
            close_timeout=10,
        ) as ws:
            setup_msg = {
                "type": "setup",
                "model_name": "default",
                "input_format": "pcm",
                "json_config": {"language": language},
            }
            await ws.send(json.dumps(setup_msg))
            first_raw = await ws.recv()
            first = json.loads(first_raw)
            if first.get("type") == "error":
                raise GradiumVoiceError(str(first.get("message") or "Gradium STT setup rejected."))
            if first.get("type") != "ready":
                raise GradiumVoiceError(f"Unexpected Gradium handshake frame: {first.get('type')}")

            model_name = str(first.get("model_name") or "default")
            frame_samples = int(first.get("frame_size") or DEFAULT_FRAME_SAMPLES)
            frame_bytes = max(320, frame_samples * TARGET_SAMPLE_WIDTH)

            async def sender() -> None:
                for offset in range(0, len(pcm_bytes), frame_bytes):
                    chunk = pcm_bytes[offset : offset + frame_bytes]
                    await ws.send(
                        json.dumps(
                            {
                                "type": "audio",
                                "audio": base64.b64encode(chunk).decode("ascii"),
                            }
                        )
                    )
                await ws.send(json.dumps({"type": "end_of_stream"}))

            async def receiver() -> None:
                try:
                    async for raw in ws:
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "text":
                            tok = str(msg.get("text") or "").strip()
                            if tok:
                                words.append(
                                    {
                                        "text": tok,
                                        "start_s": float(msg.get("start_s", 0.0)),
                                        "stop_s": None,
                                    }
                                )
                        elif mtype == "end_text":
                            if words and words[-1]["stop_s"] is None:
                                words[-1]["stop_s"] = float(msg.get("stop_s", words[-1]["start_s"]))
                        elif mtype == "step":
                            vad = msg.get("vad") or []
                            for entry in vad:
                                if (
                                    isinstance(entry, dict)
                                    and float(entry.get("horizon_s", 0.0)) == 1.0
                                    and float(entry.get("inactivity_prob", 0.0)) >= 0.75
                                ):
                                    vad_breaks.append(float(msg.get("total_duration_s", 0.0)))
                                    break
                        elif mtype == "error":
                            raise GradiumVoiceError(str(msg.get("message") or "Gradium STT stream error."))
                        elif mtype == "end_of_stream":
                            break
                except websockets.exceptions.ConnectionClosedOK:
                    pass

            await asyncio.gather(sender(), receiver())

    try:
        await asyncio.wait_for(_run(), timeout=timeout_s)
    except GradiumVoiceError:
        raise
    except TimeoutError as exc:
        logger.error("gradium stt timeout after %.1fs", timeout_s)
        raise GradiumVoiceError("Gradium STT request timed out.") from exc
    except Exception as exc:
        logger.error("gradium stt connection failed error=%s", type(exc).__name__)
        raise GradiumVoiceError(f"Gradium STT request failed ({type(exc).__name__}).") from exc

    return words, vad_breaks, model_name


def _cache_path(audio_sha: str, language: str, cache_dir: Path | None = None) -> Path:
    safe_lang = re.sub(r"[^A-Za-z0-9_-]+", "-", language).strip("-") or "en"
    root = cache_dir or DEFAULT_CACHE_DIR
    return root / f"{audio_sha}_{safe_lang}_{CACHE_VERSION}.json"


async def transcribe_audio_bytes_async(
    audio_bytes: bytes,
    *,
    filename: str | None = None,
    language: str = DEFAULT_LANGUAGE,
    speaker: str = DEFAULT_SPEAKER,
    use_cache: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Transcribe uploaded audio bytes via Gradium STT into Reonic transcript segments."""
    pcm_bytes, duration_s = decode_audio_to_pcm24k(audio_bytes)
    pcm_sha = hashlib.sha256(pcm_bytes).hexdigest()
    meeting_name = Path(filename).stem if filename else "Voice note"
    lang = (language or DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE

    cpath = _cache_path(pcm_sha, lang, cache_dir)
    if use_cache and cpath.is_file():
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("segments"), list):
                result = dict(cached)
                result["meetingName"] = meeting_name
                logger.info(
                    "voice cache hit sha=%s segments=%d duration=%.2fs",
                    pcm_sha[:10],
                    len(result["segments"]),
                    duration_s,
                )
                return result
        except (OSError, json.JSONDecodeError):
            pass

    api_key = _load_gradium_api_key()
    words, vad_breaks, model_name = await _stream_pcm_to_gradium(
        pcm_bytes,
        api_key=api_key,
        language=lang,
    )
    segments = group_words_to_segments(words, vad_breaks=vad_breaks, speaker=speaker)
    result = {
        "meetingName": meeting_name,
        "source": "gradium_stt",
        "model": model_name,
        "language": lang,
        "durationSeconds": duration_s,
        "segments": segments,
    }

    if use_cache:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    logger.info(
        "voice transcribed sha=%s segments=%d words=%d duration=%.2fs lang=%s",
        pcm_sha[:10],
        len(segments),
        len(words),
        duration_s,
        lang,
    )
    return result


def transcribe_audio_bytes(
    audio_bytes: bytes,
    *,
    filename: str | None = None,
    language: str = DEFAULT_LANGUAGE,
    speaker: str = DEFAULT_SPEAKER,
    use_cache: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Synchronous wrapper around Gradium STT transcription for background workers and CLI."""
    return asyncio.run(
        transcribe_audio_bytes_async(
            audio_bytes,
            filename=filename,
            language=language,
            speaker=speaker,
            use_cache=use_cache,
            cache_dir=cache_dir,
        )
    )


def transcribe_audio_file(
    audio_path: Path,
    *,
    language: str = DEFAULT_LANGUAGE,
    speaker: str = DEFAULT_SPEAKER,
    use_cache: bool = True,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Read an audio file from disk and transcribe it via Gradium STT."""
    return transcribe_audio_bytes(
        audio_path.read_bytes(),
        filename=audio_path.name,
        language=language,
        speaker=speaker,
        use_cache=use_cache,
        cache_dir=cache_dir,
    )


def _resolve_tts_voice_id(voice_id: str | None, language: str) -> str:
    if voice_id and voice_id.strip():
        return voice_id.strip()
    key = (language or "en-us").strip().lower()
    if key.startswith("de"):
        return TTS_VOICES["de"][0]
    return TTS_VOICES["en-us"][0]


async def synthesize_speech_bytes_async(
    text: str,
    *,
    voice_id: str | None = None,
    language: str = "en-us",
    timeout_s: float = 90.0,
) -> tuple[bytes, float]:
    """Synthesize spoken audio via Gradium TTS WebSocket API and return (wav_bytes, duration_s)."""
    clean_text = text.strip()
    if not clean_text:
        raise ValueError("TTS input text cannot be empty.")

    api_key = _load_gradium_api_key()
    target_url = _gradium_tts_url()
    chosen_voice = _resolve_tts_voice_id(voice_id, language)
    pcm_chunks: list[bytes] = []
    sample_rate = TTS_SAMPLE_RATE_DEFAULT

    async def _run() -> None:
        nonlocal sample_rate
        async with websockets.connect(
            target_url,
            additional_headers={"x-api-key": api_key},
            open_timeout=15,
            close_timeout=10,
        ) as ws:
            setup_msg = {
                "type": "setup",
                "model_name": "default",
                "voice_id": chosen_voice,
                "output_format": "pcm",
            }
            await ws.send(json.dumps(setup_msg))
            first_raw = await ws.recv()
            first = json.loads(first_raw)
            if first.get("type") == "error":
                raise GradiumVoiceError(str(first.get("message") or "Gradium TTS setup rejected."))
            if first.get("type") != "ready":
                raise GradiumVoiceError(f"Unexpected Gradium TTS handshake frame: {first.get('type')}")

            sample_rate = int(first.get("sample_rate") or TTS_SAMPLE_RATE_DEFAULT)
            await ws.send(json.dumps({"type": "text", "text": clean_text}))
            await ws.send(json.dumps({"type": "end_of_stream"}))

            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "audio":
                        b64 = msg.get("audio")
                        if isinstance(b64, str) and b64:
                            pcm_chunks.append(base64.b64decode(b64))
                    elif mtype == "error":
                        raise GradiumVoiceError(str(msg.get("message") or "Gradium TTS stream error."))
                    elif mtype == "end_of_stream":
                        break
            except websockets.exceptions.ConnectionClosedOK:
                pass

    try:
        await asyncio.wait_for(_run(), timeout=timeout_s)
    except GradiumVoiceError:
        raise
    except TimeoutError as exc:
        logger.error("gradium tts timeout after %.1fs", timeout_s)
        raise GradiumVoiceError("Gradium TTS request timed out.") from exc
    except Exception as exc:
        logger.error("gradium tts connection failed error=%s", type(exc).__name__)
        raise GradiumVoiceError(f"Gradium TTS request failed ({type(exc).__name__}).") from exc

    pcm_bytes = b"".join(pcm_chunks)
    if not pcm_bytes:
        raise GradiumVoiceError("Gradium TTS returned no audio frames.")

    duration_s = round(len(pcm_bytes) / (sample_rate * TARGET_SAMPLE_WIDTH * TARGET_CHANNELS), 2)
    wav_bytes = _pcm_to_wav_bytes(pcm_bytes, sample_rate=sample_rate)
    logger.info(
        "voice synthesized voice=%s chars=%d duration=%.2fs bytes=%d",
        chosen_voice,
        len(clean_text),
        duration_s,
        len(wav_bytes),
    )
    return wav_bytes, duration_s


def synthesize_speech_bytes(
    text: str,
    *,
    voice_id: str | None = None,
    language: str = "en-us",
    timeout_s: float = 90.0,
) -> tuple[bytes, float]:
    """Synchronous wrapper around Gradium TTS synthesis."""
    return asyncio.run(
        synthesize_speech_bytes_async(
            text,
            voice_id=voice_id,
            language=language,
            timeout_s=timeout_s,
        )
    )


def synthesize_speech_to_file(
    text: str,
    out_dir: Path,
    rel_path: str | Path,
    *,
    voice_id: str | None = None,
    language: str = "en-us",
    timeout_s: float = 90.0,
) -> float:
    """Synthesize speech via Gradium TTS and save WAV safely inside out_dir."""
    wav_bytes, duration_s = synthesize_speech_bytes(
        text,
        voice_id=voice_id,
        language=language,
        timeout_s=timeout_s,
    )
    write_file_under(out_dir, rel_path, wav_bytes)
    return duration_s


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Transcribe a site-visit voice note via Gradium STT.")
    parser.add_argument("audio", type=Path, help="Path to audio file (WAV, MP3, M4A, WebM, OGG)")
    parser.add_argument("--language", default=DEFAULT_LANGUAGE, help="Language code(s), e.g. 'en,de'")
    parser.add_argument("--no-cache", action="store_true", help="Bypass local SHA-256 voice cache")
    args = parser.parse_args()

    result = transcribe_audio_file(args.audio, language=args.language, use_cache=not args.no_cache)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
