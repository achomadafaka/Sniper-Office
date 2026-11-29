# Office replay

Copy a strategy into the seat workspace. A minimal starting file contains
`from sniper_office.backtest.examples import Momentum as Strategy`.
The strategy constructor receives a parameter dictionary. Its `on_bar` method
receives `ctx.at` and a tuple of completed bars in `ctx.bars`. Return a symbol
mapping to `close` or an entry containing side, margin_usd, leverage, sl_pct and
tp_pct. Market timestamps and window bounds use UTC epoch seconds.

`ctx.positions` maps each symbol with open replay positions to a list of them,
oldest first, each with `side` (long or short), `qty`, `entry_price`,
`entry_at`, `notional`, `sl_price` and `tp_price`; a symbol that is absent is
flat. It is read-only and reflects the
book at the entry check: an order returned at one boundary fills at the next
bar's open, before the following check, so no entry is still pending when the
strategy runs; a stop, target or liquidation touched inside the bar just
completed has already closed the position. An entry for a symbol that already
has an open position opens another one; `close` exits all of that symbol's
positions.

Only the host reads the archive. The sandbox sees its copied strategy and a
stream of completed bars. Replay uses an independent paper book per fold.
Parameters are selected on training data alone. Use a new unseen period for a
fresh assessment after inspecting a previous holdout. Workbook files contain
every fold, each trade, a verdict and a separate equity SVG. Profit factor,
Sharpe, Sortino and cost share can be null when sample data do not define them.

Execution is perps only. Opens handle gaps. A completed candle's range can
prove a stop, liquidation or target was touched. When a stop and a target
share a candle, the stop wins. The fill time is the candle's completion time
when the exact intrabar time is unknown. PM price history, closing-line
samples and stock candles remain research inputs. No historical quotes are
manufactured from midpoint or OHLC data. Coverage must include past funding
and leverage terms, every symbol and a flat end to support a tested receipt.
Registration requires the minimum holdout trade count and positive mean net return.

## Service configuration

Install `office-markets-history.service` and its timer from deploy. Copy
`config/markets_history.example.json` to the host config location and adjust
paths. Optional `research_archive_dir` points to the original read-only data
directory. Its hl_research.db contributes original funding and separately
labelled Binance hourly prices. Optional `research_db` overrides the funding
and price import source. Keep the database writer path outside the original
research directory. The archived market list and current provider windows
limit coverage. Daily sports polling preserves the most recent observed
pregame line. It can miss the final bookmaker update before kickoff.

The original replay engine supplied the event callback design and the
memecoin position replay supplied the next-observation execution rule.
`Momentum` uses the original crypto momentum long and short close windows.
`Reversal` demonstrates a countertrend test. The original fade and crowd-fade
rules additionally depend on crowd or wallet activity. Cross arbitrage needs
synchronized quotes and sizes. The liquidation rule needs time-stamped
liquidation events. Insider copy and news intelligence need point-in-time
observations. Oil momentum and political NO value need dated instrument and
market metadata. These inputs are prerequisites to reproducing those
production strategies.

Read-only indexed projections include the squeeze tape, memecoin pool tape,
both styles of signal window, the 1-second signal path and runner track
observations. These are raw research observations with coverage limits.
Wallet aggregates, exit candidates with future context, and raw provider
payloads are excluded from the feature stream.
