# Binance Vision paper-research aggregates

Private paper research with Binance Data Services' USD-M Futures daily aggregate trades. The dataset covers BTCUSDT, ETHUSDT, SOLUSDT, DOGEUSDT and HYPEUSDT. Attribution and archive conventions are in the [official Binance Public Data README](https://github.com/binance/binance-public-data/blob/master/README.md). Use is subject to the [Binance Vision data terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md).

The importer runs one archive at a time with at least three seconds between requests. It stops on a 403 or 429, discards each downloaded ZIP after parsing and reports 404 as missing. It saves the archive hash and valid aggregate-trade count in `flow_days`. Dates are UTC, inclusive on the command line, and must already be complete. An explicit database path is required. Run the same command without dates for the previous UTC day.

```sh
python3 -m sniper_office.services.orderflow --db /path/to/binance-vision-usdm.db \
  --symbols HYPEUSDT --start 2026-11-26 --end 2026-11-26
```

`flow_bars` holds 1m, 5m, 15m and 1h aggregates. OHLCV and order flow come from the same trades. Buy and sell volumes are base-asset quantities at the taker side. `is_buyer_maker=true` means a sell. Delta is buy minus sell. `cvd_day` accumulates that delta within the UTC date. A continuous value requires adding only earlier observed days and reporting any missing dates. `agg_trades` counts archive rows. An aggregate trade may combine several constituent fills. VWAP uses all rows. Each footprint keeps the eight highest-volume price buckets, lower price first on ties, and reports the volume excluded by the cap. Empty bars are absent, with archive-day availability reported separately.

Price bucket widths in USDT are BTC 5, ETH 0.50, SOL 0.05, DOGE 0.0001 and HYPE 0.02. A price is placed in the bucket at or below it. `flow_profiles` stores the UTC day and the 09:30–16:00 America/New_York window on each date. Value area starts at the largest occupied bucket and expands to the larger neighboring occupied bucket until it covers at least 70% of volume. Ties choose the lower bucket. Final profiles become usable at `ends_at`. The developing New York profile is saved separately at completed 5m cuts. The archive contains executed trades and has no resting book depth, order cancellations, hidden liquidity or spoofing observations.

`--funding` imports the separate Binance Vision monthly `fundingRate` archives for completed calendar months. The saved timestamp is in milliseconds, with the provider's funding interval in hours and signed interval rate. Funding availability depends on the monthly release and can trail daily trade coverage.

The HYPEUSDT pilot on 2026-11-26 retained 1,848 bars from 485,641 aggregate trades. A 6,599,340-byte archive produced a 634,880-byte database, including indexes. Scaling that sample to 365 days across five symbols projects 1.16 GB, or 1.45 GB with 25% headroom. This is a one-symbol estimate. The database has a 3 GiB SQLite page limit and each temporary archive is limited to 128 MiB.
