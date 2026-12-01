"""Queue and compare historical market research without touching trading rails.

This is an index around the Brain, not a second source of truth.  Source rows
are referenced by URI and hypotheses are kept separate from observations so a
later outcome cannot silently become an early signal.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, Mapping

SCHEMA = """
CREATE TABLE IF NOT EXISTS historical_queue(
 id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 chain TEXT, status TEXT NOT NULL DEFAULT 'queued', priority REAL NOT NULL,
 reasons TEXT NOT NULL, tags TEXT NOT NULL, created_at REAL NOT NULL,
 updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS historical_evidence(
 id INTEGER PRIMARY KEY, identity TEXT NOT NULL, kind TEXT NOT NULL,
 ref TEXT NOT NULL, observed_at REAL, claim_state TEXT NOT NULL,
 UNIQUE(identity, kind, ref)
);
CREATE TABLE IF NOT EXISTS historical_hypotheses(
 id INTEGER PRIMARY KEY, identity TEXT NOT NULL, hypothesis TEXT NOT NULL,
 supports TEXT NOT NULL, contradicts TEXT NOT NULL, knowable_early TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'open', UNIQUE(identity, hypothesis)
);
CREATE INDEX IF NOT EXISTS historical_queue_priority ON historical_queue(status, priority DESC);
CREATE INDEX IF NOT EXISTS historical_evidence_identity ON historical_evidence(identity);
"""

SIGNALS = {
    "appreciation": 5.0, "early_discovery": 4.0, "breakthrough": 3.0,
    "fast_valuation": 4.0, "sustained_growth": 3.0, "failure": 4.0,
    "collapse": 4.0, "influential_trader": 3.0, "comparator": 2.0,
}


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def enqueue(conn: sqlite3.Connection, *, identity: str, name: str,
            tags: Iterable[str], reasons: Iterable[str], now: float,
            chain: str | None = None) -> int:
    """Insert or raise priority for a project; never overwrite its history."""
    tags = sorted({str(x).strip() for x in tags if str(x).strip()})
    reasons = sorted({str(x).strip() for x in reasons if str(x).strip()})
    priority = sum(SIGNALS.get(x, 1.0) for x in reasons)
    conn.execute("""INSERT INTO historical_queue(identity,name,chain,priority,reasons,tags,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(identity) DO UPDATE SET
        priority=MAX(historical_queue.priority, excluded.priority),
        reasons=excluded.reasons, tags=excluded.tags, updated_at=excluded.updated_at""",
        (identity, name, chain, priority, json.dumps(reasons), json.dumps(tags), now, now))
    return conn.execute("SELECT id FROM historical_queue WHERE identity=?", (identity,)).fetchone()[0]


def add_evidence(conn: sqlite3.Connection, identity: str, *, kind: str, ref: str,
                 claim_state: str = "observation", observed_at: float | None = None) -> None:
    if claim_state not in {"observation", "verified", "hypothesis", "inference", "uncertain", "lesson"}:
        raise ValueError("invalid claim state")
    conn.execute("INSERT OR IGNORE INTO historical_evidence(identity,kind,ref,observed_at,claim_state) VALUES(?,?,?,?,?)",
                 (identity, kind, ref, observed_at, claim_state))


def add_hypothesis(conn: sqlite3.Connection, identity: str, hypothesis: str, *,
                   supports: Iterable[str] = (), contradicts: Iterable[str] = (),
                   knowable_early: Iterable[str] = ()) -> None:
    conn.execute("""INSERT OR REPLACE INTO historical_hypotheses
        (identity,hypothesis,supports,contradicts,knowable_early) VALUES(?,?,?,?,?)""",
        (identity, hypothesis, json.dumps(list(supports)), json.dumps(list(contradicts)),
         json.dumps(list(knowable_early))))


def audit_sources(paths: Mapping[str, str | Path]) -> dict[str, dict[str, int]]:
    """Read-only inventory of SQLite tables; no provider or live service calls."""
    report = {}
    for label, raw in paths.items():
        path = Path(raw)
        if not path.exists():
            report[label] = {"missing": 1}
            continue
        uri = f"file:{path.resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            report[label] = {name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in names}
    return report


def comparisons(conn: sqlite3.Connection, tags: Iterable[str], limit: int = 12) -> list[dict]:
    """Return queued projects sharing tags, including failures and unknowns."""
    wanted = {str(x) for x in tags}
    rows = conn.execute("SELECT identity,name,status,priority,reasons,tags FROM historical_queue ORDER BY priority DESC, id").fetchall()
    out = []
    for identity, name, status, priority, reasons, raw_tags in rows:
        shared = sorted(wanted & set(json.loads(raw_tags)))
        if shared:
            out.append({"identity": identity, "name": name, "status": status,
                        "priority": priority, "reasons": json.loads(reasons), "shared_tags": shared})
    return out[:max(0, limit)]
