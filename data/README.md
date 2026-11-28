# Historical holdout inputs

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
