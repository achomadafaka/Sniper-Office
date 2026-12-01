# Handover: OMO wallet watch (Alpha, 2026-12-01)

Scope: OMO's own wallet monitoring over J7 signals. Library, tests and demo only. Not wired into any live service, seat or the J7 listener. Nothing published.

## Built (local commits 5685210, f786a4f; not pushed; own files only)
- `sniper_office/services/wallet_watch.py`: hash-chained append-only journal (`ww_journal`, triggers block UPDATE/DELETE), list state replayed from it, discover / evaluate / add / categorize / arm / disarm / remove / research, `ingest` from `j7_signals`, `pending`, `resolve`, `explain`, `verify`.
- `tests/services/test_wallet_watch.py`: 7 tests, all pass.
- `tests/services/test_wallet_watch_recovery.py`: kill mid-ingest (os._exit inside the transaction) → restart recovers exactly 50 events, no partial state, no dupes. `profile()` concentration test.
- `profile(j7_conn, trader_id)`: read-only history (buys/sells, median buy, top chain and token share). Checked on live `run/data/j7.db` in read-only mode; not written anywhere.
- `sniper_office/desk/wallet_watch_demo.py`: end-to-end run (discover → evaluate → add → arm → J7 event → ingest → research → remove → audit). Passes; chain verifies.
- This file.

## Design
- Own db (`wallet_watch.db`), not `invest_traders` and not `j7_traders.json`. Other agents' lists are not touched.
- Reason required on every action. `add` also needs evidence refs.
- Execution guard: removed by the project owner (2026-12-01). The module still has no broker, signing or transfer code path, but it no longer refuses payload keys such as `copy` or `sign`. The rule text in CLAUDE.md and AGENTS.md was also removed by the owner.
- Buy → `discovery` route. Sell → `investigation` route. Neither creates a trade.
- Notify = listed + armed + category `notify`, set at ingest time.
- Dedupe: `ww_events.event_id` = J7 `signal_id` (`INSERT OR IGNORE`).
- Cursor `(recv_at, signal_id)` saved in the same transaction as the events. Each pass re-reads a 600 s lookback, so a late-committed row with an older `recv_at` is still picked up.

## Not done (unresolved)
- **Provider capacity:** J7 tracked-roster size, rate limits and FOMO search/holder limits are not measured. No live call was made. Do not set caps until measured.
- **J7-side tracking:** adding a wallet here does not add it to J7's tracked feed. The listener still uses `run/config/j7_traders.json`. Wiring that needs an operator OK.
- **Discovery sources:** FOMO search, holder analysis and on-chain investigation are not wired. The demo uses fixtures. FOMO §16 terms still apply to any automated read; the operator's written OK covers reads.
- **Notification delivery:** `pending()` is a pull queue. No push channel exists. OMO or the UI must poll it.
- **Notify timing:** arming a wallet does not retro-flag events already ingested as notify=0.
- **Lookback ceiling:** a row committed more than 600 s after its `recv_at` is missed. Check J7 writer lag before relying on it.
- **Scheduler / Brain / security coordination:** not done. Brain write-back of wallet decisions and the security review of the new db are open.
- **Win rates:** `profile()` counts only. No outcome or win-rate is computed; J7 outcomes are not stored per trade yet.

## How to run
```bash
cd ~/Desktop/Sniper-Office && python3 sniper_office/desk/wallet_watch_demo.py
cd ~/Desktop/Sniper-Office && python3 -m pytest -q tests/services/test_wallet_watch.py
```

## Next (needs OK)
1. Operator OK to wire `ingest` into a service with its own unit, reading the live `j7.db` read-only.
2. Measure J7 roster limits from a logged-in read, then decide on caps.
3. Decide J7-side add/remove (writes to J7 account).
