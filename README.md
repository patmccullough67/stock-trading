# Gap-and-Go Paper Bot: 2-Month Experiment

A rule-based day-trading bot that trades an **Alpaca paper account** (imaginary $2,000). It runs automatically on GitHub Actions every weekday morning. The paper-trading address is written into the code, so it can't send live orders.

## Rules

| Step | Rule |
| --- | --- |
| Scan (9:35 ET) | Top gainers priced $2–$20, up 10%+ from yesterday's close, on NASDAQ/NYSE/AMEX. Keeps the top 5. |
| Opening range | High and low of the first 5 minutes (9:30–9:35 ET) |
| Entry (9:35–10:30 ET) | Buys when the price breaks above the opening-range high |
| Stop | Opening-range low (skips the stock if under 1% or over 7.5% away; was 10% before the backtest) |
| Target | 2× the risk (2R) |
| Size | Risks 0.5% of equity per trade; position capped at 50% of equity; risk halved while 10%+ below peak |
| Limits | Max 2 trades a day, one position at a time, stop for the day after a 1.5% loss |
| Time exit | Anything still open is closed at 11:30 ET |

## How it runs

- `.github/workflows/trade.yml` starts `bot.py` at 14:20 UTC (6:20 AM Pacific) Monday to Friday. Switch the cron to `20 13 * * 1-5` when daylight saving time starts on March 14, 2027.
- The Alpaca paper keys are stored as repository secrets `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY`.
- To run it by hand, open the Actions tab, choose "Gap-and-Go paper bot" and click **Run workflow**.

## Results

Each run saves its results to `logs/`:

- `trades.csv`: every trade with shares, average entry, average exit and P&L
- `equity.csv`: daily start and end equity, plus the day's P&L
- `YYYY-MM-DD.log`: what the bot saw and did that day

## Backtest (testing the rules on past data)

`backtest.py` replays the v1 rules minute by minute on about 3 years of past trading days (Dec 2023 to Dec 2026), with the same money rules as the live bot, and then stress-tests them: three cost levels, each half-year on its own, every possible 2-month stretch, one setting changed at a time, a "tune on the first half, check on the second" test, and a luck check. It only reads market data and never places orders.

- Results: `backtest/report.md` (plus `trades.csv`, `equity.csv`, `sensitivity.csv`, `walk_forward.csv`, `candidates.csv`).
- To run it again: Actions tab, choose "Backtest v1 (past data)", click **Run workflow**. It takes about 10 minutes and saves a fresh report into `backtest/`.

## Known limits

- Free IEX data covers small caps thinly, so some gappers are skipped.
- Paper fills are kinder than real ones, so treat paper profits as an upper bound.
- Two months is roughly 20–60 trades: enough to spot a broken strategy, not enough to prove an edge.
