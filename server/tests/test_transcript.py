import json
from pathlib import Path
from types import SimpleNamespace

from server.pipeline.transcript import (
    extract_checklist_questions,
    extract_transcript_facts,
    validate_facts_against_transcript,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHECKLIST_PATH = REPO_ROOT / "data" / "reonic" / "checklist.example.en.json"


class _FakeInteractions:
    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(output_text=self.payload)


class _FakeClient:
    def __init__(self, payload: str) -> None:
        self.interactions = _FakeInteractions(payload)


def _sample_checklist() -> dict:
    return json.loads(CHECKLIST_PATH.read_text(encoding="utf-8"))


def test_extract_checklist_questions_counts_fillable_non_image_items() -> None:
    questions = extract_checklist_questions(_sample_checklist())
    # 20 Radio + 3 Checkbox + 16 Freetext = 39 questions
    assert len(questions) == 39
    assert questions[0].code == "Q1"
    assert questions[-1].code == "Q39"
    assert len({q.item_id for q in questions}) == 39


def test_extract_transcript_facts_grounds_quotes_maps_ids_and_caches(tmp_path: Path) -> None:
    checklist = _sample_checklist()
    questions = extract_checklist_questions(checklist)
    q1 = questions[0]  # Desired system size in kWp (Radio)

    transcript = {
        "meetingName": "Synthetic test visit",
        "segments": [
            {"timeSeconds": 10.5, "speaker": "Consultant", "text": "How big should the PV system be?"},
            {"timeSeconds": 14.2, "speaker": "Homeowner", "text": "Around ten to eleven kWp is plenty for us."},
            {"timeSeconds": 25.0, "speaker": "Consultant", "text": "This old meter cabinet has screw fuses and must be replaced."},
        ],
    }

    fake_payload = json.dumps(
        {
            "facts": [
                {
                    "item_code": q1.code,
                    "option_codes": ["O4", "O99"],  # O4 = 10-15 kWp; O99 ignored
                    "proposed_text": "",
                    "fact": "Homeowner wants around 10-11 kWp PV system.",
                    "speaker_role": "homeowner",
                    "confidence": 0.92,
                    "citations": [
                        # Deliberate off-by-1 index + lowercase quote to verify grounding repair
                        {"segment": 0, "quote": "ten to eleven kwp is plenty"},
                    ],
                    "note": "",
                },
                {
                    "item_code": "",
                    "option_codes": [],
                    "proposed_text": "",
                    "fact": "Old meter cabinet has screw fuses and needs replacement.",
                    "speaker_role": "consultant",
                    "confidence": 0.95,
                    "citations": [
                        {"segment": 2, "quote": "old meter cabinet has screw fuses and must be replaced"},
                    ],
                    "note": "High cost surprise",
                },
                {
                    "item_code": q1.code,
                    "option_codes": ["O1"],
                    "proposed_text": "",
                    "fact": "Hallucinated fact with invalid segment index",
                    "speaker_role": "unknown",
                    "confidence": 0.5,
                    "citations": [
                        {"segment": 999, "quote": "never said"},
                    ],
                    "note": "",
                },
            ]
        }
    )

    client = _FakeClient(fake_payload)
    facts1 = extract_transcript_facts(
        transcript,
        checklist,
        client=client,
        cache_dir=tmp_path,
    )
    assert len(client.interactions.calls) == 1
    assert len(facts1) == 2  # Hallucinated out-of-range citation dropped

    f_pv, f_cab = facts1
    assert f_pv["item_id"] == q1.item_id
    assert f_pv["proposed_part_ids"] == [q1.options[3].part_id]
    assert f_pv["evidence"] == [
        {
            "kind": "transcript",
            "segment": 1,
            "time": 14.2,
            "quote": "ten to eleven kWp is plenty",
        }
    ]
    assert f_cab["item_id"] is None
    assert f_cab["note"] == "High cost surprise"
    assert validate_facts_against_transcript(facts1, transcript, checklist) == []

    # Second call hits SHA-256 disk cache with zero new API requests
    facts2 = extract_transcript_facts(
        transcript,
        checklist,
        client=client,
        cache_dir=tmp_path,
    )
    assert len(client.interactions.calls) == 1
    assert facts2 == facts1
