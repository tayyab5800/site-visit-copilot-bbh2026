import argparse
import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from server.pipeline.photos import _load_dotenv_if_needed

logger = logging.getLogger("server.sms")

VONAGE_SMS_URL = "https://rest.nexmo.com/sms/json"
DEFAULT_SENDER = "SiteVisit"
# Vonage trial appends "[FREE SMS DEMO, TEST MESSAGE]" (~29 chars), so keep drafts <= 120 chars.
DEFAULT_MAX_DRAFT_CHARS = 120
MAX_SEND_CHARS = 320


class VonageConfigError(RuntimeError):
    """Raised when required Vonage environment variables are missing or invalid."""


class VonageSendError(RuntimeError):
    """Raised when Vonage rejects or fails an SMS delivery request."""


@dataclass(frozen=True)
class VonageConfig:
    api_key: str
    api_secret: str
    to_number: str
    sender: str = DEFAULT_SENDER


def _normalize_phone_number(raw: str) -> str:
    cleaned = re.sub(r"[\s\-()]+", "", raw.strip())
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    elif cleaned.startswith("00"):
        cleaned = cleaned[2:]
    return cleaned


def load_vonage_config(*, require_complete: bool = True) -> VonageConfig:
    _load_dotenv_if_needed()
    api_key = (os.environ.get("VONAGE_API_KEY") or "").strip()
    api_secret = (os.environ.get("VONAGE_API_SECRET") or "").strip()
    raw_to = (os.environ.get("VONAGE_TO_NUMBER") or "").strip()
    sender = (os.environ.get("VONAGE_FROM") or DEFAULT_SENDER).strip() or DEFAULT_SENDER

    to_number = _normalize_phone_number(raw_to) if raw_to else ""

    if require_complete:
        missing = [
            name
            for name, val in (
                ("VONAGE_API_KEY", api_key),
                ("VONAGE_API_SECRET", api_secret),
                ("VONAGE_TO_NUMBER", to_number),
            )
            if not val
        ]
        if missing:
            raise VonageConfigError(
                f"Missing Vonage configuration in .env: {', '.join(missing)}."
            )
        if not to_number.isdigit() or len(to_number) < 7:
            raise VonageConfigError("VONAGE_TO_NUMBER must be an E.164 phone number.")

    return VonageConfig(
        api_key=api_key,
        api_secret=api_secret,
        to_number=to_number,
        sender=sender,
    )


def _clean_label(text: str) -> str:
    without_parens = re.sub(r"\s*\([^)]*\)", "", text)
    cleaned = re.sub(r"\s+", " ", without_parens).strip().rstrip("?:.")
    return cleaned


def _photo_label(slot_title: str, *, retake: bool = False) -> str:
    base = _clean_label(slot_title)
    if not base:
        return "clear site photo" if retake else "site photo"
    has_photo = "photo" in base.lower() or "foto" in base.lower()
    if retake:
        return f"clear {base}" if has_photo else f"clear {base} photo"
    return base if has_photo else f"{base} photo"


def collect_missing_items(visit_result: dict[str, Any]) -> list[str]:
    """Collect human-readable missing answers, photo retakes, and missing required photos."""
    checklist = visit_result.get("checklist") or {}
    flags = visit_result.get("flags") or []
    photos = visit_result.get("photos") or []

    items_by_id: dict[str, dict[str, Any]] = {}
    slot_title_by_id: dict[str, str] = {}
    has_any_non_missing = False

    for block in checklist.get("blocks", []):
        for seg in block.get("segments", []):
            for item in seg.get("items", []):
                iid = str(item.get("id") or "")
                if iid:
                    items_by_id[iid] = item
                if item.get("type") == "Image":
                    for part in item.get("parts", []):
                        pid = str(part.get("id") or "")
                        if pid:
                            slot_title_by_id[pid] = str(part.get("title") or item.get("title") or "")
                res = item.get("result") or {}
                if item.get("type") != "Signature" and res.get("status") in ("filled", "conflict", "needs_human"):
                    has_any_non_missing = True

    missing_flag_item_ids: list[str] = []
    for flag in flags:
        if flag.get("level") == "missing":
            for iid in flag.get("itemIds") or []:
                if isinstance(iid, str) and iid not in missing_flag_item_ids:
                    missing_flag_item_ids.append(iid)

    # Respect rules.py conditional visibility when the pipeline has run; scan all required items only on brand-new empty visits.
    pipeline_has_run = bool(flags) or bool(photos) or has_any_non_missing
    candidate_ids = missing_flag_item_ids if pipeline_has_run else list(items_by_id.keys())

    answers: list[str] = []
    retakes: list[str] = []
    missing_photos: list[str] = []

    for photo in photos:
        quality = str(photo.get("quality") or "ok")
        if quality != "ok":
            slots = [s for s in (photo.get("slots") or []) if isinstance(s, str)]
            slot_title = next((slot_title_by_id[s] for s in slots if s in slot_title_by_id), "")
            label = _photo_label(slot_title, retake=True)
            if label not in retakes:
                retakes.append(label)

    for iid in candidate_ids:
        item = items_by_id.get(iid)
        if not item:
            continue
        res = item.get("result") or {}
        itype = item.get("type")
        if itype == "Image":
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            for part in item.get("parts", []):
                if part.get("required") and not val.get(part.get("id")):
                    label = _photo_label(str(part.get("title") or item.get("title") or ""))
                    if label not in missing_photos:
                        missing_photos.append(label)
        elif itype in ("Radio", "Freetext") and item.get("required") and res.get("status") == "missing":
            label = _clean_label(str(item.get("title") or ""))
            if label and label not in answers:
                answers.append(label)
        elif itype == "Checkbox" and res.get("status") == "missing":
            if any(p.get("required") for p in item.get("parts", [])):
                label = _clean_label(str(item.get("title") or ""))
                if label and label not in answers:
                    answers.append(label)

    ordered: list[str] = []
    for label in retakes + answers + missing_photos:
        if label and label not in ordered:
            ordered.append(label)
    return ordered


