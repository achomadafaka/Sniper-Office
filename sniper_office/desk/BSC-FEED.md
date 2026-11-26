# Four.Meme paper scanner

## Source comparison

- Sniper `sniper/services/memecoin_bsc_fast_lane.py` binds chain 56, mint, exact PancakeSwap pair and reserve or receipt state. `our_pair`, `_pair_state` and `_quote_of` preserve the actual pool and quote asset. The Office keeps those same identity boundaries and reads the price for the specific BSC pair, through its existing DexScreener read path.
- Sniper `sniper/services/memecoin_bsc_relay_prebuy.py` reads candidate V2 reserves and decimals at one common block, then prepares a funded execution. The Office reuses the same-block observation principle for holder replay and supply reconciliation. It uses neither the funded executor nor relay APIs.
- Sniper's `data/memecoin_bsc_v2_live.db` stores `heads`, `pools`, `swaps`, `syncs`, `sync_sources`, `quote`, and V3 and hop evidence. It is a DEX tape, with no Four.Meme launch-registration table. The Office uses the existing Four.Meme manager decoder (`services/creator/venue_watch.py`) for launch facts.

## Operation

- Unit template is `office-bsc-feed.service` in this directory. Use the desk-feed JSON config, with `bsc_creator_env_file` set to the existing `run/config/creator.env` and `bsc_book_policy` pointing at the same nested paper policy Scout uses. The scanner accepts only the two documented keyless BSC hosts currently configured, root HTTPS endpoints without credentials or parameters. It reads only chain ID, headers, logs and a fixed ERC-20 supply call. Calls are paced and rate-limited hosts back off.
- An independent block cursor scans up to 80 blocks per pass, at depth 16, preserving gaps on RPC failure. Four.Meme create logs are decoded by official emitter and event topic, then bound to the hash and exact transaction index in the canonical block. New launches wait for a DexScreener pair within the discovery window. A pre-pool launch or a failed safety check stays a visible SKIP; there is no direct curve fill.
- Each eligible holder witness replays up to 640 blocks and 5,000 ERC-20 Transfer logs, verifies a nonnegative supply-reconciled distribution at the same read cut, and reports concentration and the exact pool share. Bounded failures are unknown. The scanner refreshes one recent PASS holder snapshot per cycle. An older launch outside the supported replay or a stale snapshot can still be refused by the holder rail.
- The paper order and fill engine enforce the shared rug rails and dynamic creator/observed-wallet blacklist. BSC inclusion comes from exact Four.Meme creator and observed holder evidence. BSC funder, bundle and other venues are outside this scanner's coverage. A configured bundle rail treats missing evidence as unknown. No Solana addresses or RPC are used for the BSC holder decision.
- The paper drawer uses the original Fomo address and a separate exact DexScreener BSC pair link. WBNB reserves are labeled separately from SOL.

## Replay proof

SpaceXCoin `0x24cad4c41aac46e794a6029c6b4879b11a2cffff` replayed into an isolated desk database from `discovery-000135854531.json`. The public RPC bound the Four.Meme creation to block 135854545, tx `0x030cb1ead2d4e7b8c2bc5c04b0875b3c30d9d071feda0fa7abda7e9647e566d9`, log 796, at 2026-11-26 13:27:11 UTC. The exact PancakeSwap pair was `0xae8d8db6c860a999017865c426c167f48c970305`. The replay wrote one BSC ticket, `SKIP rug_rail:liquidity_usd`, on $14,960.18 of replay-time liquidity versus the $20,000 floor. That quote is not a price witness at creation. Offline fixtures cover a qualifying PASS and ensure the paper pricer rejects an identically addressed pair on another chain.
