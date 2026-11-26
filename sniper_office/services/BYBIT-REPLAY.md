# Bybit BTCUSDT perpetual research

The Office archive supports keyless public market data for Video Lab rule
`vr_99c48e36feea`. The cache is local to the Office and tool requests only
read it. Choose `venue="bybit"`, `symbols=["BTCUSDT"]`, and
`timeframe="1m"` in `history_read` for native dated closed candles. Add
`dataset="bybit_polls"` to read rolling minute candles at ten-second
boundaries. Poll rows are reconstructed from the Bybit public trades archive.
The response reports coverage and uses UTC epoch seconds. Trades at exactly
the poll time enter the following bucket. The current rolling candle uses the
previous official minute close as its open. A missing seed is marked on the row.

`bybit_rule_replay` uses 14 completed minute closes plus the rolling candle.
The recorded tutorial rule is long only and compares oldest close divided by
latest close minus one against 1%. The model enters on the next ten-second
bucket's first trade, uses a 2% stop and 4% target, and gives the stop priority
when both levels are touched in the same bucket. Default taker fees are 5.5
bps per side, based on Bybit's current published VIP 0 benchmark. Full spread
is an explicit 4 bps assumption. Observed funding is charged at the exchange
settlement timestamp using the prior trade close as a notional proxy. The
paper clip is 100 USDT. Positions open at the end stay open. Exchange event
time does not capture the tutorial client's poll offset, latency, or book depth.

The initial 2026-11-25 UTC dataset has 1,440 native candles, 8,640 ten-second
trade buckets, and three funding settlements. All 1,440 reconstructed minute
OHLCV rows matched the official closed candles. The one-day test run, after
warm-up, finished with one open position and zero settled trades. This is a
coverage smoke test with no settled result to assess.

For more dates, download the corresponding official daily BTCUSDT derivative
trade archive for local use and import it. A date without trades can still
be imported for closed candles and funding by omitting `--trades`.

```sh
python3 -m sniper_office.services.bybit_history run/data/bybit_history.db \
  2026-11-25 --trades /path/to/BTCUSDT2026-11-25.csv.gz
```

- [Bybit public trade archives](https://bybit-exchange.github.io/docs/v5/market/recent-trade)
- [Bybit candles](https://bybit-exchange.github.io/docs/v5/market/kline)
- [Bybit funding history](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate)
- [Bybit fee structure](https://www.bybit.com/en/help-center/article/Trading-Fee-Structure)
