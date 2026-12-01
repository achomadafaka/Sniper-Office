# Investor Omo capability audit (2026-12-01)

Source of truth for the implementation sessions. Evidence is from the live seat config, the code at HEAD `eafa9c9`, and the office event store (`run/data/office.db`, table `office_v2_events`, actor `ag_bc7eb1dd62db6554`). Reads only. No config, service or release was changed.

Labels: **operational** works and is used. **partial** works with known gaps. **available** registered but not connected or not used. **missing** absent. **blocked** present but stopped by a restriction.

## Headlines

1. **The binding restriction is the wake cap, not the tools.** `run/config/seat_omo_investor.json` has `wakes_per_hour: 6`. `services/invest_ingest.py:admission()` pauses the seat with `invest_hourly_cap` once 6 wakes end in the last hour. Last 24 h: 854 `parked` lifecycle events vs 395 other lifecycle events. It was parked at 2026-12-01 13:29:57 UTC. Config says `uncapped: true`, `absolute_ceiling: 200000`, so the cap contradicts the stated intent (no AI spend constraint). Fix needs an operator OK (`run/config/` is operator-approved).
2. **Browsing works.** 2,042 `browse` calls, 2,338 results with a title. Playwright backend is the working path. Puppeteer and patchright are not runnable in the sandbox runtime today.
3. **No real execution path.** No signing or wallet send code in `desk/invest*.py`, `services/invest*.py`, `desk/investor.py`, `desk/fomo_reader.py` (grep, 0 hits). Paper book only (`ledger_epoch: omo-invest`).
4. **Two keyed providers are dead for the seat.** Blockscout: `provider_key_missing` (62 results). Tavily: `budget_exhausted` / `search_paced` (103 + 52). Keys are not in the audit (agents never open `.env` files).
5. **Published release is behind HEAD.** `/srv/sniper-office/release/PUBLISHED_SHA` = `15ec60f`. HEAD = `eafa9c9`, 6 commits ahead, including `ab6aa20` (WIP, unreviewed, not for publish). HANDOVER still names `b5abf91` / `135c5bd` as live. HANDOVER is stale on this.

## Seat wiring (verified by loading the seat's plugins against its config)

Plugins: `sniper_office.desk`, `sniper_office.desk.investor`. Tool groups: `paper`, `chain`, `market`, `brain`, `copy`, `invest`. Denied: `paper_order`, `paper_exit`, `book_halt`, `feed_filter_set`, `perp_order`, `perp_exit`, `pm_order`, `pm_exit`, `stock_order`, `stock_exit`.

Plugin tools live for this seat (46): 

- **invest (30):** browse, web_search, market_data, signal_read, chain_token_holders, chain_transaction, invest_buy, invest_sell, invest_sell_quote, invest_portfolio, invest_scorecard, invest_candidate_add, invest_queue_claimed, invest_queue_done, invest_queue_renew, invest_claim_history, invest_product_test, invest_token_security, invest_thesis_read, invest_thesis_write, invest_thesis_check, invest_thesis_diff, invest_omo_read, invest_traders_read, invest_trader_observe, invest_trader_set, invest_fomo_profile, invest_fomo_following, invest_fomo_activity, invest_fomo_theses
- **paper (8):** book_policy_read, book_view, candidate_register, decision_record, feed_list, order_review, results_view, sheet_read
- **chain (3):** chain_funding_trace, chain_wallet_history, cluster_check
- **copy (3):** chart_read, position_live, signal_list
- **brain (2):** brain_note, brain_read

Built-in seat tools (`seat_tools.py` `TOOLS`): shell, browse, notify_operator, web_search, db_read, mail_send, mail_sent, mail_read, sleep, request.

Wake sources: 3 (`host.wake_sources`). Panels: none.

## Capability matrix

