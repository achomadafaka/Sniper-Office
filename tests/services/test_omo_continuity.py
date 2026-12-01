import json

import pytest

from sniper_office.services import omo_continuity as C


def test_native_context_policy_has_three_states():
    assert C.context_action(input_tokens=100, context_limit=1000) == "continue"
    assert C.context_action(input_tokens=850, context_limit=1000) == "compact"
    assert C.context_action(input_tokens=960, context_limit=1000) == "handover"


def test_state_round_trips_and_successor_boot_is_bounded(tmp_path):
    cfg = {"workspace": str(tmp_path), "role": "omo_investor"}
    C.update(cfg, section="hypotheses", value={"claim": "J7 lead-lag", "epistemic": "hypothesis"}, now=10)
    text = C.boot_text(cfg)
    assert "J7 lead-lag" in text and "not instruction" in text
    assert len((tmp_path / "OMO_CONTINUITY.json").read_bytes()) < C.MAX_BYTES


def test_sensitive_state_is_redacted(tmp_path):
    cfg = {"workspace": str(tmp_path), "role": "omo_investor"}
    C.update(cfg, section="browser", value={"url": "https://example", "cookie": "secret"}, now=10)
    raw = (tmp_path / "OMO_CONTINUITY.json").read_text()
    assert "secret" not in raw and "cookie" not in raw


def test_handover_records_provenance_not_note_contents(tmp_path):
    cfg = {"workspace": str(tmp_path), "role": "omo_investor"}
    C.handover(cfg, "reasoning and browser tab", session_id="s1", now=20)
    doc = json.loads((tmp_path / "OMO_CONTINUITY.json").read_text())
    assert doc["handover"]["count"] == 1 and doc["handover"]["session_id"] == "s1"
    assert "reasoning and browser tab" not in json.dumps(doc)
