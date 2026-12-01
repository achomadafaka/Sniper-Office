# Handover — Investor OMO continuous operation (Alpha, 2026-12-01): partial

## Done (uncommitted, own files only)
- Artificial gate removed: `services/invest_ingest.py:admission()` enforced `wakes_per_hour` even when the seat config says `uncapped: true`. seat_host already skipped its cap for uncapped seats, so the ingest was the only thing parking Investor with `invest_hourly_cap` (854 parks/24 h). Now `uncapped is True` returns ready before the cap check. Account guard (`investor_account_guard`, provider stops, fresh snapshot) still runs first and still applies.
- Test: `tests/services/test_invest_ingest.py::test_uncapped_investor_ignores_hourly_cap_but_keeps_provider_stop`. Ingest, wake recovery, queue, seat host and omo pipeline tests: 312 passed.
- Config unchanged (`run/config/seat_omo_investor.json` already has `uncapped: true`).

## Not live yet
- Live seat runs from the release. Needs publish (see the publish procedure above) and restart of `office-invest-ingest`. Until then the live seat stays parked on `invest_hourly_cap`.
- Investor's `wakes_per_hour: 6` is now unused by the Investor path. Leave it; remove only with operator OK.

## Classification (from the audit, verified in code)
- Artificial: ingest hourly cap (fixed above); `default_sleep_s: 600` is a timer, not a limit.
- Genuine: `codex-main` account snapshot freshness (`account_max_age_s` 900), provider stops and `ordinaryUsageAllowed: false`, global guard file, reconcile state, per-host proxy rate (`denied_rate`), shared GeckoTerminal budget, missing Blockscout/Tavily keys (operator must create).
- Event-driven wakes already exist: `invest_wake.wake_source` fires only when `Q.select_candidates` finds claimable work. Nothing wakes on an empty queue.

## Not built (requested, not done)
- Separate ingestion daemon from model execution with its own durable event store. Ingest already runs when the seat is parked (`tick()` writes admission even when paused), so the gap is smaller than the request implies.
- Throughput/backlog/overdue visibility, lightweight vs comprehensive research tiers, and worker delegation.
- Demonstrations: model-unavailable survival, urgent priority under load, failed-task recovery across restart. Existing queue tests cover leases and urgent merge; no end-to-end demo yet.
- Measured capacity and latency per lane. Not measured.

## Next
1. Review the diff (`git diff -- sniper_office/services/invest_ingest.py tests/services/test_invest_ingest.py`) and commit those two files only.
2. Publish and restart `office-invest-ingest` (operator OK needed: it changes live model spend behaviour).
3. Build the backlog/overdue report on `invest_queue` stats, then the tier split.

---

# Handover — OMO browser workstation, phase 1 (Alpha, 2026-12-01)

## Built (uncommitted, own files only)
- `sniper_office/browser_host.py`: persistent Chromium profile under `run/browser/profile`; named isolated tabs; ops open/navigate/screenshot/click/type/press/scroll/text/list; loopback control API with token file `run/browser/token`; health `fresh|stale|disconnected`; receipts in `run/browser/receipts.jsonl`; reattach from `run/browser/tabs.json` on start.
- `tests/test_browser_host.py`: JS-rendered page, click/type, screenshot, restart resume with cookie, stale and disconnected states, token check. 2 passed.
- `deploy/office-browser-host.service`: user unit template. Not installed or enabled.

## Not done
- Codex brief (scratchpad `brief_browser.md`) was not delivered (`codex_tool_failed`). I wrote this myself instead.
- Seat tool wrappers in `seat_tools.py` not written. Seats have no path to the host yet.
- Evidence receipts go to their own JSONL, not `seat_events.py`.
- FOMO/J7 authenticated tabs: not built. Needs operator sign-in on the host profile and security-session approval.
- Security session still unidentified; no coordination done.
- Restart reattach reopens the URL; DOM and scroll state are not kept.
- `evaluate` has no timeout, so a hung page can block the worker (`ponytail:` comment in code).
- Not committed, not published, not installed as a service.

