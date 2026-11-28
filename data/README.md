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

## Import historical book depth

The [source-check workflow](https://github.com/saifPHP411/Ufc/actions/workflows/check-data-sources.yml) reads KacData's public market catalog and verifies the importer against the provider's public Bitcoin-market sample. The catalog establishes UFC market coverage. The replay test still needs the UFC Parquet files. The UFC depth downloads require a KacData API key, and the documented free tier applies to older dates.

With a configured fight list and independently timed fight windows, the downloader uses `KACDATA_API_KEY` from the process environment. Provide the credential through a protected environment. Raw inputs can stay in the ignored `data/raw/` folder.

```bash
pip install -r requirements-data.txt
python ingest_depth.py fetch --config data/holdout/config.json \
  --bouts data/holdout/manifest.json --archive data/raw
python ingest_depth.py convert --config data/holdout/config.json \
  --bouts data/holdout/manifest.json --archive data/raw --out data/holdout/quotes.csv
```

For existing files, use `data/raw/l2/YYYY-MM-DD/TICKER.parquet` and `data/raw/lifecycle/YYYY-MM-DD.parquet`. The importer confirms the fighter, market method, and final payout against Kalshi. It uses provider message order, the later of receipt time and source time, and the opposite bid for each YES ask. It withholds quotes after halts until a fresh snapshot and writes gaps as gaps. Fights whose data miss the replay coverage requirements remain ineligible for verification.

## Align footage to venue time

Use the original timed recording or authorized footage plus independent time anchors, for example a verified round start and a later known point in the same continuous segment. Recover time from the actual venue clock or a separately logged occurrence timestamp. Market movements and the release time of an edited replay cannot supply those anchors. Place edits, replays, and missing footage outside each continuous segment. A timing gap may cause verification to fail.

Example `anchors.json` for one continuous excerpt:

```json
{
  "segments": [{
    "fight_id": "MATCH_CONFIG_ID",
    "video": "authorized-fight.mp4",
    "video_start_seconds": 120.0,
    "video_end_seconds": 135.0,
    "venue_start": "2026-11-21T15:10:00Z",
    "venue_end": "2026-11-21T15:10:15Z",
    "clock_error_ms": 200
  }]
}
```

```bash
python prepare_frames.py --anchors anchors.json --out data/raw/aligned-frames
python vision.py frames --frames data/raw/aligned-frames/frames.csv --holdout-only \
  --model threat-model.json --signals data/holdout/signals.csv
```

The extractor uses each sampled frame's decoder timestamp. It writes a conservative availability floor from the supplied clock uncertainty and processing time. The historical verifier adds a separate one-second processing and clock allowance to its feed-delay scenarios. Measure a larger delay when observed, and retain the alignment evidence with the experiment. Complete the manifest hashes after conversion, before opening the holdout report.

## Measure latency on the real trade tape

```bash
python trade_latency.py --end 2026-11-28T16:00:00Z --out reports/trade-latency.json
```

The diagnostic uses each submission contract's public non-block trades in the final 20 minutes before its published close, restricted by its opening time. It detects a YES price rise of at least five cents against a recent ten-second reference, with 60 seconds between triggers per contract. At each tested delay, it measures whether a further trade printed within five seconds and where that print landed relative to the trigger price. These are counts of past prints. They provide context for latency and market activity while executable depth and synchronized footage are being assembled.
