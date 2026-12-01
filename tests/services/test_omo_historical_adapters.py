import sqlite3
from sniper_office.services import omo_historical_research as H


def test_fomo_adapter_uses_actual_desk_tables(tmp_path):
    source = tmp_path / "desk.db"
    with sqlite3.connect(source) as c:
        c.execute("CREATE TABLE feed_seen(mint TEXT,first_seen REAL,source TEXT,claim_json TEXT)")
        c.execute("INSERT INTO feed_seen VALUES('M',1,'fomo','{}')")
    target = H.open_queue(tmp_path / "index.db")
    state, _ = H.adapt_fomo(target, source, 2)
    assert state == "discovered" or state == "updated"
    assert target.execute("SELECT ref FROM historical_evidence WHERE identity='unknown:M'").fetchone()[0].startswith("desk.db:feed_seen")


def test_notebook_adapter_has_line_reference_and_size_guard(tmp_path):
    note = tmp_path / "NOTEBOOK.md"
    note.write_text("lesson one\nlesson two\n")
    c = H.open_queue(tmp_path / "index.db")
    state, count = H.adapt_notebook(c, note, 10)
    assert state == "updated" and count == 2
    assert str(note) + ":1" in c.execute("SELECT ref FROM historical_evidence ORDER BY id LIMIT 1").fetchone()[0]
