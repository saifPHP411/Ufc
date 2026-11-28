# Historical holdout inputs

## Collect the market side automatically

The [Collect UFC market data workflow](https://github.com/saifPHP411/Ufc/actions/workflows/collect-kalshi.yml) writes two artifacts. `ufc-market-archive` contains real settlement rows and one-minute market data. Use those minute bars for market selection and alignment checks. They omit displayed sizes and cannot drive the seconds-level backtest. `ufc-market-capture` records current best YES bid and ask with their displayed sizes and local UTC receipt times. Missing or crossed books stay missing. If there are no open markets, the summary makes that explicit. Public Actions artifacts contain the aggregate summary and an encrypted `.cms` archive. Use the private decryption key delivered with the historical CSV bundle. Keep the key private.

Two overlapping automatic captures are scheduled for December 5, 2026, around the Riyadh card. Runs start at 14:43 and 18:13 UTC, each for four hours, subject to GitHub runner arrival and Kalshi listings. The manual run option can collect other cards. Retain the output from all capture windows with their timestamps. Each capture includes public contract metadata so the reported bout IDs can be matched to the visual source.

```bash
python collect_data.py archive --out reports/archive
python collect_data.py live --seconds 14400 --out reports/capture
openssl cms -decrypt -binary -inform DER -in capture.cms -inkey /path/to/ufc-data-key.pem \
  -out capture.tar.gz
tar -xzf capture.tar.gz
```

Historical full depth can also be obtained from a provider with archive access. [KacData](https://kacdata.com/faq) documents a free account tier for older L2 data. The strategy also needs continuous, independently timestamped signals from a trained model using footage you can access. Round summaries and settlement outcomes cannot supply those signals.

For GitHub Actions, place exportable input files in `data/holdout/`. For files you cannot publish, use `python verify.py --dataset /path/to/private/holdout` from a trusted local checkout with Python 3.11 or later. This repository is public.

Required files:

- `config.json` with the exact policy and both fighter-submission tickers for each bout.
- `quotes.csv` with synchronized executable top-of-book snapshots, sizes, market closures and final settlement rows. Record the time at which each row was available. Use the CSV columns in the main README.
- `signals.csv` with frozen-model predictions at a regular cadence, including low-scoring frames. Include both venue and available times.
- `manifest.json` describing the sources, clock alignment, holdout universe, training/freeze times, and bout intervals grouped by event card. Compute SHA-256 over the original bytes of the three other files.

Example manifest shape:

```json
{
  "schema_version": 1,
  "kind": "historical",
  "quote_source": "Archive name, dataset version and original reference",
  "signal_source": "Frozen model version and footage references",
  "clock_alignment": "Verified clock anchors and known capture latency",
  "universe": "All eligible events and inclusion criteria selected before evaluation",
  "training_ended_at": "2026-09-30T00:00:00Z",
  "frozen_at": "2026-10-01T00:00:00Z",
  "evaluation_start": "2026-10-02T00:00:00Z",
  "evaluation_end": "2026-11-28T00:00:00Z",
  "bouts": [
    {
      "fight_id": "MATCH_CONFIG_ID",
      "card_id": "SAME_ID_FOR_BOUTS_ON_THE_SAME_CARD",
      "start": "2026-11-21T15:10:00Z",
      "end": "2026-11-21T15:21:00Z"
    }
  ],
  "sha256": {
    "config.json": "REPLACE_WITH_SHA256",
    "quotes.csv": "REPLACE_WITH_SHA256",
    "signals.csv": "REPLACE_WITH_SHA256"
  }
}
```

Coverage checks reject time gaps above 15 seconds in the book/status series and 5 seconds in the prediction series during each bout. Keep inactive and closed status rows during outages, and use explicit or final settlement timestamps after the bout. Do not populate quotes during an unobserved connection gap. Use a genuine holdout and archive the model, policy and detection threshold before inspecting it. A file hash checks input integrity. The source and freeze details require independently recorded provenance.

Kalshi archives markets, executions, and candles in its public API. For timestamped book sizes, use verified recordings or a historical BBO source. A trade print does not provide available depth. Document any outages and include fights with low or zero signals.

- [Kalshi historical data](https://docs.kalshi.com/getting_started/historical_data)
- [Kalshi public order book](https://docs.kalshi.com/api-reference/market/get-market-orderbook)
- [Example historical BBO data format](https://kalshieye.com/data/kalshi/)