def _format_sms_body(items: list[str], *, max_chars: int = DEFAULT_MAX_DRAFT_CHARS) -> tuple[str, list[str]]:
    if not items:
        return (
            "Site-visit update: all required info is complete. Reply if anything changed.",
            [],
        )

    prefix = "Site-visit follow-up: please send "
    suffix = ". Thanks!"
    chosen: list[str] = []

    for idx, item in enumerate(items):
        trial_chosen = chosen + [item]
        remaining = len(items) - (idx + 1)
        more = f" (+{remaining} more)" if remaining > 0 else ""
        candidate = f"{prefix}{', '.join(trial_chosen)}{more}{suffix}"
        if len(candidate) <= max_chars:
            chosen = trial_chosen
        else:
            break

    if not chosen:
        remaining = len(items) - 1
        more = f" (+{remaining} more)" if remaining > 0 else ""
        budget = max(12, max_chars - len(prefix) - len(more) - len(suffix))
        first = items[0]
        if len(first) > budget:
            first = first[: max(1, budget - 3)].rstrip() + "..."
        chosen = [items[0]]
        return f"{prefix}{first}{more}{suffix}", chosen

    remaining = len(items) - len(chosen)
    more = f" (+{remaining} more)" if remaining > 0 else ""
    return f"{prefix}{', '.join(chosen)}{more}{suffix}", chosen


def draft_homeowner_sms(
    visit_result: dict[str, Any],
    *,
    max_chars: int = DEFAULT_MAX_DRAFT_CHARS,
    config: VonageConfig | None = None,
) -> dict[str, Any]:
    """Draft a concise homeowner follow-up SMS for missing visit answers and photos."""
    cfg = config or load_vonage_config(require_complete=False)
    missing_items = collect_missing_items(visit_result)
    message, included_items = _format_sms_body(missing_items, max_chars=max_chars)
    configured = bool(cfg.api_key and cfg.api_secret and cfg.to_number and cfg.to_number.isdigit())

    return {
        "visitId": str(visit_result.get("visitId") or ""),
        "status": "draft",
        "message": message,
        "charCount": len(message),
        "maxRecommendedChars": max_chars,
        "missingItems": missing_items,
        "includedItems": included_items,
        "from": cfg.sender,
        "configured": configured,
    }


def send_vonage_sms(
    message: str,
    *,
    config: VonageConfig | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Send an approved SMS via Vonage without ever logging or returning phone numbers or secrets."""
    text = message.strip()
    if not text:
        raise ValueError("SMS message cannot be empty.")
    if len(text) > MAX_SEND_CHARS:
        raise ValueError(f"SMS message exceeds {MAX_SEND_CHARS} characters.")

    cfg = config or load_vonage_config(require_complete=True)
    payload = json.dumps(
        {
            "api_key": cfg.api_key,
            "api_secret": cfg.api_secret,
            "from": cfg.sender,
            "to": cfg.to_number,
            "text": text,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        VONAGE_SMS_URL,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        logger.error("vonage http error status=%s", exc.code)
        raise VonageSendError(f"Vonage SMS API returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logger.error("vonage request failed error=%s", type(exc).__name__)
        raise VonageSendError("Could not reach Vonage SMS API; check network and credentials.") from exc

    messages = parsed.get("messages")
    if not isinstance(messages, list) or not messages:
        logger.error("vonage response missing messages array")
        raise VonageSendError("Unexpected Vonage SMS API response.")

    first = messages[0] if isinstance(messages[0], dict) else {}
    status_code = str(first.get("status") or "")
    if status_code != "0":
        err_text = str(first.get("error-text") or "Unknown Vonage error")
        logger.error("vonage rejected sms status=%s reason=%s", status_code, err_text)
        raise VonageSendError(f"Vonage rejected SMS (status {status_code}): {err_text}")

    message_id = str(first.get("message-id") or "")
    try:
        message_count = int(parsed.get("message-count") or 1)
    except (TypeError, ValueError):
        message_count = 1

    # Never log phone numbers, API keys, or secrets.
    logger.info(
        "vonage sms sent message_id=%s from=%s chars=%d segments=%d",
        message_id,
        cfg.sender,
        len(text),
        message_count,
    )
    return {
        "status": "sent",
        "provider": "vonage",
        "messageId": message_id,
        "from": cfg.sender,
        "message": text,
        "charCount": len(text),
        "messageCount": message_count,
    }


def _main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Draft or send a homeowner follow-up SMS via Vonage.")
    parser.add_argument("--send", action="store_true", help="Actually send the drafted SMS via Vonage")
    parser.add_argument("--message", type=str, default=None, help="Optional custom message override")
    args = parser.parse_args()

    from server.main import get_sample_visit

    sample = get_sample_visit()
    draft = draft_homeowner_sms(sample)
    text = (args.message or draft["message"]).strip()
    print(f"DRAFT chars={len(text)} missing={len(draft['missingItems'])} from={draft['from']} configured={draft['configured']}")
    print(f"TEXT: {text}")
    if args.send:
        sent = send_vonage_sms(text)
        print(f"SENT provider={sent['provider']} messageId={sent['messageId']} segments={sent['messageCount']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
