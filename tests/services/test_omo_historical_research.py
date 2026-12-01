import sqlite3

from sniper_office.services import omo_historical_research as H


def db():
    conn = sqlite3.connect(":memory:")
    H.ensure(conn)
    return conn


def test_queue_keeps_winner_and_failure_comparable():
    conn = db()
    H.enqueue(conn, identity="sol:w", name="Winner", tags=["meme", "sol"], reasons=["appreciation"], now=1)
    H.enqueue(conn, identity="sol:f", name="Failure", tags=["meme", "sol"], reasons=["failure"], now=2)
    rows = H.comparisons(conn, ["meme"])
    assert {r["identity"] for r in rows} == {"sol:w", "sol:f"}


def test_evidence_and_hypothesis_preserve_epistemic_separation():
    conn = db()
    H.enqueue(conn, identity="x", name="X", tags=["infra"], reasons=["breakthrough"], now=1)
    H.add_evidence(conn, "x", kind="archived_site", ref="url:https://example.test", claim_state="observation")
    H.add_hypothesis(conn, "x", "timing mattered", supports=["e1"], contradicts=["e2"], knowable_early=["launch narrative"])
    assert conn.execute("SELECT claim_state FROM historical_evidence").fetchone()[0] == "observation"
    assert conn.execute("SELECT state FROM historical_hypotheses").fetchone()[0] == "open"


def test_audit_is_read_only_and_reports_missing_sources(tmp_path):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE events(id INTEGER)")
        conn.executemany("INSERT INTO events VALUES(?)", [(1,), (2,)])
    report = H.audit_sources({"source": source, "missing": tmp_path / "no.db"})
    assert report["source"]["events"] == 2
    assert report["missing"] == {"missing": 1}