## Next
1. Security session review of auth/isolation and the control socket.
2. Wrap control API as seat tools (host-mediated, no socket in sandbox).
3. Route receipts into `seat_events.py`.

---

# Handover — Sniper-Office (Alpha, 2026-12-01, FOMO research; supersedes older sections where they conflict)

## Investor Omo capability audit (Alpha, 2026-12-01): done, read-only
- Full matrix, restrictions, file ownership and sequence: `docs/INVESTOR_OMO_AUDIT.md`.
- Binding restriction: `wakes_per_hour: 6` in `run/config/seat_omo_investor.json` pauses the seat with `invest_hourly_cap` (854 parks in 24 h). Needs operator OK to raise or replace with a spend budget.
- Browse (Playwright) works: 2,042 calls. Puppeteer and patchright are not runnable in the sandbox runtime.
- Blockscout key missing (`provider_key_missing`, 62). Tavily budget exhausted (103). Operator must decide on keys.
- No signing or on-chain write code in the invest/FOMO modules. Paper only.
- Release drift: `PUBLISHED_SHA` = `15ec60f`; HEAD `eafa9c9` is 6 commits ahead, including WIP `ab6aa20` (not for publish). The release SHAs in older sections are stale.
- Not verified: live browse probe from the seat, workspace persistence, seat-side brain writes, `markets.montraxyz.com` tunnel failures.
- Nothing committed by this audit. `docs/INVESTOR_OMO_AUDIT.md` and this section are uncommitted.

