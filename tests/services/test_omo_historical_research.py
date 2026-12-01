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


def test_refresh_adapts_j7_and_omo_with_exact_refs_and_unavailable_fomo(tmp_path):
    j7 = tmp_path / "j7.db"
    with sqlite3.connect(j7) as conn:
        conn.execute("CREATE TABLE j7_signals(chain,token,symbol,trader_id,handle,mcap_usd,trade_at,tx_ref)")
        conn.execute("INSERT INTO j7_signals VALUES('solana','MINT','X','trader','handle',12000,10,'SIG')")
    omo = tmp_path / "omo.db"
    with sqlite3.connect(omo) as conn:
        conn.execute("CREATE TABLE omo_dossiers(network,mint,cycle_id,at,payload)")
        conn.execute("INSERT INTO omo_dossiers VALUES('solana','MINT',7,11,'{}')")
    conn = db()
    report = H.refresh(conn, {"j7": j7, "omo": omo}, 20)
    assert report["unavailable"] == 1
    row = conn.execute("SELECT identity,priority FROM historical_queue").fetchone()
    assert row[0] == "solana:MINT" and row[1] >= 7
    refs = [r[0] for r in conn.execute("SELECT ref FROM historical_evidence ORDER BY id")]
    assert any("j7.db:j7_signals:SIG" in ref for ref in refs)
    assert any("omo.db:omo_dossiers:solana:MINT:7" in ref for ref in refs)


def test_claim_requires_evidence_and_dossier_returns_provenance():
    conn = db()
    H.enqueue(conn, identity="x", name="X", tags=["n"], reasons=["comparator"], now=1)
    try:
        H.record_claim(conn, "x", "outcome", "bad")
        assert False
    except ValueError:
        pass
    H.record_claim(conn, "x", "outcome", "unknown", claim_state="uncertain", evidence_ref="fixture://x", observed_at=2)
    assert H.dossier(conn, "x")["claims"][0]["evidence_ref"] == "fixture://x"


def test_refresh_if_due_is_idempotent(tmp_path):
    conn = db()
    assert H.historical_refresh_if_due(conn, {}, 100)["unavailable"] >= 1
    assert H.historical_refresh_if_due(conn, {}, 101, interval_s=1000)["state"] == "skipped"
