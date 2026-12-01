# Omo paper cycle

Omo is a continuous autonomous researcher and paper investor, not only a cycle producer. The long-term objective and
the boundaries on that autonomy are in `docs/OMO-CHARTER.md`. The pipeline is one input to that standing entity.




The host polls every 30 seconds by default for a new armed/watch J7 buy, accepted story match, or token from DexScreener's latest boosts/profiles that passes the upstream screen. It establishes a baseline on first startup and batches new events for 60 seconds. Events and cycle claims survive restarts. `interval_s` is an optional heartbeat and defaults off. Cycles never overlap. The filler continues managing exits independently. On startup the journal marks any interrupted cycle `aborted` with reason `service_restarted`. The journal does not replay old model decisions after restart.

Sources are the vendored `pipeline.server.ts` and `omo-brain.server.ts` at `48a86f9`. The MIT notice is in `omo_prompt.py`.



A parse failure allows one additional format-only model attempt using the same evidence and normal quota admission. The cycle records both attempts and their cost. Parse diagnostics retain a bounded punctuation-only sample and an error offset where available.

An exact-pool stalking verdict with entry and invalidation conditions starts a follow-up watch. Up to eight remain active. Each is due after 150 seconds and expires after one hour. A check sends only that coin's fresh sheet and prior verdict to Opus in an 8 KiB package. Cycles share one model path, so a check waits if another cycle is running. A pass or accepted paper order ends the watch. The cycle journal records each check and its cost.