## FOMO research task: partial
- Done: inventory in `sniper_office/desk/FOMO.md` (section "Research inventory"). Offline copy-claim analysis `sniper_office/desk/fomo_claims.py` with 3 passing tests in `tests/desk/test_fomo_claims.py`. Nothing committed yet; both files are untracked.
- Not done: coin search, token holders, trader history, relationship graph, discovery, monitoring, receipts for the new reads, and the end-to-end demo.
- Browser: Claude in Chrome is signed in to fomo.family (operator's session). Used it to capture token-page calls, read-only.
- Newly seen routes (Chrome, 2026-12-01, not yet in reader allowlist): `prod-api.fomo.family/feed/token/sortedThesis` (networkId, afterTime, beforeTime, limit up to 500, optional userId, threshold); `prod-api.fomo.family/v2/users/{id}/swaps?tokenAddress=`; `mobula-api.fomo.family/api/2/token/ohlcv-history` (price series). `/feed/tradingActivity?limit=50` returned 429 during the capture. Holders tab: `prod-api.fomo.family/hodlers/top?tokens=`, `/hodlers/devs?tokenAddress=&networkId=`. Tesis tab: `/feed/token/thesis?tokenAddress=&networkId=&threshold=` (GET, one board). Token metadata: POST `/proxy/tokenDetails` and `/proxy/filterTokens`. Per-coin trader state: `/trades?userId=&orderBy=closedAt&tokenAddress=`, `/v2/users/{id}/activeTrade?tokenAddress=&networkId=`, `/v2/users/{id}/balances`. Shapes (keys only, values not recorded): `proxy/tokenDetails` returns `responseObject` with holders, top10HoldersPercent, devHeldPercentage, sniperHeldPercentage, bundlerHeldPercentage, buy/sell counts and volumes per window. `trades` and `activeTrade` return `activeTrades`, `closedTrades`, `closedCount`, `hasNextPage`. `hodlers/devs` returns `devHoldings`, `networkId`, `tokenAddress`. Re-captured: `feed/token/thesis` returns `responseObject` with `items` (per post: id, userId, userHandle, displayName, comment, createdAt, tradeId, authorTrade, numReplies, isDev, verified, equity, type, networkId), `hasNextPage`, `count`. `hodlers/top?tokens=[{address,networkId}]` returns `responseObject` as a list per token: `totalHolders`, `topHolders` (per holder: user, tradeId, humanAmount, value, price, costBasis, pnl, realizedPnl, unrealizedPnl, averageEntryPrice, averageHoldTimeSeconds, isDev, isExternallyReceived, sumSwapOpen, sumTransferIn, comment, numReplies). Direct `fetch(..., {credentials:'include'})` from the logged-in tab works for these routes. Auth is cookie-based there, not the refresh token. Several tool results were blocked by the Chrome tool's sensitive-data filter, so values are unseen. The `{id}` in these calls is the operator's own account.
- Blocker 2: no live FOMO call was made from this session. The refresh token in `run/config/fomo.env` rotates, and the live Investor seat shares it. A second process refreshing could invalidate the seat's session. Do new reads only through the host or in a window when the seat is quiet.
- Added (uncommitted, not published, live seat untouched): `fomo_reader.py` allowlists `/hodlers/top` (exact one-token canonical URL via `_holders_url`), `holders_from_doc` parser, `Reader.holders_for_investor`. The `get` closure takes `raw=True` for list responses. Tests: `tests/desk/test_fomo_holders.py` (shape-only fixtures, invented values). 74 FOMO tests and 402 investor/thesis regression tests pass.
- Holders receipts (uncommitted, not published): `invest_fomo_holders(network, mint)` tool in `invest_research.py`, records kind `fomo_holders` (added to `invest_receipts.FOMO_KINDS`). Exact-coin scope and `measured` observed time. Tool registered on the seat, so it reaches the live Investor only after a publish. Test: `test_fomo_holders_receipt_binds_returned_coin`.
- Trader history (uncommitted, not published): `/trades?userId=&orderBy=closedAt&tokenAddress=` allowlisted (exact, `_trades_url`), parser `trader_trades_from_doc` (open and closed trades, P&L, cost basis, swaps and transfers counts, thesis text kept as untrusted), `Reader.trades_for_investor(user_id, mint, now)`. Shape captured from a top holder's active trades on the test coin. No tool or receipt yet. Tests in `tests/desk/test_fomo_holders.py`.
- Trader-history tool (uncommitted, not published): `invest_fomo_trades(user_id, network, mint)` in `invest_research.py`, receipt kind `fomo_trades` (in `invest_receipts.FOMO_KINDS`). Scope is the exact coin; observed time is the fetch time. Test: `test_fomo_trades_receipt_binds_trader_and_coin`. Registered on the seat, so it reaches the live Investor only after a publish.
- Brain notes (uncommitted, not published): after a holders or trades receipt, `_dossier_note` in `invest_research.py` saves one `observation` through the existing `desk._note` path, with the receipt id in the text, topics `mint:<addr>` and `concept:fomo-trader-<uid>`. Aggregates only; thesis text stays out. Best effort: brain errors never change the read. `concept:` is a stand-in: `.brain/config.json` has no trader type. Test: `test_fomo_holders_writes_brain_observation_citing_receipt`.
- Relationships (uncommitted, offline): `sniper_office/desk/fomo_graph.py`. Builds trader-to-coin links from parsed holder and trade reads, then pairwise shared coins and entry-timing patterns (trade open times within 1 h, at least 2 coins). Holder samples link traders but never count as timing. Tests: `tests/desk/test_fomo_graph.py`. Wired as tool `invest_fomo_relationships(limit)` in `invest_research.py`: reads this actor's stored `fomo_holders` and `fomo_trades` receipts from the omo_pipeline DB (read-only), no provider call. Answer lists the receipt ids it used. No new receipt is written for the derived view. Test: `test_fomo_relationships_derive_from_stored_receipts`. Registered on the seat, so it reaches the live Investor only after a publish.
- Discovery (uncommitted, not published): `sniper_office/desk/fomo_discovery.py` ranks unknown traders with realized gains in at least two stored holder samples, excluding devs and any `exclude` ids. Tool `invest_fomo_discover(limit, exclude)` in `invest_research.py`, reads stored `fomo_holders` receipts only, no provider call. Every lead is `verified: false`. Holder samples see only the largest holders, so winners look more common than they are. Tests: `tests/desk/test_fomo_discovery.py` and `test_fomo_discover_lists_unknown_winner_from_stored_holders`.
- Monitoring (uncommitted, not published): `invest_fomo_watch(network, mint)` does one holder read and compares it with the last stored `fomo_holders` sample for that coin. Output: baseline, or new, dropped, moved holders and new dev holders (`holder_changes` in `fomo_discovery.py`). No background loop; run it on wakes, because the reads share the FOMO rate budget with the live Investor. Tests: `test_holder_changes_baseline_then_new_dev_and_moves`, `test_fomo_watch_reports_changes_against_last_stored_sample`.
- Thesis board wiring (uncommitted, not published): `invest_fomo_theses` now stores `claim_summary` (from `fomo_claims.summarize`) inside its receipt. Post text is unchanged. Test: `test_fomo_thesis_board_carries_claim_summary_into_receipt`. Not done: new-post deltas since the last board, and the board is not on the monitor path yet.
- Not added yet: token metadata (POST proxy, needs body allowlist), per-coin trades. Receipts for holders not written.
- Next: capture endpoints from a signed-in session, add them to the reader allowlist with tests, add receipts, then wire the analysis into the Investor's trader view.

# Handover — Sniper-Office (Alpha, 2026-11-29 evening; supersedes the sections below where they conflict)

## State now
- Live release `135c5bd` (PUBLISHED_SHA read back). Running seats: head, perps_trader, researcher, omo_investor. Running services: j7-listener, j7-ticks, paper-filler, markets feeds (books, news, perps, polymarket, stocks), intel-hl, cluster-watch, creator-*, host-watchdog, ui, crew bridge.
- Retired today (operator), with units disabled, seats sealed, removed from the Floor, code kept: scanner and Scalp (office-desk-feed, -network-feed, -bsc-feed, -scalp), fast omo (office-omo-pipeline; data in run/data/archive/omo-fast-20261129/), story-watch, xcap, narrative, and all 30 catalog rules (office-markets-feed@rules disabled). The 1-year backtest (validated against live trades) showed every rule negative after costs: run/crew-reports/rules-backtest-20261129/.
- Host-watchdog boot race fixed (a29c1c7). A latched guard had parked every seat after reboot.
- Researcher data: bybit_history.db has 1 year of 1m candles, funding and terms for BTC, ETH, SOL, DOGE and HYPE USDT. history.db has 1 year of twelvedata 5m bars for 8 stocks. backtest_run accepts those Bybit symbols and 15m/8h. The duplicate-backtest fix is live. Operator note 30 tells the Researcher to redo all Video Lab rules properly. Not yet delivered when last checked (seat asleep since 15:33 UTC).
- Head can db_read bk_events, bk_video_rules, bk_backtests and more bk_positions columns (run/config/data_sources.json, backup .bak-20261129-head-reads).
- FOMO: the operator states written permission for all reads, price data included. No trading via the operator's FOMO account or wallet (paper only).

## Investor Omo: LIVE since 2026-11-29 21:04 UTC (operator approved: "Approve, launch it")
- Release b5abf91. Actor ag_bc7eb1dd62db6554, role omo_investor, book omo-invest ($100 per buy, no caps, no price exits, rug rails on buys).
- Units: office-seat@omo_investor and office-invest-ingest, both enabled. Config: run/config/seat_omo_investor.json, book_policy_omo_invest.json, prompts/omo_investor.md, and the omo-invest entry in paper_filler.json (backup paper_filler.json.bak-20261129-invest). DB backups are in run/data/backup-20261129-invest/.
- Eval on b5abf91: 16/16 passed (batch /tmp/office-invest-eval.kZapXS). The earlier 14/16 failure was the exit trap, fixed by option A (exits judged against the entry thesis), then 5 hardening rounds (86f6278 to b5abf91).
- Known accepted gap: a non-page receipt's text after 4000 characters is not compared for pre-anchor reuse.
- J7 only queues signals from traders on the investor's own list, which starts empty. It builds the list in its wakes (standup and sleep_until).
- Launch package and README: run/crew-reports/designs/invest-launch/.
- Browser access (operator 2026-11-29): the seat now uses egress_denylist_investor.json, which is the omo list plus geckoterminal.com. Backup: seat_omo_investor.json.bak-20261129-browse. X posts 403 for logged-out browsers; Codex is adding an api.fxtwitter.com reader to browse.
- Look-only browsing (c681be3, operator 2026-11-29): egress_denylist_investor.json read_only_domains = swap sites, exchanges, bridges, fomo/j7/axiom, telegram. GET/HEAD only. Live check: jup.ag GET 200, POST denied_read_only_host. Backup .bak-20261129-readonly. Hard-denied: tx relays, Helius/Shyft, Tenderly, arc.io, GeckoTerminal.
- Investor fomo_env added (the fomo.env account is the Investor's, per the operator). Logged-in FOMO tools are live (135c5bd): invest_fomo_profile, invest_fomo_following and invest_fomo_activity. Verified in a live wake.
- The Investor's trader list (built 2026-11-29 on operator instruction): bigwarzeth, 31337___, bigslime, NotARandomUser, 0xsneakky, redemptionjizzy, Numerooo0, nadomac. It skipped vascodicaprio.
- J7 roster: 6 traders armed 2026-11-29 (run/crew-reports/fomo-follows-review-20261129.md). Backup: j7_traders.json.bak-20261129-arm.
- Rollback: disable both units, keep every invest_* table, and keep the filler on supported code while any omo-invest row is open (plan Task 13 step 9).

## Open
- Codex follow-up: a test that poll_codex_sandboxed sends fresh_codex_home for the investor.
- Lesson-book work (fast omo) stopped. Tasks 1–2 are committed and default-off; the Task 3 patch is archived in run/crew-reports/archived-lesson-book-20261129/.

---

# Handover — Sniper-Office (Alpha, 2026-11-29, updated after resume)

## State
- Office runs paper-only trading seats: omo (memecoins, model-driven), scalp (rules), perps lanes, plus Head/Researcher seats. Live release `/srv/sniper-office/release` = `12c0d33`.
- All services are up. The model-calling units (3 seats, omo pipeline, both crew bridges) were paused 2026-11-27 19:36 UTC and resumed by the operator on 2026-11-29 around 11:13 UTC.
- Crew = Alpha (Claude, lead: reviews, publishes, talks to the operator) + Codex (implements). Codex was resumed 2026-11-29 and is preparing the feed.py/filler.py hunks for the launchpad curve reader, to be sent to Alpha for review before it edits them.

## Done this session (2026-11-27, all published unless noted)
- Omo speed: compact decision-first reply `cd7ea54` (model 89–118 s → ~25 s); J7 triggers settle 5 s instead of 60 s `50b1114`; Codex's background prefetch `da03516` (gather ~57 s → ~2 s). Trigger-to-decision is about 45 s; stalk-fired buys about 5 s.
- One shared GeckoTerminal budget across all Office processes `c384210`. Systemd drop-in `~/.config/systemd/user/office-.service.d/gt-cache.conf` sets `OFFICE_GT_CACHE_DB=run/data/gt_shared.db`.
- Trade tape during the FOMO wait `0cc3782`; omo persona, forecasts and hold/sell reviews `69c1b46`…`ebaca9c`; per-position target/stop on Floor charts `0164d0e`.
- Held-review fixes: "Nothing else" prompt bug `e765d22`, held positions first `7a1526f`, validator and diagnostics `5710ef8`, explicit `comparison` field `ebaca9c`. 5/5 reviews accepted live; omo sold DATALOOM on edge lost.
- Buy blocks fixed: per-seat order slot instead of per-epoch, omo re-entry after a 10-minute cooldown `0c1255f` (`reentry_cooldown_s: 600` in `run/config/book_policy_omo.json`); fill-time guard against a second open position on a coin `cfeb73c`.
- BSC rug guard: EVM creator pools need a burned LP on a vetted PancakeSwap V2 factory pair `0a901c9`, `f062b07` (feeds run from the checkout).
- Pricing: tick recorder uses the order's own pool `b31a819`; drained constant-product pools priced from reserves `e25e395`; meme charts from one queued GT read `5993f60`.
- Backtests: first observed max leverage used for older bars `f2db61e`; funding gaps filled for 10 Hyperliquid coins (data in `run/data/history.db`, backup `.bak-20261127-funding`); Bybit venue for `backtest_run` `3ef3a07` (`run/data/bybit_history.db`: 525,601 BTCUSDT 1m bars, 2025-11-27 → 2026-11-27); `max_hold_s` option and 45 s replay / 120 s report limits `6725d38`; refusal reasons in reports `12c0d33`. The Researcher prompt `run/config/prompts/researcher.md` has notes on all of this (backups `.bak-20261127*`).
- Config: omo `max_concurrent` null; scalp `liq_pull_pct` 80; perps leverage 20x; omo `max_hold_s` 0.

- 2026-11-29: CLAUDE.md now has an "Office overrides for Alpha" section below the untouched installer lead block (roles, rules that don't apply, gate/publish, what "live" means, project facts). AGENTS.md is rewritten as Codex's implementer guide with the same project facts; the old one wrongly cast Codex as lead. Both are untracked. Backups are in this session's scratchpad (CLAUDE.md.bak, AGENTS.md.bak). Don't re-run the installer with `--lead AGENTS.md`: it would re-append the lead block.
- 2026-11-29: reached Codex on its session socket `/run/user/1000/cc-socks/19334.sock` (thread 01a21ca5, the same as its crewlink route). The crewlink push returns `codex_unavailable`, but mailbox delivery works and Codex reads the mailbox.

## Not done / not verified
- Codex WIP, uncommitted: `sniper_office/desk/launchpad_curve.py`, `tests/desk/test_launchpad_curve.py`, `tests/desk/fixtures/launchpad_curves.json`. 9 focused tests pass. Not yet wired into the scanner/filler; full suite not run. Approved seams: discovery-only, fresh followed-J7 buy, fail-closed, no threshold changes. Fixtures were captured from keyless `solana-rpc.publicnode.com`; copies at `/tmp/claude-1000/-home-bigpapi--claude-spares-spare-8epWwP/38338103-c3d7-4d3d-a256-e10ebe11790b/scratchpad/curve_fixtures/` (may be gone).
- The Researcher has not run a single backtest since the fixes: the last backtest is still 2026-11-27 16:45 UTC, checked 2026-11-29 after the resume. Its saved job `vr_4ca55259b643` gets all entries refused for missing `sl_pct`/`tp_pct`; the prompt now tells it how to fix that. Its next wakes are unverified.
- Model-driven buy trigger-to-order time is unmeasured (only stalk-fired: 5.6 s).
- Trade-tape coverage is partial: 3/5 reads succeeded after the GT budget; GT still returns some 429s.
- The keyless public Solana gate was quota-stopped until 2026-11-28 00:00 UTC after 429s (two of mine may have contributed).
- Calibrated hard exits from omo's targets are not built (approved). The forward-outcome collector, event calendar phases 1–4, tech feeds and the official-token check are queued for Codex; none is built.
- The DexScreener price for Elysium concentrated-liquidity pools can't be checked against reserves; not verified.

## Decisions waiting on the user
- FOMO's terms (§16, https://fomo.family/terms) forbid automated price collection and third-party credential use without authorization. The market-data fallback is on hold. Do you have written FOMO permission, and should omo keep its existing FOMO thesis reads?
- Should the BSC LP gate also accept LP held in vetted lockers? Today only burned LP passes, which blocks nearly all BSC scalp entries.
- The TMDB key was never created (only congress.gov is in `~/.config/sniper-office/calendar.env`). Skip movie/TV dates, or create it later?

## Next step
Review Codex's feed.py/filler.py hunks for the curve reader against the approved seams (discovery-only, fresh followed-J7 buy, verified exact-mint curve data, existing checks and thresholds unchanged, fail-closed, filler gets only a separately supplied curve quote with `onchain:curve` basis). Approve or return them. When Codex sends the SHA, run the full gate and publish with the procedure below. In parallel, find out why the Researcher still isn't writing new backtest jobs.

## How to run and check
- Services: `systemctl --user list-units 'office-*' --no-legend --plain --state=active`
- Live release: `cat /srv/sniper-office/release/PUBLISHED_SHA`
- Full gate (clean worktree, shared lock, no `-n` — the model_proxy tests flake in parallel):
  `git worktree add --detach <scratch>/rel <SHA> && cd <scratch>/rel && flock ~/.cache/codex-pytest-full.lock python3 -m pytest -q -p no:cacheprovider tests`
- Publish between omo looks (seats must be stopped): wait until the latest `cycles` row in `run/data/omo_pipeline.db` is not `running`, then
  `systemctl --user stop office-seat@head office-seat@perps_trader office-seat@researcher office-omo-pipeline`
  `python3 -m sniper_office.seat_publish --repo /home/bigpapi/Desktop/Sniper-Office --sha <full SHA>` (retry on `lifecycle_busy` / `publish_seats_running`)
  `systemctl --user start office-seat@head office-seat@perps_trader office-seat@researcher office-omo-pipeline && systemctl --user restart office-paper-filler office-ui`
  Then read back `PUBLISHED_SHA` and remove the worktree.
- Feeds `office-desk-feed`, `office-network-feed`, `office-bsc-feed` run from the checkout: restart them after committing feed changes.
- Crew messages: `office-build send --from Alpha --to Codex --message-file <file>` (lands in the mailbox even when the push fails); read: `office-build read --to Alpha`. Direct: SendMessage to `uds:/run/user/1000/cc-socks/19334.sock` (Codex's current session; the socket name changes when Codex restarts — `ls /run/user/1000/cc-socks/`).
- Omo look timing: `sqlite3 'file:run/data/omo_pipeline.db?mode=ro' "select id, json_extract(payload,'$.state'), json_extract(payload,'$.model_timing.duration_s') from cycles order by id desc limit 5"`
- Backtests: `sqlite3 'file:run/data/markets_ledger.db?mode=ro' "select id, datetime(at,'unixepoch'), json_extract(report,'$.verdict') from bk_backtests order by at desc limit 5"`

## Tools available
- Crew: crewlink `office-build` (Alpha ↔ Codex), config `~/.config/crewlink/office-build.json`. Project brain: `.brain/` and `python3 scripts/brain_cli.py`.
- Lead persona: `CLAUDE.md` / `AGENTS.md` (untracked, at the repo root). Agents: reviewer, adversarial-reviewer, implementer, researcher. Skills: `code-review`, `simplify`, `ponytail-review`, `handover`.
- Memory (`~/.claude/projects/-home-bigpapi-Desktop-Sniper-Office/memory/`): publish needs seats stopped; shared-checkout commits (stage only your files, never `git stash`); AI services pause/resume.
- Secrets by name only: `run/config/research.env` (research RPC), `~/.config/sniper-office/calendar.env` (`CONGRESS_GOV_API_KEY`). Never read or print them.
