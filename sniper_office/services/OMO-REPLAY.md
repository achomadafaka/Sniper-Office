# OMO paper replay evidence

**Recommendation:** Keep the current paper rules. Run the OMO rules in paper
shadow on the same decision-time inputs and quotes before changing Scout's
policy. The historical sources do not support a measured 2×2 comparison.

## Locked rules and cohort

- OMO evaluators at `c85c92f` (base `ab3e44c`), [entry and exit rules](../desk/omo.py). The reduced
  entry comparison uses the liquidity floor, one-hour USD volume, one-hour buy
  versus sell count, and age/change check. It excludes public presence and
  any runtime wallet/account gates. The exit profile is the port's test-bounded
  profile, an overlay on Office paper exits. The four rows below are
  factorial study arms. The runtime gate adds OMO checks after Office rails.
- Office [rug rails](../desk/rugrails.py) retain decision-time USD liquidity and
  24-hour USD volume divided by market cap in the reduced gate. Holder,
  concentration, bundle and blacklist evidence is outside this comparison.
  The baseline exits are the [paper filler rails](../desk/filler.py).
- Match both gates on the same decision-time episode before evaluating exits.
  Mark missing gate inputs as unavailable. Mark a path without a credible
  executable exit as censored. Require independent drain or rug evidence to
  label rug losses. Neither a price decline nor a tape gap provides that label.

## Coverage

| Archive | Observed evidence and limitation |
|---|---|
| `memecoin_ticks.db` | `pool_ticks` returned zero rows. Metadata and other bookkeeping tables remain. |
| `research_price_path_1s.db` | 3,370 coverage segments for 132 mints and 152 signal keys. `signals` returned zero rows. The surviving coverage keys do not reconstruct decision-time anchors. |
| `research_signal_windows_solana.db` | 5,120 readable, non-truncated anchors. 18 anchors across three mints have a prior swap at least one hour back inside a contiguous slot range. None has such evidence for 24 hours. 69 anchors show a swap at least one hour forward within continuous covered slots. These counts certify time coverage only. |
| `research_signal_windows.db` | 2,147 chain-4663 windows. 1,421 have a one-hour pre-window and none has a longer recorded pre-window. Pool metadata describes pool structure; it lacks a contemporaneous 24-hour USD-volume/market-cap snapshot. |
| `memecoin_onchain_volume.db` | The 85 surviving entry-fill states are chain 4663. `pool_features` returned zero rows. Entry reserves do not encode the preceding 24-hour USD volume or market cap. |
| `memecoin_exit_state.db` | Contains post-entry states for historical positions. This is an admitted-position archive and cannot stand in for a shared set of entry-time signals. Future context was excluded. |
| `memecoin_opportunity_insights.db` | 274 Solana sample rows dated August 30. The inspected entry feature schema has flow and reserve counters. Those rows do not supply same-episode October entry snapshots for the Solana signal windows above. |

Reproduce the Solana time-coverage audit from the Office checkout:

```sh
python3 -m sniper_office.services.omo_coverage \
  ../Sniper/data/research_signal_windows_solana.db
```

## Comparable trade outcomes

| Entry gate | Exit policy | Settled n | Win rate | Mean net | Median net | Max drawdown | Rug-loss rate |
|---|---|---:|---|---|---|---|---|
| Office reduced | Office paper | 0 | N/A | N/A | N/A | N/A | N/A |
| Office reduced | OMO overlay | 0 | N/A | N/A | N/A | N/A | N/A |
| OMO reduced | Office paper | 0 | N/A | N/A | N/A | N/A | N/A |
| OMO reduced | OMO overlay | 0 | N/A | N/A | N/A | N/A | N/A |

The paired cohort fails admission for missing entry evidence, principally
the Office 24-hour USD volume-to-cap input. Zero is a count of comparable
settled trades. There are no measured returns or rug losses. No orders reached
an execution replay. The shipped strategy engine is perps-only, so a later
coin comparison also needs a tape adapter using shared Office coin fill and
exit accounting.

For a prospective study, capture immutable decision timestamps, both windows
of USD volume, the contemporaneous market cap and age, buy/sell flow, the
actual pool and quote currency, and next-observation executable quotes and
depth. Freeze both policies and report missing evidence and censored exits
alongside settled statistics. Use independent rug labels and keep a single
token episode from being counted multiple times.