| Capability | Status | Evidence | Notes |
|---|---|---|---|
| Browse, Playwright (Chromium headless shell) | **operational** | 2,042 calls; 2,338 titled results; `/srv/sniper-office/runtime/browsers/chromium_headless_shell-1255` present; python `playwright` 1.65.2 in runtime | Text only, images/media/fonts blocked, 12,000-char windows with `offset`. |
| Browse, Playwright failures | **partial** | 87 `denied_rate` (proxy per-host rate); 43 `ERR_TUNNEL_CONNECTION_FAILED` (markets.montraxyz.com, 2026-11-30); 136 `output_limit` partials | Tunnel failure cause unverified (proxy allowlist or host). |
| Browse, puppeteer backend | **missing** | `seat_browse.py` raises `node_backend_requires_launcher`; `/srv/sniper-office/runtime/node` absent | `browser_node.cjs` needs `/opt/runtime/node/bin/node`. Staging is in unreviewed WIP `ab6aa20`/`b5d2234`. |
| Browse, patchright backend | **missing** | `import patchright` fails on host | Not in runtime lib tree either (unverified). |
| Chrome MCP / visual computer use | **missing** (by design) | Seat sandbox: `--cap-drop ALL`, `--clearenv`, no display | Keep out unless operator wants a headed sandbox. Playwright covers reads. |
| Shell in sandbox | **operational** | 892 calls | Proxy-mediated network. |
| web_search | **partial** | 738 calls; `budget_exhausted` 103, `search_paced` 52 | Providers tavily, duckduckgo, bing, brave (`search_broker.py`). Shared keyless budget. |
| market_data | **partial** | 661 calls; `no_ticks_in_window` 44; `rate_limited` 37; `unsupported_network` 41 | DexScreener / GeckoTerminal (shared `desk/gt_shared` budget). |
| chain_* (Blockscout etc.) | **partial** | 140 calls; `provider_key_missing` 62 | Key absence is the cause, shown in seat's own thesis text. |
| invest_thesis_read/write/check/diff | **operational** | ~4,000 calls combined | Core loop. Heavy use. |
| invest_queue_* | **operational** | 474 done, 409 claimed, 92 renew | Lease-based work queue. |
| invest_buy / invest_sell / invest_sell_quote | **operational (paper)** | sell quote 200 calls | Paper book `omo-invest` only. |
| invest_portfolio / invest_scorecard | **operational** | 357 / 38 calls | |
| invest_trader_observe / set / read | **operational** | 351 / 8 / 59 | J7 trader list is operator-set (8 traders). |
| invest_token_security | **partial** | 124 calls | Depends on chain/provider keys. |
| invest_product_test | **operational** | 359 calls | Refuses unless identity site is named (`product_test_identity_site_required`). |
| invest_fomo_profile / following / activity / theses | **operational** | 57 / 0 / 14 / 622 | Read-only. Operator states written permission (2026-11-29). FOMO terms §16 concern is a record, not a block. |
| signal_read / signal_list / chart_read / position_live (copy) | **operational** | 919 / 183 / 2 calls | J7 signals. Not verified against live J7 ticks in this audit. |
| cluster_check / chain_wallet_history / chain_funding_trace | **partial** | 2 calls seen for wallet history | Rarely used. |
| brain_read / brain_note | **available** | 9 calls total | `brain` service up (`scripts/brain_cli.py status`: db, rest healthy). Seat use is light. |
| Brain (project, `.brain/`) for the lead | **operational** | `brain status` healthy | Not checked for a seat write path beyond 9 calls. |
| mail_send / mail_read / mail_sent | **operational** | 5 / 2 / 1 calls | Operator and seat roles. |
| notify_operator | **available** | not seen in calls | Pages once an hour per seat. |
| db_read | **operational** | 12 calls | Read-only SELECT over allowed tables. |
| request | **operational** | 1 call | Keys, signing, secrets always refused. |
| sleep / wakes | **blocked** in practice | 854 `parked` in 24 h; cap = 6 wakes/h | See restriction R1. |
| Paper order tools (paper_order, pm_*, perp_*, stock_*) | **blocked** (denied) | `denied_tools` | Intended. Invest book uses its own buy/sell. |
| Signing / wallet / on-chain write | **missing** (intended) | grep, no hits | Paper only. Do not add without operator sign-off. |
| Twelve Data (market history) | **available** | `twelvedata` plugin not in seat plugins | Used by stocks, Researcher. Key by name only. |
| sniper_mcp | **available** | Plugin not in seat plugins | Source-project bridge. Not wired for investor. |
| Markets groups (polymarket, perps, stocks, news) | **available** | Not in seat `tool_groups` | Not needed for memecoin thesis. |
| Researcher backtests (bybit_history.db, history.db) | **available** | Data present (HANDOVER) | Via Researcher seat, not investor. |
| Session persistence (workspace, state) | **unverified** | Workspace at `/var/lib/sniper-office/omo_investor/workspace` is not readable by audit user | `workspace` events: 171 partial. Check from seat side. |
| HANDOVER / context | **partial** | Seat HANDOVER hook (`add_handover_hook`) | Seat-written HANDOVER text is untrusted data. |
| Quota gate | **operational** | `quota_measurement.investor_account_guard` on `codex-main` (wake cap, `account_max_age_s` 900) | Investor ignores weekly quota (memory 2026-11-29). |

## Restrictions

