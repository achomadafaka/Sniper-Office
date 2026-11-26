# Office cluster evidence and paper blacklist

## Source audit

Reviewed the original Sniper checkout read-only. The Office port does not import it or open its runtime stores.

| Sniper module | What it does | Required evidence |
| --- | --- | --- |
| `sniper/services/memecoin_cluster_service.py` | Runs the local cluster decision service and cache worker. Its funded client checks read age and refuses on timeout, stale data or service failure. It does not identify MEV bundles. | UNIX socket, snapshot/funder store, trusted clock and research RPC provider. |
| `memecoin_cluster_store.py` | Persists snapshot identity, eligible owner balances, funding resolutions and decisions for replay. | Local cluster DB through `sniper/persistence/db_memecoin_cluster.py`. |
| `memecoin_cluster_rpc.py` | Resolves top token accounts to owners, classifies program-owned exclusions and traces the first incoming native transfer or account funding. Desk mode can use a bounded-history and provider Funded By fallback. Its known-funder catalogue exempts shared infrastructure. | Largest token accounts, batched account reads, history pages and parsed transactions. The Funded By fallback is proprietary and is outside this port. |
| `memecoin_cluster_admission.py` | Groups owners by funder, weights groups by attempted holder supply and checks exact integer thresholds. Desk options support a thin book and a conservative upper bound for unresolved supply. | Frozen eligible owner book, balances, funder evidence and deadline. No launch-slot purchase detector here. |
| `memecoin_desk_cluster.py` | Processes producer tickets off path, paces and accounts for research calls, and emits a ticket/hash-bound pass, kill or unknown record. | Candidate emission files, research RPC, saved snapshots, request budgets and clock. |
| `memecoin_known_group_tail.py` / `memecoin_known_group_canary.py` | Follow known root-to-relay-to-developer payments, verify a PumpSwap launch and freeze its funded members. The canary grades that provenance under its own policy. The three approved roots are membership seeds, not a general blacklist or a creator rug count. | Raw confirmed transaction tail with explicit ordering, funding and initialization proof, watch membership, capture health, reserves/FX/fees. The Office imports only the three source-pinned public roots, as funders. |
| `memecoin_entry_trace.py` | Measures and persists attempt and substage timing from immutable entry traces. | Existing attempt events plus monotonic and UTC clocks. It is instrumentation. |
| `memecoin_risk.py` | Evaluates funded bankroll, exposure, concurrency, age and contract controls. | Effective policy, funded state and reservations. No funded control is used by the Office observer. |
| `memecoin_desk_dump_group.py` | Discovers recurring sellers from delimited sell bursts, then compares their overlap with early buyers. It distinguishes same-slot dumps from a persistent known buyer pattern. | Gap-aware ordered swap tape and point-in-time pre-swap price, reserves, actors and receipts. It cannot be reproduced from pair-provider candles or a recent RPC slice. |

## Office operation

- Run the optional `office-cluster-watch.service` from this directory with the existing Office desk-feed JSON config. Its new `cluster_watch_db` path defaults beside `desk_db`. Use the same path for Scout and the paper filler. The observer has a one-writer lock, one pool per cycle and a separate shared pace/cache DB. It watches recent desk passes and, on alternating cycles when no reserve check is due, recent Solana J7 buys. It uses the public Solana RPC with fixed read methods, bounded calls and request deadlines. It reads no credential files.
- `cluster_check(mint, pool)` reads an exact stored Solana pool and mint. Only Scout can use this tool. It shows shared direct funders in a small top-account sample. Pool creator comes from the validated PumpSwap pool account, and prior launches and reserve depletion counts come only from other mints observed by this collector.
- `bundled_pct` measures distinct buyers' observable net acquisitions from the exact vaults in the pool initialization slot, as a percentage of observed mint supply. It requires the initialization to be present, the full bounded slot to fit and the relevant transactions to be readable. Initialization transaction internals are outside the proxy. An old or busy pool, unsupported venue or incomplete read leaves it unknown. Same-slot overlap proves neither common control nor a Jito bundle. No extra request is made at paper admission for this metric.
- A drain requires a finalized exact WSOL vault seen at 10 SOL or more, followed by at most 0.01 SOL at two distinct later finalized slots with no observed recovery. The store adds its observed on-curve pool creator, that creator's identified direct funder and up to two shared sample funders, excluding documented shared infrastructure. A dated reason includes mint, pool and slot evidence. The store can also hold reviewed wallet rows. A verified reserve depletion is a paper safety event, and can be legitimate.
- Normal holder counts and J7 evidence collection reuse the public reader. J7 resolves the exact pair and runs the existing holder checks against keyless RPC, carrying the market snapshot (liquidity and volume/mcap inputs) and holder concentration into the hard rails. Unique owners with a positive balance are counted from the SPL Token program's mint-filtered accounts. Missing or refused responses and unsupported Token-2022 counts are unknown.
- Per-book `rug_rails.bundled_pct_max` sets the bundle ceiling. If enabled, the existing rail treats a missing measurement as unknown and refuses the order. Validate the applicable cohort before enabling it since public RPC rarely retains the full first-slot window for busy pools. The observer and paper hooks need to be installed as part of the Office publish.

### Holder-count rollout and 50-ticket check

The holder counter supports both SPL Token programs, including initialized Token-2022 accounts with extensions. It counts distinct owners of positive balances. Three keyless routes are tried in order within five seconds: Solana's public mainnet-beta endpoint, PublicNode, then Ankr. A provider refusal stops that provider for the cooldown, while a second provider can still answer. Small, timed cache records are shared in `holder_counts.db` beside `cluster_watch_db`. Successes are reusable for 90 seconds, misses for 12 seconds. Every new Solana PASS ticket is stamped before publication with `holder_count_version=2`, observation time, source and count or typed reason. SKIP rows use no holder-count quota.

Record the last pre-publish PASS row ID. After publishing, run the read-only cohort view:

```sh
python3 -m sniper_office.desk.cluster_watch --config run/config/desk_feed.json --holder-cohort-after LAST_PRE_PUBLISH_ID
```

Wait until `n=50` and use `known/50`. The view includes missing version fields as failures, so it cannot accidentally report only the rows with counts. A fresh successful snapshot does not establish that a mint passes the minimum holder rail.
