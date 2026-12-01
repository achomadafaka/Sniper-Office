import sqlite3
from sniper_office.services import omo_historical_research as H


def test_brain_writer_refuses_claim_without_evidence():
    c = sqlite3.connect(":memory:"); H.ensure(c)
    H.enqueue(c, identity="x", name="X", tags=[], reasons=["comparator"], now=1)
    assert H.brain_write_claim(c, "x", "outcome", {},)["reason"] == "evidence_required"