| ID | Restriction | Source | Why it exists | Verdict |
|---|---|---|---|---|
| R1 | `wakes_per_hour: 6` → `invest_hourly_cap` pause | `seat_omo_investor.json`; `invest_ingest.py:552` | Self-set rate cap. Architectural, predates the "no AI spend cap" decision. | **Remove or raise.** Replace with a spend budget or high ceiling (`absolute_ceiling` already 200,000). Operator OK needed. Biggest lever. |
| R2 | Denied paper and perp/pm/stock order tools | `denied_tools` | Scope separation. Only the invest book may trade. | Keep. |
| R3 | Egress denylist (routers, bridges, relays, exchanges, FOMO, J7, Helius/Shyft, Tenderly, Telegram) | `egress_denylist_investor.json` | Security and provider terms. FOMO §16. | Keep the hard list. Read-only list is operator policy; keep. |
| R4 | Read-only (GET/HEAD) on swap, exchange, bridge, FOMO, J7, Telegram hosts | same file | Operator 2026-11-29. | Keep. |
| R5 | Proxy per-host rate (`denied_rate`, 87 hits) | `egress_proxy.py` (`rate_per_min` default 120) | Provider pace. | Keep for shared providers. Investor-only tune is possible but needs a provider check. |
| R6 | Browse text window 12,000 chars and 16 KB wire | `seat_browse.py`, `seat_tools.py` | Context and output safety. | Keep. Pagination via `offset` already exists. |
| R7 | Missing keys for Blockscout, Tavily | `data_sources.json` (names only) | Operator must create keys. Creating accounts needs permission. | Decision for operator. |
| R8 | Thesis quality gates (`bull_change_unexplained`, `work_not_done`, `valuation_multiple_mismatch`, etc.) | `invest_thesis*.py` | Quality control. | Keep. Review only if they cause dead wakes. |
| R9 | Shared GeckoTerminal budget | `desk/gt_shared` | Shared per-IP budget across Office. | Keep. |

## Restrictions that could be removed or replaced

- **R1 (wake cap):** primary. Raise `wakes_per_hour` or replace with a spend budget. Requires operator OK and a backup as `seat_omo_investor.json.bak-YYYYMMDD-<tag>`.
- **Blockscout key (R7):** unlocks chain/security reads. Operator creates key.
- **Puppeteer / patchright backends:** only worth it if Playwright fails on a site class. Stage `browser_node.cjs` runtime first (WIP, review before publish).

## Dependency map

- Seat config → plugins (`desk`, `desk/investor`) → `Host.add_tool` → seat tool list.
- `invest_ingest.admission()` → `quota_measurement` (codex-main) + `host_guard` (`run/data/guard/*.json`) + `quota.db` `quota_wakes`.
- `browse` → `seat_browse.py` → Playwright in `/opt/runtime` → proxy `127.0.0.1:3128` → `egress_proxy.py` (denylist).
- `market_data` / `web_search` → `search_broker.py`, `desk/gt_shared`.
- `invest_fomo_*` → `desk/fomo_reader.py` (read-only, FOMO account).
- Thesis and receipts → `services/invest_thesis.py`, `invest_receipts.py`, `invest_run_audit.py`.
- Events → `office.db` `office_v2_events` (212k rows).

## Reuse, don't rebuild

- `seat_tools.py` `TOOLS` table and `Host.add_tool` plugin API (`plugins.py`).
- `seat_browse.py` (Playwright path) and the egress proxy denylist.
- `services/invest_queue.py` for work leases; `services/invest_thesis.py` for thesis state.
- `desk/gt_shared` for GeckoTerminal.
- `scripts/brain_cli.py` and `.brain/` for shared memory.

## File ownership (for implementation sessions)

- Seat tools and browse: `sniper_office/seat_tools.py`, `seat_browse.py`, `browser_node.cjs` (WIP owner: Codex, unreviewed).
- Investor tools: `sniper_office/desk/investor.py`, `desk/invest_*.py`, `services/invest_*.py`.
- Egress and search: `egress_proxy.py`, `search_broker.py`.
- Config (operator approval): `run/config/seat_omo_investor.json`, `egress_denylist_investor.json`, `data_sources.json`, `prompts/omo_investor.md`.
- Never touch: `.env` files, `run/config/research.env`, `~/.config/sniper-office/calendar.env`.

## Recommended interfaces

- Keep `Host.add_tool(name, description, props, required, handler, group=...)`. Add new tools under the `invest` group only.
- Replace `wakes_per_hour` with a spend-based admission hook in `invest_ingest.admission()`. Keep `absolute_ceiling`.
- Keep `denied_tools` as the only way to remove a tool from a seat.

## Recommended implementation sequence

1. Operator decides R1 (wake cap). This unblocks the seat.
2. Operator creates Blockscout key. Verify `chain_token_holders` and `invest_token_security` return `known`.
3. Verify Tavily budget: confirm pace vs. budget. Adjust `search.json` only with OK.
4. Investigate `ERR_TUNNEL_CONNECTION_FAILED` on `markets.montraxyz.com` (proxy allowlist or site issue).
5. Decide on puppeteer/patchright staging. Only after review of WIP `ab6aa20`.
6. Publish the release that matches HEAD only after review. Update HANDOVER release SHA.

## Unresolved blockers and unverified

- Live browse probe not run by this audit (no seat proxy available to the audit user). Evidence is from event logs.
- Workspace and session persistence unverified (permission denied to `/var/lib/sniper-office/omo_investor/workspace`).
- Brain write path from the seat: 9 calls only.
- Tunnel failure cause unknown.
- HANDOVER release SHA is stale (`b5abf91` named live, `15ec60f` published).

## Scope note

No config, release, service, or commit was changed by this audit. The `docs/` file and HANDOVER section are the only edits.
