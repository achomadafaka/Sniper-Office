# Public network discovery for the paper desk

Run `python3 -m sniper_office.desk.network_feed --config /path/to/network_feed.json`. The checked-in `network_feed.example.json` and `office-network-feed.service` provide templates. Use absolute paths to the existing desk, corrected clock, and book policy when installing the service. The scanner reads the book's nested `policy.rug_rails`. Solana stays on the existing Solana collector with its independent safety and holder checks.

Each configured entry maps the GeckoTerminal `new_pools` network ID to a DexScreener chain ID. Discovery is a recent-pool sample, not a complete launch tape or a meme classifier. The scanner checks the exact base token, chain, and pair in DexScreener. It examines up to two candidates per network turn and leaves 30 seconds between network polls. When several new candidates are available, GeckoTerminal reserve is a scheduling hint only. DexScreener supplies the market values sent to the shared rug rails. Tickets use the normal hard-filter stage and carry source, pair identity, holder evidence and links. A SKIP can be reconsidered in a later observation, without rewriting prior evidence. A PASS keeps its original ticket and can refresh its holder cache while the pool remains in the discovery window.

## Coverage

| Network | GeckoTerminal | DexScreener | Holder evidence |
| --- | --- | --- | --- |
| Kinetiq Elysium | elysium | elysium | EVM chain 99901, public Kinetiq RPC |
| Base | base | base | EVM chain 8453, public Base RPC |
| Ethereum | eth | ethereum | EVM chain 1, public Ethereum RPC |
| BNB Chain | bsc | bsc | EVM chain 56, public BSC RPC. Existing Four.Meme launch scanner remains available. |
| Monad | monad | monad | EVM chain 143, public Monad RPC. |
| HyperEVM | hyperevm | hyperevm | EVM chain 999, public PublicNode RPC. |
| Sui | sui-network | sui | Discovery and exact-pair reads. Holder count is unknown pending a Move counter. |
| Solana | solana | solana | Existing scanner and Solana counter. No duplicate generic collector. |

To add another network, verify both slugs against public responses. For EVM holder coverage, supply the numeric chain ID and a public keyless HTTPS root endpoint. The holder read validates chain ID, checks that the replay starts before deployment, and checks the resulting nonnegative ERC-20 balances against the total supply at the same confirmed block. Replay is bounded by blocks, log and request counts, and a time budget. Older tokens, unavailable historical state, nonstandard transfers and provider refusals can remain unknown. A shared vault or 32-byte pool ID does not provide an independent pool balance, so there is no pool-share witness for it. The active policy still decides whether that unknown blocks entry. Sui and other non-EVM chains besides the existing Solana collector have no holder counter here.

The scanner records observed holder wallets, not common-funder clusters or creators. `network_clusters` can hold independently observed funder, wallets, and bundle evidence keyed by network, mint and pool. `network_blacklist` is keyed by network and address. Store hex addresses in lowercase and preserve case in Move module and type names. Order and fill reads use the same keys. The legacy Solana and BSC stores retain their published behavior. Scout and Omo can call `cluster_check(mint, pool, network)` for the exact pair. An absent cluster observation stays unknown.

DexScreener links identify the exact pair. FOMO spot links are included on supported networks only. Spot-link support is separate from authenticated thesis coverage.
