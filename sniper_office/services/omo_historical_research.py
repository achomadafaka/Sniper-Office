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
CLAIM_STATES = {"observation", "verified", "hypothesis", "inference", "uncertain", "lesson"}
DOSSIER_FIELDS = (
    "original_offering", "earliest_technology", "earliest_narrative", "earliest_product",
    "initial_valuation", "circulating_supply", "initial_liquidity", "competitors",
    "milestones", "trader_participation", "attention_adoption", "valuation_movements",
    "market_environment", "outcome", "executable_valuation", "explanations",
    "knowable_early", "uncertainty",
)


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def open_queue(path: str | Path) -> sqlite3.Connection:
    """Open the Office-owned index. Source databases are never passed here."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=2.0)
    ensure(conn)
    return conn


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


def queue_rows(conn: sqlite3.Connection, *, status: str | None = None, limit: int = 20) -> list[dict]:
    args = []
    where = ""
    if status:
        where, args = " WHERE status=?", [status]
    rows = conn.execute("SELECT id,identity,name,chain,status,priority,reasons,tags,created_at,updated_at FROM historical_queue" + where + " ORDER BY priority DESC,id LIMIT ?", args + [max(1, min(int(limit), 100))]).fetchall()
    keys = ("id", "identity", "name", "chain", "status", "priority", "reasons", "tags", "created_at", "updated_at")
    return [{**dict(zip(keys, row)), "reasons": json.loads(row[6]), "tags": json.loads(row[7])} for row in rows]


def dossier(conn: sqlite3.Connection, identity: str) -> dict:
    row = conn.execute("SELECT identity,name,chain,status,priority,reasons,tags FROM historical_queue WHERE identity=?", (identity,)).fetchone()
    if not row:
        return {"state": "unknown", "reason": "historical_project_not_queued", "identity": identity}
    evidence = [dict(kind=k, ref=r, observed_at=a, claim_state=s) for k, r, a, s in conn.execute("SELECT kind,ref,observed_at,claim_state FROM historical_evidence WHERE identity=? ORDER BY id", (identity,))]
    hypotheses = [dict(hypothesis=h, supports=json.loads(s), contradicts=json.loads(c), knowable_early=json.loads(e), state=st) for h, s, c, e, st in conn.execute("SELECT hypothesis,supports,contradicts,knowable_early,state FROM historical_hypotheses WHERE identity=? ORDER BY id", (identity,))]
    return dict(state="known", identity=row[0], name=row[1], chain=row[2], status=row[3], priority=row[4], reasons=json.loads(row[5]), tags=json.loads(row[6]), evidence=evidence, hypotheses=hypotheses, fields=list(DOSSIER_FIELDS))


def _tables(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _readonly(path: str | Path) -> sqlite3.Connection:
    p = Path(path).resolve()
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2.0)


def _source_rows(path: str | Path, table: str, columns: Iterable[str], limit: int = 200):
    with _readonly(path) as db:
        if table not in _tables(db):
            return None
        available = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        cols = [c for c in columns if c in available]
        if not cols:
            return []
        return db.execute(f'SELECT {",".join(cols)} FROM "{table}" ORDER BY rowid DESC LIMIT ?', (limit,)).fetchall()


def _add_candidate(conn, *, identity, name, chain, tags, reasons, source, ref, now, observed_at=None):
    before = conn.execute("SELECT 1 FROM historical_queue WHERE identity=?", (identity,)).fetchone()
    enqueue(conn, identity=identity, name=name, chain=chain, tags=tags, reasons=reasons, now=now)
    add_evidence(conn, identity, kind=source, ref=ref, observed_at=observed_at, claim_state="observation")
    return "discovered" if before is None else "updated"


def _fomo(conn, path, now):
    # FOMO schemas have changed; only use stable identity columns when present.
    rows = _source_rows(path, "tokens", ("network", "mint", "symbol", "name", "market_cap_usd", "liquidity_usd", "first_seen", "last_seen"))
    if rows is None:
        return "unavailable", 0
    result = ["skipped", 0]
    for row in rows:
        network, mint, symbol, name, mcap, liq, first, last = (list(row) + [None] * 8)[:8]
        if not network or not mint:
            result[1] += 1; continue
        reasons = ["appreciation"] if mcap and float(mcap or 0) >= 100_000_000 else ["comparator"]
        result[0] = _add_candidate(conn, identity=f"{network}:{mint}", name=name or symbol or mint, chain=network, tags=["fomo", network, symbol or "unknown"], reasons=reasons, source="fomo", ref=f"{Path(path).name}:tokens:{network}:{mint}", now=now, observed_at=last or first)
    return result[0], result[1]


def _j7(conn, path, now):
    rows = _source_rows(path, "j7_signals", ("chain", "token", "symbol", "trader_id", "handle", "mcap_usd", "trade_at", "tx_ref"))
    if rows is None:
        return "unavailable", 0
    result = ["skipped", 0]
    for row in rows:
        chain, token, symbol, trader, handle, mcap, at, tx = (list(row) + [None] * 8)[:8]
        if not chain or not token:
            result[1] += 1; continue
        result[0] = _add_candidate(conn, identity=f"{chain}:{token}", name=symbol or token, chain=chain, tags=["j7", chain, "trader-discovered"], reasons=["early_discovery", "influential_trader"], source="j7", ref=f"{Path(path).name}:j7_signals:{tx or trader or token}", now=now, observed_at=at)
    return result[0], result[1]


def _omo(conn, path, now):
    rows = _source_rows(path, "omo_dossiers", ("network", "mint", "cycle_id", "at"))
    if rows is None:
        return "unavailable", 0
    result = ["skipped", 0]
    for network, mint, cycle, at in rows:
        if not network or not mint:
            result[1] += 1; continue
        result[0] = _add_candidate(conn, identity=f"{network}:{mint}", name=mint, chain=network, tags=["omo", network, "prior-decision"], reasons=["comparator"], source="omo_dossier", ref=f"{Path(path).name}:omo_dossiers:{network}:{mint}:{cycle}", now=now, observed_at=at)
    return result[0], result[1]


def refresh(conn: sqlite3.Connection, sources: Mapping[str, str | Path], now: float) -> dict:
    """Refresh from local archives only; unavailable sources are explicit."""
    report = {"discovered": 0, "updated": 0, "skipped": 0, "unavailable": 0, "sources": {}}
    for label, fn in (("fomo", _fomo), ("j7", _j7), ("omo", _omo)):
        path = sources.get(label)
        if not path or not Path(path).exists():
            report["unavailable"] += 1; report["sources"][label] = "unavailable"; continue
        try:
            state, skipped = fn(conn, path, now)
        except (OSError, sqlite3.Error):
            state, skipped = "unavailable", 0
        report["sources"][label] = state
        report[state] = report.get(state, 0) + (0 if state == "unavailable" else 1)
        report["skipped"] += skipped
        if state == "unavailable": report["unavailable"] += 1
    conn.commit()
    return report
