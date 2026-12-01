#!/usr/bin/env python3
"""Idempotently import an evidence-backed historical library JSON file."""
import argparse, json, sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sniper_office.services import omo_historical_research as H


def main():
    p = argparse.ArgumentParser()
    p.add_argument("input", help="JSON array of projects with source_ref per claim")
    p.add_argument("--db", default="run/data/historical_research.db")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    rows = json.loads(Path(args.input).read_text())
    if not isinstance(rows, list): p.error("input must be a JSON array")
    if args.dry_run:
        print(json.dumps({"projects": len(rows), "dry_run": True})); return 0
    with H.open_queue(args.db) as conn:
        for row in rows:
            identity, name = row["identity"], row.get("name", row["identity"])
            H.enqueue(conn, identity=identity, name=name, chain=row.get("chain"), tags=row.get("tags", []), reasons=row.get("reasons", ["comparator"]), now=float(row.get("created_at", 0)))
            for claim in row.get("claims", []):
                ref = claim.get("evidence_ref")
                if not ref: raise ValueError(f"missing evidence_ref for {identity}:{claim.get('field')}")
                H.record_claim(conn, identity, claim["field"], claim.get("value"), claim_state=claim.get("claim_state", "uncertain"), evidence_ref=ref, observed_at=claim.get("observed_at"))
                H.add_evidence(conn, identity, kind=claim.get("kind", "historical"), ref=ref, claim_state=claim.get("claim_state", "uncertain"), observed_at=claim.get("observed_at"))
        conn.commit()
    print(json.dumps({"projects": len(rows), "dry_run": False})); return 0


if __name__ == "__main__": raise SystemExit(main())
