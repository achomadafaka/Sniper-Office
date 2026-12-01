# Omo and Scout FOMO reader




## Office crowd heat

`fomo_heat_inputs(mint, network="solana")` reports the sampled thesis count, distinct case-folded author names, total reported position USD, median reported P&L percentage and age of the newest dated thesis. Exposure and P&L use one latest sampled row per identifiable author. Coverage counts show how many authors contributed to each aggregate. The provider response is capped at ten rows. These figures describe that sample.


- `min(12, 3 × thesis count)`
- `min(38, 6 × distinct authors)`
- `min(20, 5 × log10(1 + total position USD))`
- `clamp((median P&L percent + 20) / 4, 0, 15)`
- `15 × max(0, 1 − newest age in seconds / 3600)`




## Research inventory (2026-12-01)

Live Investor tools (host-gated, `invest_research.py`): `invest_fomo_theses(network, mint)`, `invest_fomo_profile(handle)`, `invest_fomo_following()`, `invest_fomo_activity(limit<=20)`. Each result is recorded as a receipt (`invest_receipts.FOMO_KINDS`).


Not yet available: coin search by name, token page and holders, trader-on-coin history, cross-trader relationships, discovery of unknown traders. These need endpoints captured from a signed-in FOMO session. Logged-out browsing shows only the landing page.

Offline analysis: `fomo_claims.summarize(theses)` counts independent claims. Copied wording across authors and self-repeats are flagged. Tests: `tests/desk/test_fomo_claims.py`.

