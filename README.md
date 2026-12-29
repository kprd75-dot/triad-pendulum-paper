# Triad Pendulum (Paper Trading)

A free, local dashboard for three leveraged-ETF "triads" -- a simple
200-day-moving-average signal plus one-click, all-legs-at-once execution,
run entirely in your own [Alpaca](https://alpaca.markets) **paper**
account.

**This build only ever trades paper money. There is no live-money mode --
it isn't a setting you could accidentally switch, the code for it doesn't
exist in this build.** Nothing here is investment advice.

- **Semiconductors** -- SOXX / SOXL / SOXS
- **Nasdaq-100** -- QQQ / TQQQ / SQQQ
- **S&P 500** -- SPY / SPXL / SPXS

## What it does

- **Pendulum meter**: each triad's anchor ETF (SOXX / QQQ / SPY) drives a
  green/red meter -- green when its live price is at/above its trailing
  200-day SMA, red when below. Pure guidance; it never trades on its own.
- **Sizing**: each triad has its own shared budget (default $5,000,
  editable in the page). `qty = floor(budget / live_price)` per ticker,
  recomputed on every refresh.
- **Cost of leverage**: the six leveraged legs (SOXL/SOXS, TQQQ/SQQQ,
  SPXL/SPXS) show a realized-drag estimate -- each leg's actual price path
  vs. a theoretical zero-cost path at 3x its anchor, computed from this
  app's own price data (LETF.io-style "Costs" idea, done locally).
- **Mass execution**: BUY ALL / SELL ALL fires all three legs of a triad
  in parallel, near-simultaneous. EXIT TRIAD mass-flattens whatever that
  triad holds (confirms first). Individual per-ticker buy/sell/liquidate
  also available. The idea being tested is that execution *speed* across
  a basket is the edge, not a predictive signal -- this app doesn't try
  to prove the signal, only make the basket-wide action fast.

## Safety model

- Starts **DISARMED** every run. Anything you click while disarmed only
  logs a dry-run preview -- nothing is placed, not even on paper.
- **ARM** with one click -- no PIN, since this build's only auth is an
  Alpaca API key pair.
- Once armed, buy/sell/mass buttons fire instantly (no per-click confirm,
  except Liquidate/Exit Triad). These are real fills in your paper
  account, just never real money.
- Binds to `127.0.0.1` only -- nothing is exposed to your network.

## Setup (5 minutes, no trading experience needed)

1. Create a free account at [alpaca.markets](https://alpaca.markets) if
   you don't have one.
2. In the Alpaca dashboard, switch to **Paper Trading** (should be the
   default) and generate a **Paper** API key pair.
3. Install Python 3.10+ if you don't have it, then:
   ```
   cd triad_pendulum_paper
   pip install -r requirements.txt
   ```
4. Copy `.env.example` to `.env` and paste in your paper API key/secret.
5. `python app.py`, then open **http://127.0.0.1:8795**.
6. Click **ARM**, and during US market hours (9:30am-4:00pm ET) try a
   Buy on one ticker to confirm it fills in your Alpaca paper account.

No OpenD, no brokerage approval process, no funding a real account --
paper accounts are instant and free.

## What this is and isn't

- It's a tool for watching a mechanical thesis play out with real-time
  quotes and basket-wide execution, without risking money to try it.
- It is **not** a backtested strategy, not a recommendation to buy these
  tickers, and not a claim that the pendulum meter predicts anything.
  Leveraged ETFs carry real decay/volatility-drag risk that this app's
  cost-of-leverage number only partially quantifies -- read up on how
  3x leveraged ETFs behave before using this with real money anywhere.

## Feedback wanted

This is a free release specifically to find out whether this kind of
tool is useful to anyone outside its original author. Two things worth
telling me, in an issue or wherever you found this:

- Did you actually use it past the first day, and for what?
- Would you pay anything for a version of this that traded a *real*
  broker account -- and if so, what would that need to have that this
  doesn't?

## Config (`config.json`)

- `brokers.alpaca.env_file` / `api_key_env` / `api_secret_env` -- which
  env vars to read, from which file. Never typed into the page.
- `triads` -- the three triad definitions (`key`, `name`, `anchor`,
  `bull`, `bear`).
- `ma_period` (200), `leverage_factor` (3), `drag_period` (60) -- meter
  and cost-of-leverage parameters.
- `expense_ratio` -- published annual expense ratios, informational only.
- `budget_default` ($5,000), `port` (8795), `refresh_secs` (5).

Logs land in `logs/`, one file per day -- your own activity, never
shared or sent anywhere.
