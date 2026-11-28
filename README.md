# UFC submission-market bot for Kalshi

The bot observes one or more fights, converts submission-threat scores into paper orders, and replays synchronized market and footage data at different broadcast delays. It uses fighter-specific YES submission contracts in Kalshi's UFC Method of Victory series, `KXUFCMOV`. It has three entry points for signals: labeled-frame training and video inference, an external model's CSV, or manual scores.

This release submits zero exchange orders. The live mode uses public production quotes and writes simulated fills locally. It needs no account or API key. The examples contain synthetic quotes and scores. No historical UFC dataset, model weights, or real-event returns are bundled.

## GitHub Actions profitability check

Open the [UFC backtest workflow](https://github.com/saifPHP411/Ufc/actions/workflows/backtest.yml). A push starts the workflow automatically, and **Run workflow** can repeat the evaluation on the selected branch. The workflow uploads `synthetic-replay` and `historical-verification` JSON artifacts.

The [market data collector](data/README.md#collect-the-market-side-automatically) backfills public minute data and records live executable quotes. The historical verifier requires [synchronized holdout inputs](data/README.md), with [L2 import and footage alignment instructions](data/README.md#import-historical-book-depth). It reports `BLOCKED` when the dataset is missing, `INVALID_DATA` for invalid provenance structure or coverage, `INSUFFICIENT_SAMPLE` for an undersized holdout, and `FAIL` when an adequately sized holdout misses the profitability checks. These verdicts make the **Historical profitability** job fail while its report stays downloadable. The synthetic job is an independent check of the replay engine.

An initial `PASS` requires at least 20 fights on 8 event cards and 30 closed trades at the 30-second delay. Net is calculated after fees and slippage. Feed delays in historical verification include a separate one-second allowance for processing and clock uncertainty. The primary test requires positive net, a profit factor of at least 1.20, a positive lower bound in a 95% card-level bootstrap interval, and a result above nearly all of 99 circularly shifted signal controls. A 45-second run must also stay positive with higher modeled fees, slippage and latency. The 10-second scenario is diagnostic. A PASS describes the declared historical sample and the execution assumptions used in the replay.

## Quick start on Android with Termux

Save the ZIP in Android Downloads and run:

```bash
pkg install python unzip
termux-setup-storage
mkdir -p ~/ufc-kalshi
unzip ~/storage/downloads/ufc-kalshi-bot.zip -d ~/ufc-kalshi
cd ~/ufc-kalshi/ufc_kalshi_bot
python bot.py replay --config examples/config.synthetic.json \
  --quotes examples/quotes.synthetic.csv --signals examples/signals.synthetic.csv \
  --delays 0 10 30 45 60 --out replay.json
python tests.py
```

On a Linux server, unzip the file and use `python3`. The replay and live paper core use Python 3.10+ and the standard library. Run automated video inference on Linux or a desktop that supports Python, FFmpeg, and the optional dependencies.

## Paper-trade a current fight

Find open contracts and use the event ticker to verify both legs:

```bash
python bot.py discover --open
python bot.py discover --open --event YOUR_EVENT_TICKER
cp examples/config.synthetic.json config.json
```

Edit `config.json` and replace the synthetic market tickers and names with the two submission contracts from the same fight. Match the red and blue configuration to your footage labels. The watcher checks the exact fighter names, the submission designation, the common Kalshi event, and the reported series fee type and multiplier. If a specific fight has no listed contracts, it cannot be paper-traded from this series.

```bash
python bot.py watch --config config.json --signals signals.csv --session bout-session
```

With the watcher running, send a manual observation from a second Termux session. This example uses a 30-second source delay assumption. Use an independently measured delay when you have one.

```bash
python bot.py signal --signals signals.csv --fight-id example-bout \
  --red 0.92 --blue 0.04 --feed-delay 30
python bot.py signal --signals signals.csv --fight-id example-bout \
  --red 0.20 --blue 0.10 --feed-delay 30
```

The first signal can open a paper trade. The second represents a faded threat. The watcher polls about once per second when the API responds quickly. Slow responses, market pauses, and unavailable liquidity can prevent a fill. It saves `quotes.csv`, `signals_seen.csv`, and `report.json` under the session directory. Resume with the same config, signal source, and session directory to retain that session's loss history. Ctrl+C pauses the watcher. It also exits when every configured market has finalized, or after the optional `--seconds` limit.

## Train and connect the vision model

Use authorized footage with frame-level labels. The baseline learns three classes using a lightweight image classifier. The label `red` means the fighter your configuration maps to red is threatening a submission, `blue` means the same for the other fighter, and `none` covers ordinary exchanges, inactive moments, and background shots. Label the threat from what is visible at the time. Include failed threats and visually similar negatives. Use several entire fights on each side of the chronological split. Keep timestamps and fight IDs stable across datasets and avoid footage duplicated across the split.

Install FFmpeg via your system package manager. For the model:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-vision.txt
python vision.py train --labels labels.csv --train-before 2026-10-01T00:00:00Z \
  --model threat-model.json
```

`labels.csv` uses `file,fight_id,event_time,label`. Image paths are relative to that CSV. `--crop` selects fractional coordinates `left,top,right,bottom` agreed across training and inference. The default crops off the bottom 18% to reduce scoreboard leakage. Training writes model weights and reports balanced accuracy, macro F1, and a confusion matrix for later fights. Scores indicate visual classification confidence.

Feed a paced, FFmpeg-readable local or authorized live input in a second process while the watcher is running:

```bash
python vision.py video --source YOUR_AUTHORIZED_LIVE_INPUT --live \
  --feed-delay 30 --fight-id example-bout --model threat-model.json --signals signals.csv
```

Live video timestamps observations on arrival. The supplied feed delay estimates when the observed frame happened at the venue. It does not undo broadcast delay. Use `--start 2026-11-21T15:10:00Z` in place of `--live` for a continuous recording whose first frame is independently aligned to venue time. This mode adds one sampling interval to modeled availability. Edited footage, replays, and camera freezes require explicit timing and filtering. You can use `vision.py frames` with a CSV of `file,fight_id,event_time,available_time` for that workflow:

```bash
python vision.py frames --frames heldout-frames.csv --holdout-only \
  --model threat-model.json --signals heldout-signals.csv
```

The press of a key or a visual classification score is not a calibrated contract settlement probability. The baseline seeks a short repricing window. Training quality and actual market returns need separate validation.

## Synchronized backtest

| File | Columns | Timing |
|---|---|---|
| Signals | `event_time,available_time,fight_id,red_score,blue_score` | Venue time of the observation and earliest time the signal could have been known. Use UTC or an explicit UTC offset. |
| Quotes | `time,fight_id,ticker,status,bid,ask,bid_size,ask_size,settlement` | Time each executable book snapshot or market status actually became known. Use `open`, `closed`, or `settled`. Populate `settlement` only for a final Kalshi dollar payout, including any fractional result. Leave absent prices and sizes blank. |

Prices and payouts use USD per contract between 0 and 1. Sizes are contracts. If you have trade prints or candles, acquire or record order-book data for execution testing. Prints and candles cannot establish a simultaneous executable bid, ask, and size. The live watcher records compatible book CSVs. Align footage through a known real-world timestamp, such as a verified in-fight clock anchor combined with a wall clock, before tuning or testing.

Simulation activates each signal at the later of its actual availability and the venue timestamp plus the tested delay. The order and exit triggers each incur the configured execution delay. Reported fills use the next eligible book, whole contracts, observed best-level size, and additional adverse slippage. The standard taker approximation multiplies `0.07 × quantity × price × (1 − price)` by the configured series multiplier and rounds up to a whole cent per simulated execution. Verify the applicable series fees for historical data. This approximation can charge more than Kalshi's subpenny settlement of fees.

The bot enters when the stronger fighter's submission score crosses the default 0.80 threshold and the spread and ask meet the configured limits. It tries to exit on a net price target, net price stop, fading signal, or maximum holding time. A price stop can be missed or execute at a worse price after the trigger. The separate $10 cap is enforced by long-only sizing against the sum of prior realized losses and the full cost, including fees, of the remaining position. Realized profits do not replenish that budget. It holds at most one position per fight. In a thin book, it waits for enough best-bid size to close the entire position or for verified settlement. A report with an unresolved position publishes its cost and the net result if that position pays zero.

Tune parameters with earlier fights, freeze them, then replay all eligible later fights at the measured delay and higher delays. Compare to a randomly timed or market-only baseline sized identically. Report trade coverage, realized return after costs, profit factor, realized drawdown, and outcomes by fight. Stress-test wider spreads, slower execution, and higher costs before drawing any profitability conclusions. The included synthetic fixture validates the mechanics only.

## References

- [Kalshi public market data API](https://docs.kalshi.com/getting_started/quick_start_market_data)
- [Kalshi order-book response](https://docs.kalshi.com/api-reference/market/get-market-orderbook)
- [Kalshi method-of-victory terms](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/FIGHTMETHODOFVICTORY.pdf)
- [Kalshi fee schedule](https://kalshi.com/fee-schedule)
