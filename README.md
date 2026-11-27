# Cloud ETF Breakout Bot — PAPER ONLY

This package extends the uploaded `bot.py` strategy (`strategy_original.py`) with a scheduled paper execution engine. **There is no live Robinhood connection, order placement, or OAuth implementation.** It cannot trade real money even if Robinhood approvals are off.

## iPhone-only GitHub + Railway setup

1. Create a **private** GitHub repository. Upload these files to its root using GitHub's web interface (or a Git client). Do not upload passwords, tokens, or `.env` files.
2. In Railway, create a project **Deploy from GitHub repo** and choose that private repo. Railway builds the included `Dockerfile`.
3. Add a persistent Railway **Volume**, mounted at `/data`. Without a volume, paper positions and trade history disappear on redeploy/restart.
4. Set environment variables `STATE_PATH=/data/paper.json` and `KILL_SWITCH=false`. Use **one replica only**. Railway service must remain running; review billing and resource limits.
5. Read deployment logs. After 5 PM America/New_York on a US market day, the worker fetches completed daily candles, processes the prior day's queued entries at the new day's open, and screens for next-session signals. It polls hourly; once a date is processed, it won't process again.
6. To stop processing, set `KILL_SWITCH=true` and redeploy. To reset paper results, stop the service and delete `/data/paper.json` from the volume.

## Safety and important limitations

- Uses public Yahoo Finance historical daily candles through `yfinance`; **not guaranteed accurate or timely**, and **not broker quotes**. If data is missing, the engine fails closed. US exchange holidays are naturally skipped if no current SPY candle exists.
- This is **end-of-day paper simulation**: orders are simulated at the next day's historical open *after that session has finished*. It does not send an order at the actual open, and cannot protect a live position intraday.
- Paper stop/target fills are simplified. Gaps may exceed the $2.50 planned risk; simultaneous intraday stop and target assumes the stop hit first. Fees, slippage, dividends, corporate actions, and liquidity are not modeled comprehensively.
- Capital $625; strategy allocation $500; $125 kept outside strategy; $400 maximum exposure; 2 positions; $2.50 planned stop risk; weekly realized-loss cutoff $10; drawdown halt $30. Loss halt is persistent until manually reset.
- **No live broker code.** A future live adapter needs verified Robinhood MCP authorization for an unattended cloud process, supported account scopes, durable order IDs, bracket/OCO handling, broker-side risk checks, reconciliation, and extensive paper testing. Do not turn on live trading based on this package.
- The bot requires a single worker and persistent state; there is no distributed lock. Not suitable for multiple replicas or high-frequency trading.

## Stop-loss patch and diagnostics

Opening gaps take precedence over later intraday prices. If an ETF opens below
its stop, the paper exit is at the open (not the stop); if it opens above its
target, it exits at the open before the day's low can affect it. When both
levels were touched strictly after the open but the daily bar can't show which
came first, the model still assumes the stop came first. Opening exits and the
risk halt are evaluated before queued entries. The worker now records failed
screen filters and rejected entries in deploy logs, after state is saved.
Missing bars for held or queued symbols fail closed without overwriting state.
A missed session with open risk or queued entries also fails closed for manual
reconciliation. The file lock guards cooperating workers on the same volume;
continue using one Railway replica.

## Optional long calls and puts (simulation only)

Run against a local CSV of timestamped bid/ask observations and explicit,
previously timestamped simulated entry instructions. This does **not** supply
an options data feed or discover contracts automatically. No API token, broker,
margin, short options, assignment, or exercise. Use standard unadjusted U.S.
equity/ETF contracts with a 100-share multiplier, OCC symbols without spaces,
and observations from 09:30 to 16:00 Eastern. The CSV must contain:

```csv
timestamp,contract,bid,ask,order_timestamp,stop,target
2026-11-25T15:00:00Z,SPY261218C00700000,0.02,0.03,2026-11-25T14:59:00Z,0.01,0.05
2026-11-25T15:10:00Z,SPY261218C00700000,0.06,0.07,,,
```

These are synthetic quotes. Prices and stop/target levels are premiums per
share. Rows with a prior order timestamp are explicit requests to simulate one
long contract at the displayed ask. Later quotes for that contract check exits
against the bid and fill at the observed bid, not at the stop trigger. A zero
bid cannot fill. A gap can lose the entire premium. The simulator attempts to
close at the first positive expiry-day bid and flags an unclosed expired
position for review rather than inventing settlement. There are no 0DTE entries.
Use an append-only input (no late/out-of-order updates); each processed
timestamp/contract pair is checkpointed and does not repeat on restart. This
does not simulate quote size, fees, or execution between observations.

```sh
# This synthetic fixture uses a $3 maximum debit to demonstrate a paper fill.
python options_paper.py quotes.csv --ledger /tmp/options-paper-demo.json --max-debit-cents 300
python -m unittest discover -s tests -v
```

On Railway, optionally provide an atomically published file mounted at
`/data/options-quotes.csv`, then set `OPTIONS_QUOTES_PATH=/data/options-quotes.csv`.
On its normal hourly poll the worker will process new rows in a separate
`/data/options-paper.json` ledger. Leave it unset until a legitimate source exists.
The default full-premium risk cap is $2.50 per contract; **most contracts won't
fit**. `OPTIONS_MAX_DEBIT_CENTS` is an explicit override bounded by the $10
weekly loss budget. The ETF ledger, budget, and market-data source are unchanged.
