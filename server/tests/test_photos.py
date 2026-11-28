import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.pipeline.photos import (
    extract_image_slots,
    to_photo_info,
    triage_photo_bytes,
    triage_photos,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHECKLIST_PATH = REPO_ROOT / "data" / "reonic" / "checklist.example.en.json"

pytestmark = pytest.mark.skipif(not CHECKLIST_PATH.is_file(), reason="data/reonic/ not present")


class _FakeInteractions:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    def create(self, **kwargs):
        idx = min(len(self.calls), len(self.responses) - 1)
        self.calls.append(kwargs)
        return SimpleNamespace(output_text=self.responses[idx])


class _FakeClient:
    def __init__(self, responses: list[str]) -> None:
        self.interactions = _FakeInteractions(responses)


def _sample_checklist() -> dict:
    return json.loads(CHECKLIST_PATH.read_text(encoding="utf-8"))


def test_extract_image_slots_matches_reonic_checklist() -> None:
    slots = extract_image_slots(_sample_checklist())
    assert len(slots) == 18
    assert slots[0].code == "S1"
    assert slots[-1].code == "S18"
    assert len({s.part_id for s in slots}) == 18


def test_triage_photo_bytes_maps_slots_and_caches_by_sha256(tmp_path: Path) -> None:
    checklist = _sample_checklist()
    slots = extract_image_slots(checklist)
    fake_payload = json.dumps(
        {
            "shows": "Old open meter cabinet with screw-in fuses on wooden board.",
            "quality": "ok",
            "slot_codes": ["S5", "S999", "S5"],
            "facts": ["old meter cabinet", "screw-in fuses"],
        }
    )
    client = _FakeClient([fake_payload])

    res1 = triage_photo_bytes(
        "first_name.jpeg",
        b"fake-jpeg-bytes-123",
        checklist,
        client=client,
        cache_dir=tmp_path,
    )
    assert len(client.interactions.calls) == 1
    assert res1["file"] == "first_name.jpeg"
    assert res1["quality"] == "ok"
    assert res1["slots"] == [slots[4].part_id]
    assert res1["facts"] == ["old meter cabinet", "screw-in fuses"]

    # Identical bytes under a different filename must hit SHA-256 disk cache
    res2 = triage_photo_bytes(
        "renamed_copy.jpeg",
        b"fake-jpeg-bytes-123",
        checklist,
        client=client,
        cache_dir=tmp_path,
    )
    assert len(client.interactions.calls) == 1
    assert res2["file"] == "renamed_copy.jpeg"
    assert res2["slots"] == res1["slots"]

    # Projection to BRIEF.md PhotoInfo contract drops internal fields
    info = to_photo_info(res2)
    assert set(info.keys()) == {"file", "shows", "quality", "slots"}
    assert info["file"] == "renamed_copy.jpeg"


def test_triage_photos_preserves_order_and_handles_empty_slots(tmp_path: Path) -> None:
    checklist = _sample_checklist()
    p1 = tmp_path / "wallbox.jpeg"
    p2 = tmp_path / "glare_meter.jpeg"
    p1.write_bytes(b"img-one")
    p2.write_bytes(b"img-two")

    r_wallbox = json.dumps(
        {
            "shows": "EV wallbox in garage.",
            "quality": "ok",
            "slot_codes": [],
            "facts": ["existing wallbox"],
        }
    )
    r_glare = json.dumps(
        {
            "shows": "Digital meter display obscured by flash glare.",
            "quality": "glare",
            "slot_codes": ["S13", "S17"],
            "facts": ["glare on LCD"],
        }
    )

    class _DispatchClient:
        def __init__(self) -> None:
            self.interactions = self

        def create(self, **kwargs):
            # Pick deterministic response by payload content
            b64 = kwargs["input"][1]["data"]
            import base64

            raw = base64.b64decode(b64)
            return SimpleNamespace(output_text=r_wallbox if raw == b"img-one" else r_glare)

    results = triage_photos(
        [p1, p2],
        checklist,
        client=_DispatchClient(),
        cache_dir=tmp_path / "cache",
        max_workers=2,
    )
    assert [r["file"] for r in results] == ["wallbox.jpeg", "glare_meter.jpeg"]
    assert results[0]["slots"] == []
    assert results[1]["quality"] == "glare"
    assert len(results[1]["slots"]) == 2
