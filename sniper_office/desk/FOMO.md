# Omo and Scout FOMO reader

Opt in by appending `sniper_office.desk.fomo_reader` to the trusted Omo or Scout seat's `plugins` and setting `fomo_env` to the absolute path of `run/config/fomo.env`. The host owns that regular file, with mode 0600. Use a single unquoted `FOMO_PRIVY_REFRESH_TOKEN=...` assignment. Keep the file and its directory outside every seat workspace. A rotated token is written back by atomic replacement. The Scout and Omo hosts may share the same absolute credential path under the same host account. Set `fomo_env` in both host configs. The adjacent private `.rate` file serializes refresh and provider calls across both processes. Seat-facing tools verify the current roster role matches the configured Omo or Scout role.

`fomo_theses(mint, network="solana")` requires a recent verified Office seal with a passing rug gate for the exact network and mint, calling actor, and current epoch. The lookback is 120 seconds. The provider call uses its fixed read URL and the pinned Privy exchange. The host makes at most one thesis request per ten seconds, starts a one-minute backoff on a rate limit, and keeps successful responses in memory for up to a minute. A provider rejection is surfaced as unavailable.

Results report the provider's author, thesis text, position size, realized and unrealized P&L, and post time. Missing values remain null. Results are provider observations and can include untrusted text. A known empty feed is distinct from an unknown or refused read. The reader uses no signing or execution endpoints. It does not participate in entry or exit decisions.

## Office crowd heat

`fomo_heat_inputs(mint, network="solana")` reports the sampled thesis count, distinct case-folded author names, total reported position USD, median reported P&L percentage and age of the newest dated thesis. Exposure and P&L use one latest sampled row per identifiable author. Coverage counts show how many authors contributed to each aggregate. The provider response is capped at ten rows. These figures describe that sample.

The interactive seat's order host computes a score after a current rug pass on the requested network. The Office heuristic sums these components and rounds to the nearest integer:

- `min(12, 3 × thesis count)`
- `min(38, 6 × distinct authors)`
- `min(20, 5 × log10(1 + total position USD))`
- `clamp((median P&L percent + 20) / 4, 0, 15)`
- `15 × max(0, 1 − newest age in seconds / 3600)`

A verified empty feed scores zero. Unavailable reads and nonempty samples missing recency or lacking exposure or P&L coverage for any identifiable author leave heat unknown. The seat score is evidence. Omo order admission uses the entry and rug rules, and the host pipeline model receives thesis facts from the existing sample.


FOMO's public spot client maps Solana to 1399811149, BNB Chain to 56 (Office `bsc`, accepts `bnb`), Base to 8453, Ethereum to 1, Monad to 143, Robinhood Chain to 4663, Arc to 5042, and Elysium to 99901. The reader uses that ID in the thesis URL and chain header. The spot list establishes the routing IDs. Thesis availability still depends on the authenticated endpoint and the sample for each mint. Cache and rug-pass evidence are chain-bound. Unmapped chains return `unsupported_network`; upstream failures on mapped chains remain unknown.
