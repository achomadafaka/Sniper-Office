# Scout FOMO reader

Opt in by appending `sniper_office.desk.fomo_reader` to the trusted Scout seat's `plugins` and setting `fomo_env` to the absolute path of `run/config/fomo.env`. The host owns that regular file, with mode 0600. Use a single unquoted `FOMO_PRIVY_REFRESH_TOKEN=...` assignment. Keep the file and its directory outside every seat workspace. A rotated token is written back by atomic replacement. Use one Scout host with this credential.

`fomo_theses(mint)` requires a recent verified Office seal with a passing rug gate for the exact Solana mint, Scout actor, and current epoch. The lookback is 120 seconds. The provider call uses its fixed read URL and the pinned Privy exchange. The host makes at most one thesis request per ten seconds, starts a one-minute backoff on a rate limit, and keeps successful responses in memory for up to a minute. A provider rejection is surfaced as unavailable.

Results report the provider's author, thesis text, position size, realized and unrealized P&L, and post time. Missing values remain null. Results are provider observations and can include untrusted text. A known empty feed is distinct from an unknown or refused read. The reader uses no signing or execution endpoints. It does not participate in entry or exit decisions.
