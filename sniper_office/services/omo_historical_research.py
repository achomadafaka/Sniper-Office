"""Queue and compare historical market research without touching trading rails.

This is an index around the Brain, not a second source of truth.  Source rows
are referenced by URI and hypotheses are kept separate from observations so a
later outcome cannot silently become an early signal.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import re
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
CREATE TABLE IF NOT EXISTS historical_claims(
 id INTEGER PRIMARY KEY, identity TEXT NOT NULL, field TEXT NOT NULL,
 value_json TEXT NOT NULL, claim_state TEXT NOT NULL, evidence_ref TEXT,
 observed_at REAL, UNIQUE(identity, field, evidence_ref)
);
CREATE TABLE IF NOT EXISTS historical_refresh_state(
 source TEXT PRIMARY KEY, last_started REAL, last_completed REAL,
 last_status TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS historical_brain_writes(
 identity TEXT NOT NULL, field TEXT NOT NULL, evidence_ref TEXT NOT NULL,
 fact_id TEXT, state TEXT NOT NULL, written_at REAL NOT NULL,
 PRIMARY KEY(identity, field, evidence_ref)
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


def record_claim(conn: sqlite3.Connection, identity: str, field: str, value,
                 *, claim_state: str = "observation", evidence_ref: str | None = None,
                 observed_at: float | None = None) -> None:
    if field not in DOSSIER_FIELDS:
        raise ValueError("invalid dossier field")
    if not evidence_ref:
        raise ValueError("evidence_ref required")
    if claim_state not in CLAIM_STATES:
        raise ValueError("invalid claim state")
    conn.execute("""INSERT OR REPLACE INTO historical_claims
        (identity,field,value_json,claim_state,evidence_ref,observed_at)
        VALUES(?,?,?,?,?,?)""", (identity, field, json.dumps(value, ensure_ascii=False,
        sort_keys=True), claim_state, evidence_ref, observed_at))


def claims(conn: sqlite3.Connection, identity: str) -> list[dict]:
    return [dict(field=f, value=json.loads(v), claim_state=s, evidence_ref=e, observed_at=o)
            for f, v, s, e, o in conn.execute(
                "SELECT field,value_json,claim_state,evidence_ref,observed_at FROM historical_claims WHERE identity=? ORDER BY id", (identity,))]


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
    return dict(state="known", identity=row[0], name=row[1], chain=row[2], status=row[3], priority=row[4], reasons=json.loads(row[5]), tags=json.loads(row[6]), claims=claims(conn, identity), evidence=evidence, hypotheses=hypotheses, fields=list(DOSSIER_FIELDS))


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
    """Consume actual FOMO-side Office archives: desk feed and narrative launches."""
    result = ["skipped", 0]
    found = False
    for table, cols in (("feed_seen", ("mint", "first_seen", "source", "claim_json")),
                        ("early_watch", ("mint", "created_at", "first_cap_at", "first_cap_usd")),
                        ("bsc_launches", ("mint", "first_at", "event_id", "raw"))):
        rows = _source_rows(path, table, cols)
        if rows is None:
            continue
        found = True
        for row in rows:
            vals = list(row) + [None] * 4
            mint, at = vals[0], vals[1]
            if not mint:
                result[1] += 1; continue
            identity = f"unknown:{mint}"
            ref = f"{Path(path).name}:{table}:{mint}"
            result[0] = _add_candidate(conn, identity=identity, name=mint, chain="unknown",
                tags=["fomo", "launch-discovery"], reasons=["early_discovery", "comparator"],
                source="fomo", ref=ref, now=now, observed_at=at)
            record_claim(conn, identity, "initial_valuation", {"value": vals[3]},
                         claim_state="observation" if vals[3] is not None else "uncertain",
                         evidence_ref=ref, observed_at=at)
    if not found:
        return "unavailable", result[1]
    return result[0], result[1]


def adapt_fomo(conn, path, now):
    return _fomo(conn, path, now)


def _j7(conn, path, now):
    rows = _source_rows(path, "j7_signals", ("chain", "token", "symbol", "trader_id", "handle", "mcap_usd", "trade_at", "tx_ref"))
    if rows is None:
        return "unavailable", 0
    result = ["skipped", 0]
    for row in rows:
        chain, token, symbol, trader, handle, mcap, at, tx = (list(row) + [None] * 8)[:8]
        if not chain or not token:
            result[1] += 1; continue
        identity = f"{chain}:{token}"
        ref = f"{Path(path).name}:j7_signals:{tx or trader or token}"
        result[0] = _add_candidate(conn, identity=identity, name=symbol or token, chain=chain, tags=["j7", chain, "trader-discovered"], reasons=["early_discovery", "influential_trader"], source="j7", ref=ref, now=now, observed_at=at)
        record_claim(conn, identity, "trader_participation", {"trader_id": trader, "handle": handle, "signal_ref": ref}, evidence_ref=ref, observed_at=at)
        if mcap is not None:
            record_claim(conn, identity, "initial_valuation", {"market_cap_usd": mcap}, evidence_ref=ref, observed_at=at)
    ticks = _source_rows(path, "ticks", ("chain", "token", "at", "price_usd", "liquidity_usd", "source"))
    if ticks:
        for chain, token, at, price, liquidity, source in ticks:
            identity = f"{chain}:{token}"
            ref = f"{Path(path).name}:ticks:{chain}:{token}:{at}"
            add_evidence(conn, identity, kind="j7_tick", ref=ref, observed_at=at)
            record_claim(conn, identity, "executable_valuation", {"price_usd": price, "liquidity_usd": liquidity}, evidence_ref=ref, observed_at=at)
    return result[0], result[1]


def adapt_j7(conn, path, now):
    return _j7(conn, path, now)


def _omo(conn, path, now):
    rows = _source_rows(path, "omo_dossiers", ("network", "mint", "cycle_id", "at"))
    if rows is None:
        return "unavailable", 0
    result = ["skipped", 0]
    for network, mint, cycle, at in rows:
        if not network or not mint:
            result[1] += 1; continue
        identity = f"{network}:{mint}"
        ref = f"{Path(path).name}:omo_dossiers:{network}:{mint}:{cycle}"
        result[0] = _add_candidate(conn, identity=identity, name=mint, chain=network, tags=["omo", network, "prior-decision"], reasons=["comparator"], source="omo_dossier", ref=ref, now=now, observed_at=at)
        try:
            payload = conn.execute("SELECT payload FROM historical_evidence WHERE 0").fetchone()  # keep source connection isolated
        except sqlite3.Error:
            payload = None
        record_claim(conn, identity, "knowable_early", {"source": ref}, evidence_ref=ref, observed_at=at)
    # These are observations, never objective project outcomes.
    for table, cols, kind in (("invest_theses", ("network", "mint", "seq", "at", "doc"), "thesis"),
                              ("invest_trader_observations", ("network", "mint", "id", "kind", "at", "source_ref"), "trader_observation"),
                              ("cycles", ("id", "at", "payload"), "cycle")):
        more = _source_rows(path, table, cols)
        if not more: continue
        for row in more:
            vals = list(row) + [None] * 6
            network, mint = vals[0], vals[1]
            if not network or not mint: continue
            identity = f"{network}:{mint}"
            ref = f"{Path(path).name}:{table}:{vals[2]}"
            add_evidence(conn, identity, kind=kind, ref=ref, observed_at=vals[3] if isinstance(vals[3], (int,float)) else None, claim_state="observation")
            record_claim(conn, identity, "explanations", {"source": ref, "kind": kind}, evidence_ref=ref, observed_at=vals[3] if isinstance(vals[3], (int,float)) else None)
    return result[0], result[1]


def adapt_omo(conn, path, now):
    return _omo(conn, path, now)


def adapt_notebook(conn, path: str | Path, now: float, *, max_bytes: int = 1_000_000) -> tuple[str, int]:
    path = Path(path)
    if not path.exists(): return "unavailable", 0
    if path.stat().st_size > max_bytes: return "refused", 0
    n = 0
    for line_no, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        if not line.strip(): continue
        identity = f"notebook:{path.name}:{line_no}"
        enqueue(conn, identity=identity, name=line[:120], chain=None, tags=["lesson-book"], reasons=["comparator"], now=now)
        ref = f"{path}:{line_no}"
        add_evidence(conn, identity, kind="notebook", ref=ref, observed_at=path.stat().st_mtime)
        record_claim(conn, identity, "uncertainty", {"text": line[:1000]}, evidence_ref=ref, observed_at=path.stat().st_mtime)
        n += 1
    return "updated" if n else "skipped", n


def adapt_archives(conn, paths: Iterable[str | Path], now: float, *, max_bytes: int = 2_000_000) -> tuple[str, int]:
    total = 0
    for raw in paths:
        state, count = adapt_notebook(conn, raw, now, max_bytes=max_bytes)
        if state == "refused": return state, total
        total += count
    return ("updated" if total else "skipped"), total


def adapt_brain(conn, search_text: str, brain_cfg: Mapping[str, str], now: float) -> tuple[str, int]:
    if not brain_cfg.get("brain_dir") or not brain_cfg.get("brain_package"):
        return "unavailable", 0
    env = dict(__import__("os").environ, PYTHONPATH=str(brain_cfg["brain_package"]))
    try:
        done = subprocess.run([brain_cfg.get("brain_python") or "python3", "-m", "brain", "ask", "--", search_text], cwd=brain_cfg["brain_dir"], env=env, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unavailable", 0
    if done.returncode: return "unavailable", 0
    identity = "brain-search:" + re.sub(r"[^A-Za-z0-9_.-]+", "_", search_text)[:80]
    enqueue(conn, identity=identity, name=search_text[:120], chain=None, tags=["brain", "comparative"], reasons=["comparator"], now=now)
    ref = f"brain:ask:{search_text}"
    add_evidence(conn, identity, kind="brain", ref=ref, claim_state="observation")
    record_claim(conn, identity, "uncertainty", {"result": done.stdout[-6000:]}, evidence_ref=ref, observed_at=now)
    return "updated", 1


STATE_MAP = {"observation": "observation", "verified": "verified", "hypothesis": "hypothesis", "inference": "inference", "uncertain": "uncertain", "lesson": "lesson"}


def _brain_evidence_ref(ref: str) -> str:
    """Brain requires typed evidence; preserve the original ref after the type."""
    if re.match(r"^(sha|path|knob|column|doc|query|episode):", ref):
        return ref
    return "doc:" + ref


def brain_write_claim(conn, identity: str, field: str, brain_cfg: Mapping[str, str], *, role: str = "omo") -> dict:
    ensure(conn)
    row = conn.execute("SELECT value_json,claim_state,evidence_ref,observed_at FROM historical_claims WHERE identity=? AND field=? ORDER BY id DESC LIMIT 1", (identity, field)).fetchone()
    if not row or not row[2]:
        return {"state": "refused", "reason": "evidence_required"}
    if not brain_cfg.get("brain_dir") or not brain_cfg.get("brain_package"):
        return {"state": "unknown", "reason": "brain_unconfigured"}
    env = dict(__import__("os").environ, PYTHONPATH=str(brain_cfg["brain_package"]))
    args = [brain_cfg.get("brain_python") or "python3", "-m", "brain", "dossier", "write", "--role", role, "--type", "project", "--name", identity, "--field", field, "--value", row[0], "--state", STATE_MAP[row[1]], "--evidence", _brain_evidence_ref(row[2])]
    if row[3] is not None: args += ["--observed-at", str(row[3])]
    try:
        done = subprocess.run(args, cwd=brain_cfg["brain_dir"], env=env, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unknown", "reason": "brain_unavailable", "error": type(exc).__name__}
    fact_id = None
    try:
        match = re.search(r'"fact":\s*\{[^}]*"id":\s*"([^"]+)"', done.stdout)
        fact_id = match.group(1) if match else None
    except (TypeError, ValueError):
        pass
    if done.returncode in (0, 3):
        conn.execute("INSERT OR REPLACE INTO historical_brain_writes(identity,field,evidence_ref,fact_id,state,written_at) VALUES(?,?,?,?,?,strftime('%s','now'))", (identity, field, row[2], fact_id, STATE_MAP[row[1]]))
        conn.commit()
    return {"state": "known" if done.returncode in (0, 3) else "unknown", "returncode": done.returncode, "fact_id": fact_id, "output": done.stdout[-1000:]}


def refresh(conn: sqlite3.Connection, sources: Mapping[str, str | Path], now: float) -> dict:
    """Refresh from local archives only; unavailable sources are explicit."""
    report = {"discovered": 0, "updated": 0, "skipped": 0, "unavailable": 0, "sources": {}}
    for label, fn in (("fomo", _fomo), ("j7", _j7), ("omo", _omo)):
        path = sources.get(label)
        if not path or not Path(path).exists():
            conn.execute("INSERT OR REPLACE INTO historical_refresh_state(source,last_started,last_completed,last_status,last_error) VALUES(?,?,?,?,?)", (label, now, now, "unavailable", "source_missing"))
            report["unavailable"] += 1; report["sources"][label] = "unavailable"; continue
        conn.execute("INSERT OR REPLACE INTO historical_refresh_state(source,last_started,last_status,last_error) VALUES(?,?,?,?)", (label, now, "running", None))
        try:
            state, skipped = fn(conn, path, now)
        except (OSError, sqlite3.Error):
            state, skipped = "unavailable", 0
        conn.execute("UPDATE historical_refresh_state SET last_completed=?,last_status=?,last_error=? WHERE source=?", (now, state, None if state != "unavailable" else "source_unavailable", label))
        report["sources"][label] = state
        report[state] = report.get(state, 0) + (0 if state == "unavailable" else 1)
        report["skipped"] += skipped
        if state == "unavailable": report["unavailable"] += 1
    conn.commit()
    return report


def historical_refresh_if_due(conn: sqlite3.Connection, sources: Mapping[str, str | Path], now: float, *, interval_s: float = 1800) -> dict:
    ensure(conn)
    row = conn.execute("SELECT MAX(last_completed) FROM historical_refresh_state").fetchone()
    if row and row[0] is not None and now - row[0] < interval_s:
        return {"state": "skipped", "reason": "refresh_not_due", "last_completed": row[0]}
    return refresh(conn, sources, now)
