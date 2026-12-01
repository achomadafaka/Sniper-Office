#!/usr/bin/env python3
"""Import historical OMO dossier observations into Project Brain.

The source database is opened read-only. Ledger/thesis payloads are not
reinterpreted: each Brain claim points back to its exact source row through
``authority_ref``.
"""
import argparse
import json
import sqlite3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path.home() / "Desktop" / "project-brain"
sys.path.insert(0, str(PACKAGE))
from brain.config import Config
from brain.dossiers import claim
from brain.store import RestStore


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", default=str(ROOT / "run/data/omo_pipeline.db"))
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--since", type=float, default=0)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.limit < 1 or args.limit > 1000:
        p.error("--limit must be between 1 and 1000")
    uri = f"file:{Path(args.db).resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as src:
        rows = src.execute(
            "SELECT network,mint,cycle_id,at,payload FROM omo_dossiers "
            "WHERE at>=? ORDER BY at,cycle_id LIMIT ?", (args.since, args.limit)
        ).fetchall()
    print(json.dumps({"source_rows": len(rows), "dry_run": args.dry_run}))
    if args.dry_run:
        return 0
    config = Config.load(ROOT)
    store = RestStore(config)
    for network, mint, cycle_id, at, payload in rows:
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            parsed = {"raw": str(payload)}
        value = {"network": network, "mint": mint, "cycle_id": cycle_id, "payload": parsed}
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > 3500:
            value["payload"] = {"truncated": True, "keys": sorted(parsed) if isinstance(parsed, dict) else []}
        result = claim(store, kind="token", name=f"{network}:{mint}", role="omo",
                       field="historical_omo_dossier", value=value, state="observation",
                       authority_ref=f"omo_pipeline.db:omo_dossiers:{network}:{mint}:{cycle_id}",
                       observed_at=str(at), evidence=[{"type": "query", "ref": "omo_pipeline.db:omo_dossiers"}],
                       section="general", repo=ROOT)
        print(json.dumps({"network": network, "mint": mint, "cycle_id": cycle_id,
                          "fact_id": result.get("fact", {}).get("id")}, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
