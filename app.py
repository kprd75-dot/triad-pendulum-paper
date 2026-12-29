#!/usr/bin/env python3
"""
Triad Pendulum -- PUBLIC PAPER-TRADING BUILD.

Three leveraged-ETF triads (Semiconductors / Nasdaq-100 / S&P 500), each
with its own 200-day-SMA pendulum meter, live quotes, and instant MARKET
buy/sell/mass-exit, sized to a per-triad dollar budget. Same mechanic as
the earlier single-triad SOXX Pendulum app (../soxx_pendulum/app.py),
generalized to N triads.

PAPER TRADING ONLY -- this build has no live-money code path. It trades
through Alpaca's paper endpoint only (brokers/alpaca.py hard-codes
paper=True); there is no config flag that turns it live, because the live
branch isn't in this build at all. Simulated fills only, no real money is
ever at risk, and nothing here is investment advice.

BROKER-AGNOSTIC (INTERNALLY)
-----------------------------
This file never talks to a broker SDK directly -- it only calls the
`Broker` interface in brokers/base.py, built by brokers.create_broker()
from config.json's "broker" key. This build ships Alpaca only
(brokers/alpaca.py, via alpaca-py + an API key, paper trading hard-coded).
Adding another broker (IBKR, Tradier, ...) means writing one more
brokers/*.py subclass and a branch in brokers/__init__.create_broker().

PENDULUM METER (per triad)
---------------------------
Each triad's anchor ETF (SOXX / QQQ / SPY) drives its own meter: green when
the anchor's last price is at/above its trailing 200-day SMA (bullish --
lean the triad's bull leg), red when below (lean the bear leg). Pure read --
it never trades on its own, it's guidance only.

SIZING
------
Each triad has its own shared budget (default $5,000, editable in the page).
That budget is applied to all three of the triad's tickers independently:
qty = floor(budget / live_price). All previews are recomputed together on
every refresh.

MASS EXECUTION (the actual edge, per the user)
-----------------------------------------------
The thesis for this app is mechanical, equal-dollar-notional execution
*speed* across a triad, not a predictive signal. Each triad gets its own
"BUY ALL" / "SELL ALL" button that fires all three legs in parallel threads
(near-simultaneous, not a sequential loop), plus an "EXIT TRIAD" mass-exit
button that flattens whatever that triad is actually holding, also in
parallel. Individual per-ticker Buy/Sell/Liquidate controls remain available
too.

SAFETY MODEL
------------
* Starts DISARMED every run. Any order while disarmed only logs a dry-run
  preview -- nothing is placed.
* ARM has no PIN step in this build -- Alpaca auth is the API key pair
  alone, and this build only ever talks to Alpaca's paper endpoint.
* Once armed, every Buy/Sell/mass/exit click fires instantly -- no per-click
  confirmation dialog (except Liquidate/Exit Triad, which still confirm()
  since they're the one destructive-feeling action). These are still real
  paper-account fills, just not real money.
* DISARM (master switch) is always available and resets on every restart.
* Binds to 127.0.0.1 only.

USAGE
-----
  python app.py
  -> open http://127.0.0.1:8795, click ARM

Requires ALPACA_API_KEY / ALPACA_SECRET_KEY in triad_pendulum_paper/.env --
use a PAPER key pair from https://app.alpaca.markets (a live key pair will
simply fail to connect, since this build only talks to the paper
endpoint). US MARKET orders are only accepted during RTH (09:30-16:00 ET).
"""

import json
import math
import os
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from brokers import create_broker
from brokers._paths import app_dir

HERE = app_dir()
CONFIG_PATH = HERE / "config.json"
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(exist_ok=True)

CFG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
BROKER = create_broker(CFG)
TRIADS = CFG["triads"]  # [{key, name, anchor, bull, bear}, ...]
MA_PERIOD = int(CFG.get("ma_period", 200))
PORT = int(CFG.get("port", 8791))
DEFAULT_BUDGET = float(CFG.get("budget_default", 5000))
LEVERAGE_FACTOR = int(CFG.get("leverage_factor", 3))
DRAG_PERIOD = int(CFG.get("drag_period", 60))
EXPENSE_RATIO = {k: float(v) for k, v in CFG.get("expense_ratio", {}).items() if not k.startswith("_")}

TRIAD_BY_KEY = {t["key"]: t for t in TRIADS}
TICKERS_OF = {t["key"]: [t["anchor"], t["bull"], t["bear"]] for t in TRIADS}
TICKER_TRIAD = {tk: t["key"] for t in TRIADS for tk in TICKERS_OF[t["key"]]}

# Leveraged legs only (never the anchors -- SOXX/QQQ/SPY aren't leveraged, so
# there's no financing/decay cost to measure on them). sign: +1 for the bull
# leg, -1 for the bear leg, relative to its own anchor.
LEG_INFO = {}
for _t in TRIADS:
    LEG_INFO[_t["bull"]] = {"anchor": _t["anchor"], "sign": 1}
    LEG_INFO[_t["bear"]] = {"anchor": _t["anchor"], "sign": -1}

ALL_TICKERS = []
for t in TRIADS:
    for tk in TICKERS_OF[t["key"]]:
        if tk not in ALL_TICKERS:
            ALL_TICKERS.append(tk)

ARMED = False
LOCK = threading.Lock()
_budgets = {t["key"]: float(t.get("budget_default", DEFAULT_BUDGET)) for t in TRIADS}
_ma_cache = {t["key"]: {"date": None, "value": None} for t in TRIADS}
_drag_cache = {tk: {"date": None, "value": None} for tk in LEG_INFO}
_trade_pwd = {"value": None}  # entered via the ARM form at arm time, kept in memory only


def trade_pwd() -> str:
    return _trade_pwd["value"] or os.environ.get("MOOMOO_TRADE_PWD", "")


def log_line(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line)
    with open(LOG_DIR / f"{datetime.now():%Y-%m-%d}.log", "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


# Broker calls have NO built-in timeout -- if the gateway or the broker
# stalls, a call can block forever with zero feedback to the page. Each call
# runs in its own throwaway daemon thread with a hard wall-clock cap; past
# it we give up and report a timeout (the underlying call may still
# complete in the background -- the error message says so) rather than hang
# the request. Deliberately NOT a shared ThreadPoolExecutor: its worker
# threads are not daemons, so a handful of genuine hangs would exhaust the
# pool and reproduce the exact freeze this is meant to prevent.
def _with_timeout(fn, timeout, *args, **kwargs):
    box = {}

    def runner():
        try:
            box["value"] = fn(*args, **kwargs)
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise RuntimeError(
            f"OpenD call timed out after {timeout}s -- it may still complete "
            "in the background. Check your account/Activity before retrying.")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def snapshot_prices(tickers: list) -> dict:
    return _with_timeout(BROKER.get_quotes, 10, tickers)


def _anchor_ma_impl(anchor: str) -> float:
    closes_by_date = BROKER.get_daily_closes(anchor, MA_PERIOD + 5)
    closes = [c for _, c in sorted(closes_by_date.items())][-MA_PERIOD:]
    if not closes:
        raise RuntimeError("no daily closes returned")
    return sum(closes) / len(closes)


def anchor_ma(triad_key: str) -> float:
    """Trailing MA_PERIOD-day SMA of a triad's anchor daily closes, cached
    once per day per triad."""
    anchor = TRIAD_BY_KEY[triad_key]["anchor"]
    today = datetime.now().date()
    cache = _ma_cache[triad_key]
    if cache["date"] == today and cache["value"] is not None:
        return cache["value"]
    ma = _with_timeout(_anchor_ma_impl, 10, anchor)
    cache.update(date=today, value=ma)
    return ma


def _paired_daily_closes(anchor: str, ticker: str, period: int):
    """Trailing daily closes for anchor and ticker, aligned to the trading
    dates both actually have, most recent `period + 1` of them (enough for
    `period` day-over-day returns)."""
    a_map = BROKER.get_daily_closes(anchor, period + 15)
    b_map = BROKER.get_daily_closes(ticker, period + 15)
    dates = sorted(set(a_map) & set(b_map))[-(period + 1):]
    if len(dates) < 2:
        raise RuntimeError(f"not enough overlapping daily closes for {anchor}/{ticker}")
    return [a_map[d] for d in dates], [b_map[d] for d in dates]


def _leg_drag_impl(ticker: str) -> dict:
    """Realized cost of leverage over DRAG_PERIOD trading days: build a
    theoretical zero-cost path for `ticker` by daily-compounding its anchor's
    actual returns at LEVERAGE_FACTOR x (same sign as the leg), starting from
    the leg's own actual price `period` days ago, then compare that
    theoretical price to the leg's actual price today. The shortfall is
    expense ratio + financing + slippage combined, exactly what a leveraged
    ETF's day-to-day drift from "clean" leverage reflects -- not a modeled
    SOFR-plus-spread guess, but observed from this app's own price data."""
    info = LEG_INFO[ticker]
    anchor_closes, leg_closes = _paired_daily_closes(info["anchor"], ticker, DRAG_PERIOD)
    theory = leg_closes[0]
    for i in range(1, len(anchor_closes)):
        r = anchor_closes[i] / anchor_closes[i - 1] - 1
        theory *= (1 + info["sign"] * LEVERAGE_FACTOR * r)
    actual = leg_closes[-1]
    n_days = len(anchor_closes) - 1
    drag_pct = (actual / theory - 1) * 100 if theory else 0.0
    annualized_pct = drag_pct * (365.0 / n_days) if n_days else 0.0
    return {"drag_pct": drag_pct, "annualized_pct": annualized_pct, "period_days": n_days}


def leg_drag(ticker: str) -> dict:
    """Trailing realized leverage-cost estimate for one leg, cached once per
    day (it only moves with new daily closes)."""
    cache = _drag_cache[ticker]
    today = datetime.now().date()
    if cache["date"] == today and cache["value"] is not None:
        return cache["value"]
    val = _with_timeout(_leg_drag_impl, 15, ticker)
    cache.update(date=today, value=val)
    return val


def account_balance() -> dict:
    """Cash / total value for the configured account, in USD."""
    return _with_timeout(BROKER.get_account_balance, 10)


def positions() -> list:
    """Your actual open positions across all nine tickers on the broker --
    separate from the per-triad budget/qty preview, which only sizes the
    NEXT click."""
    raw = _with_timeout(BROKER.get_positions, 10, ALL_TICKERS)
    out = []
    for p in raw:
        p = dict(p)
        p["triad"] = TICKER_TRIAD.get(p["ticker"])
        out.append(p)
    return out


def build_state() -> dict:
    broker_error = None
    prices = {}
    try:
        prices = snapshot_prices(ALL_TICKERS)
    except Exception as e:
        broker_error = str(e)

    account, account_error = None, None
    if not broker_error:
        try:
            account = account_balance()
        except Exception as e:
            account_error = str(e)

    pos, pos_error = [], None
    if not broker_error:
        try:
            pos = positions()
        except Exception as e:
            pos_error = str(e)

    triad_states = []
    for t in TRIADS:
        key = t["key"]
        budget = _budgets[key]
        ma, ma_error = None, None
        if not broker_error:
            try:
                ma = anchor_ma(key)
            except Exception as e:
                ma_error = str(e)

        meter = None
        anchor_price = prices.get(t["anchor"], 0)
        if ma and anchor_price:
            above = anchor_price >= ma
            meter = {
                "ticker": t["anchor"],
                "state": "ABOVE" if above else "BELOW",
                "color": "green" if above else "red",
                "price": anchor_price,
                "ma": ma,
                "ma_period": MA_PERIOD,
                "pct_from_ma": (anchor_price / ma - 1) * 100,
                "lean": t["bull"] if above else t["bear"],
            }

        rows = []
        for tk in TICKERS_OF[key]:
            price = prices.get(tk, 0)
            qty = int(math.floor(budget / price)) if price > 0 else 0
            row = {
                "ticker": tk, "price": price, "qty": qty,
                "notional": round(qty * price, 2),
            }
            if tk in LEG_INFO:  # leveraged leg -- never the anchor
                row["expense_ratio"] = EXPENSE_RATIO.get(tk)
                if not broker_error:
                    try:
                        drag = leg_drag(tk)
                        row["drag_pct"] = round(drag["drag_pct"], 2)
                        row["drag_annualized"] = round(drag["annualized_pct"], 2)
                        row["drag_period_days"] = drag["period_days"]
                    except Exception as e:
                        row["drag_error"] = str(e)
            rows.append(row)

        triad_states.append({
            "key": key,
            "name": t["name"],
            "anchor": t["anchor"], "bull": t["bull"], "bear": t["bear"],
            "budget": budget,
            "meter": meter,
            "meter_error": ma_error,
            "rows": rows,
        })

    return {
        "armed": ARMED,
        "broker": CFG.get("broker", "alpaca"),
        "trd_env": BROKER.trd_env_display,
        "requires_pin": BROKER.requires_pin,
        "broker_error": broker_error,
        "account": account,
        "account_error": account_error,
        "positions": pos,
        "positions_error": pos_error,
        "triads": triad_states,
        "ts": datetime.now().isoformat(timespec="seconds"),
    }


def _place_order_impl(ticker: str, side: str, qty: int, price: float) -> dict:
    pin = trade_pwd() if BROKER.requires_pin else None
    result = BROKER.place_order(ticker, side, qty, pin=pin)
    result = dict(result)
    result.setdefault("qty", qty)
    result.setdefault("price", price)
    result.setdefault("side", side)
    return result


def place_order(ticker: str, side: str) -> dict:
    """Recompute price/qty fresh from that ticker's triad budget (never
    trust the client's cached numbers), then fire. Caller has already
    checked ARMED."""
    triad_key = TICKER_TRIAD.get(ticker)
    if not triad_key:
        return {"ok": False, "error": f"unknown ticker {ticker}"}
    try:
        price = snapshot_prices([ticker]).get(ticker, 0)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    budget = _budgets[triad_key]
    qty = int(math.floor(budget / price)) if price > 0 else 0
    if qty < 1:
        return {"ok": False, "error": f"${budget:,.0f} doesn't buy 1 share of "
                                       f"{ticker} at ${price:,.2f}."}

    try:
        return _with_timeout(_place_order_impl, 20, ticker, side, qty, price)
    except Exception as e:
        return {"ok": False, "error": str(e)}


def place_orders_mass(triad_key: str, side: str) -> list:
    """Fire BUY or SELL for a triad's three tickers at once, in parallel
    threads -- the whole point of "mass" is firing all legs with minimal lag
    between them, not looping and waiting on each one in turn."""
    tickers = TICKERS_OF[triad_key]
    results = {}

    def worker(t):
        results[t] = place_order(t, side)

    threads = [threading.Thread(target=worker, args=(t,), daemon=True) for t in tickers]
    for th in threads:
        th.start()
    for th in threads:
        th.join(25)  # a bit above place_order's own 20s internal cap

    out = []
    for t in tickers:
        r = results.get(t) or {"ok": False, "error": "no response (timed out)"}
        r = dict(r)
        r["ticker"] = t
        out.append(r)
    return out


def _liquidate_one(ticker: str, pos_by_ticker: dict) -> dict:
    match = pos_by_ticker.get(ticker)
    if not match:
        return {"ok": False, "error": f"No open position in {ticker}.", "ticker": ticker}
    side = "BUY" if match["side"] == "SHORT" else "SELL"
    qty = int(match["qty"])
    try:
        price = snapshot_prices([ticker]).get(ticker, 0)
    except Exception:
        price = 0
    try:
        r = _with_timeout(_place_order_impl, 20, ticker, side, qty, price)
    except Exception as e:
        r = {"ok": False, "error": str(e)}
    r = dict(r)
    r["ticker"] = ticker
    return r


def liquidate_position(ticker: str) -> dict:
    """Close the FULL actual broker position for ticker in one MARKET order --
    fresh qty/side read from the broker's position list (not the budget-sized
    preview qty, which drifts off the real holding as price moves away from
    the $ budget)."""
    try:
        pos = positions()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    pos_by_ticker = {p["ticker"]: p for p in pos}
    return _liquidate_one(ticker, pos_by_ticker)


def liquidate_triad(triad_key: str) -> list:
    """Mass exit: flatten whatever this triad is actually holding, firing
    every leg's close order in parallel (same 'mass' philosophy as
    place_orders_mass). Tickers with no open position are skipped silently
    (not reported as a failure)."""
    tickers = TICKERS_OF[triad_key]
    try:
        pos = positions()
    except Exception as e:
        return [{"ok": False, "error": str(e), "ticker": t} for t in tickers]
    pos_by_ticker = {p["ticker"]: p for p in pos}
    held = [t for t in tickers if t in pos_by_ticker]
    if not held:
        return []

    results = {}

    def worker(t):
        results[t] = _liquidate_one(t, pos_by_ticker)

    threads = [threading.Thread(target=worker, args=(t,), daemon=True) for t in held]
    for th in threads:
        th.start()
    for th in threads:
        th.join(25)

    out = []
    for t in held:
        out.append(results.get(t) or {"ok": False, "error": "no response (timed out)", "ticker": t})
    return out


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Triad Pendulum</title>
<style>
  :root {
    --bg: #0b0f14; --panel: #131a22; --border: #243140; --text: #e6edf3;
    --muted: #8a99a8; --green: #22c55e; --red: #ef4444; --accent: #3b82f6;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px; background: var(--bg); color: var(--text);
    font-family: -apple-system, Segoe UI, Roboto, sans-serif;
  }
  h1 { font-size: 18px; margin: 0 0 4px; }
  h2 { font-size: 15px; margin: 0 0 10px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 16px; }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; padding: 16px; margin-bottom: 14px;
  }
  .triad-card { border-left: 3px solid var(--accent); }
  .meter { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; margin-bottom: 14px; }
  .pendulum {
    width: 72px; height: 72px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-weight: 700; font-size: 13px; color: #06130a;
    transition: background 0.4s ease; border: 3px solid rgba(255,255,255,0.15);
    flex-shrink: 0;
  }
  .pendulum.green { background: var(--green); }
  .pendulum.red { background: var(--red); color: #1a0505; }
  .pendulum.unknown { background: #374151; color: var(--muted); }
  .meter-text { font-size: 14px; }
  .meter-text .big { font-size: 17px; font-weight: 700; display: block; }
  .meter-text .lean { color: var(--muted); }
  .budget-row { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
  .budget-row label { color: var(--muted); font-size: 13px; }
  .budget-row input {
    background: #0e151c; border: 1px solid var(--border); color: var(--text);
    padding: 6px 10px; border-radius: 8px; width: 120px; font-size: 14px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th { text-align: left; color: var(--muted); font-weight: 500; font-size: 12px;
       text-transform: uppercase; letter-spacing: .03em; padding: 8px 6px; }
  td { padding: 10px 6px; border-top: 1px solid var(--border); }
  td.num, th.num { text-align: right; }
  .ticker { font-weight: 700; }
  .triad-tag { color: var(--muted); font-size: 11px; }
  .muted-cell { color: var(--muted); font-size: 12px; }
  button {
    border: none; border-radius: 8px; padding: 8px 16px; font-size: 13px;
    font-weight: 600; cursor: pointer; margin-left: 6px;
  }
  .buy { background: var(--green); color: #06130a; }
  .sell { background: var(--red); color: #1a0505; }
  .liquidate { background: #f59e0b; color: #1a1205; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  .mass-row { display: flex; gap: 10px; margin: 10px 0 16px; }
  .mass-buy, .mass-sell, .mass-exit {
    flex: 1; padding: 14px; font-size: 14px; letter-spacing: .02em;
  }
  .mass-buy { background: var(--green); color: #06130a; }
  .mass-sell { background: var(--red); color: #1a0505; }
  .mass-exit { background: #f59e0b; color: #1a1205; }
  .top-bar { display: flex; align-items: center; justify-content: space-between;
             flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .disclaimer-banner {
    background: #3a2a0a; border: 1px solid #f59e0b; color: #fcd34d;
    padding: 8px 14px; border-radius: 8px; font-size: 13px; margin-bottom: 12px;
  }
  .arm-btn {
    background: #374151; color: var(--text); padding: 8px 14px; border-radius: 8px;
  }
  .arm-btn.armed { background: var(--red); color: white; }
  #pinInput {
    background: #0e151c; border: 1px solid var(--border); color: var(--text);
    padding: 8px 10px; border-radius: 8px; width: 140px; font-size: 13px;
    margin-right: 6px;
  }
  .status { font-size: 12px; color: var(--muted); }
  .status.err { color: var(--red); }
  #log { font-family: ui-monospace, monospace; font-size: 13px; color: var(--muted);
         max-height: 260px; overflow-y: auto; }
  #log div { padding: 8px 0; border-bottom: 1px solid var(--border); }
  #log .ok { color: var(--green); }
  #log .fail { color: var(--red); }
  .balances { display: flex; gap: 28px; flex-wrap: wrap; }
  .stat { min-width: 120px; }
  .stat .label { color: var(--muted); font-size: 12px; text-transform: uppercase;
                 letter-spacing: .03em; }
  .stat .value { font-size: 20px; font-weight: 700; }
  .side-long { color: var(--green); font-weight: 600; }
  .side-short { color: var(--red); font-weight: 600; }
  .pl-pos { color: var(--green); }
  .pl-neg { color: var(--red); }
</style>
</head>
<body>
  <div class="disclaimer-banner">
    PAPER TRADING ONLY -- simulated fills via Alpaca's paper account, no real money at risk.
    Not investment advice. This build has no live-money mode.
  </div>

  <div class="top-bar">
    <div>
      <h1>Triad Pendulum</h1>
      <div class="sub" id="subline">connecting...</div>
    </div>
    <div id="armArea">
      <button class="arm-btn" id="armBtn">ARM</button>
      <span id="armForm" style="display:none">
        <input type="password" id="pinInput" placeholder="trade PIN" autocomplete="off">
        <button class="arm-btn" id="pinConfirmBtn">Confirm</button>
        <button class="arm-btn" id="pinCancelBtn">Cancel</button>
      </span>
    </div>
  </div>

  <div class="card">
    <div class="sub" style="margin-bottom:10px">Account balance (<span id="balEnv"></span>)</div>
    <div class="balances" id="balances">
      <div class="stat"><div class="label">Cash</div><div class="value" id="balCash">--</div></div>
      <div class="stat"><div class="label">Positions value</div><div class="value" id="balPositions">--</div></div>
      <div class="stat"><div class="label">Total account value</div><div class="value" id="balTotal">--</div></div>
    </div>
  </div>

  <div class="card">
    <div class="sub" style="margin-bottom:10px">Your actual positions (not the budget previews below)</div>
    <table>
      <thead>
        <tr><th>Ticker</th><th>Triad</th><th>Side</th><th class="num">Qty</th><th class="num">Avg Cost</th>
            <th class="num">Market Value</th><th class="num">P&L</th><th></th></tr>
      </thead>
      <tbody id="positions"><tr><td colspan="8" class="sub">No open positions</td></tr></tbody>
    </table>
  </div>

  <div id="triads"></div>

  <div class="card">
    <div class="sub">Activity</div>
    <div id="log"></div>
  </div>

<script>
let state = null;
let budgetDirty = {};

function fmtMoney(n) { return '$' + Number(n).toLocaleString(undefined, {maximumFractionDigits: 2}); }

function triadCardHtml(t) {
  return (
    '<div class="card triad-card">' +
      '<h2>' + t.name + ' — ' + t.anchor + ' / ' + t.bull + ' / ' + t.bear + '</h2>' +
      '<div class="meter">' +
        '<div class="pendulum unknown" id="pendulum-' + t.key + '">--</div>' +
        '<div class="meter-text">' +
          '<span class="big" id="meterHeadline-' + t.key + '">Waiting for data...</span>' +
          '<span id="meterDetail-' + t.key + '"></span><br>' +
          '<span class="lean" id="meterLean-' + t.key + '"></span>' +
        '</div>' +
      '</div>' +
      '<div class="budget-row">' +
        '<label for="budget-' + t.key + '">Budget for this triad ($)</label>' +
        '<input id="budget-' + t.key + '" type="number" step="100" min="0" value="' + t.budget + '">' +
      '</div>' +
      '<div class="mass-row">' +
        '<button class="mass-buy" id="massBuy-' + t.key + '" disabled>BUY ALL</button>' +
        '<button class="mass-sell" id="massSell-' + t.key + '" disabled>SELL ALL</button>' +
        '<button class="mass-exit" id="massExit-' + t.key + '" disabled>EXIT TRIAD</button>' +
      '</div>' +
      '<table>' +
        '<thead><tr><th>Ticker</th><th class="num">Price</th><th class="num">Qty</th>' +
            '<th class="num">Notional</th><th class="num">Cost of leverage</th><th></th></tr></thead>' +
        '<tbody id="rows-' + t.key + '"></tbody>' +
      '</table>' +
    '</div>'
  );
}

function ensureTriadCards(s) {
  const container = document.getElementById('triads');
  if (container.children.length === s.triads.length) return;
  container.innerHTML = s.triads.map(triadCardHtml).join('');
  for (const t of s.triads) {
    document.getElementById('budget-' + t.key).addEventListener('input', () => { budgetDirty[t.key] = true; });
    document.getElementById('budget-' + t.key).addEventListener('change', async (e) => {
      await fetch('/api/budget', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({triad: t.key, budget: e.target.value})
      });
      budgetDirty[t.key] = false;
      refresh();
    });
    document.getElementById('massBuy-' + t.key).addEventListener('click', () => massOrder(t.key, 'BUY'));
    document.getElementById('massSell-' + t.key).addEventListener('click', () => massOrder(t.key, 'SELL'));
    document.getElementById('massExit-' + t.key).addEventListener('click', () => exitTriad(t.key, t.name));
  }
}

function costCellHtml(r) {
  if (r.expense_ratio == null) return '<span class="muted-cell">anchor — n/a</span>';
  const er = (r.expense_ratio * 100).toFixed(2) + '% ER';
  if (r.drag_error) return '<span class="muted-cell" title="' + r.drag_error + '">' + er + ' · drag unavailable</span>';
  if (r.drag_annualized == null) return '<span class="muted-cell">' + er + '</span>';
  const a = r.drag_annualized;
  const cls = a <= 0 ? 'pl-neg' : 'pl-pos';
  const sign = a >= 0 ? '+' : '';
  return er + ' · <span class="' + cls + '">' + sign + a.toFixed(2) + '%/yr drag</span>';
}

function renderTriad(t) {
  const p = document.getElementById('pendulum-' + t.key);
  const headline = document.getElementById('meterHeadline-' + t.key);
  const detail = document.getElementById('meterDetail-' + t.key);
  const lean = document.getElementById('meterLean-' + t.key);
  if (t.meter_error || !t.meter) {
    p.className = 'pendulum unknown';
    p.textContent = '--';
    headline.textContent = t.meter_error ? ('200DMA unavailable: ' + t.meter_error) : 'Waiting for data...';
    detail.textContent = '';
    lean.textContent = '';
  } else {
    const m = t.meter;
    p.className = 'pendulum ' + m.color;
    p.textContent = m.state;
    headline.textContent = m.ticker + ' is ' + m.state + ' its ' + m.ma_period + '-day average';
    detail.textContent = ' — price ' + fmtMoney(m.price) + ' vs MA ' + fmtMoney(m.ma) +
                          ' (' + (m.pct_from_ma >= 0 ? '+' : '') + m.pct_from_ma.toFixed(2) + '%)';
    lean.textContent = 'Guidance only — lean ' + m.lean;
  }

  if (!budgetDirty[t.key]) document.getElementById('budget-' + t.key).value = t.budget;

  const tbody = document.getElementById('rows-' + t.key);
  tbody.innerHTML = '';
  for (const r of t.rows) {
    const tr = document.createElement('tr');
    const disabled = (!state.armed || r.qty < 1) ? 'disabled' : '';
    tr.innerHTML =
      '<td class="ticker">' + r.ticker + '</td>' +
      '<td class="num">' + (r.price ? fmtMoney(r.price) : '--') + '</td>' +
      '<td class="num">' + r.qty + '</td>' +
      '<td class="num">' + fmtMoney(r.notional) + '</td>' +
      '<td class="num">' + costCellHtml(r) + '</td>' +
      '<td style="text-align:right">' +
        '<button class="buy" ' + disabled + ' data-ticker="' + r.ticker + '" data-side="BUY">Buy</button>' +
        '<button class="sell" ' + disabled + ' data-ticker="' + r.ticker + '" data-side="SELL">Sell</button>' +
      '</td>';
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll('button').forEach(btn => {
    btn.addEventListener('click', () => placeOrder(btn.dataset.ticker, btn.dataset.side));
  });

  document.getElementById('massBuy-' + t.key).disabled = !state.armed;
  document.getElementById('massSell-' + t.key).disabled = !state.armed;
  document.getElementById('massExit-' + t.key).disabled = !state.armed;
}

function renderBalances(s) {
  document.getElementById('balEnv').textContent = s.trd_env;
  const cash = document.getElementById('balCash');
  const pos = document.getElementById('balPositions');
  const total = document.getElementById('balTotal');
  if (s.account_error || !s.account) {
    cash.textContent = pos.textContent = total.textContent = '--';
    return;
  }
  const a = s.account;
  cash.textContent = a.cash != null ? fmtMoney(a.cash) : '--';
  pos.textContent = a.market_val != null ? fmtMoney(a.market_val) : '--';
  total.textContent = a.total_assets != null ? fmtMoney(a.total_assets) : '--';
}

function renderPositions(s) {
  const tbody = document.getElementById('positions');
  if (s.positions_error) {
    tbody.innerHTML = '<tr><td colspan="8" class="sub">' + s.positions_error + '</td></tr>';
    return;
  }
  if (!s.positions || s.positions.length === 0) {
    tbody.innerHTML = '<tr><td colspan="8" class="sub">No open positions</td></tr>';
    return;
  }
  tbody.innerHTML = '';
  for (const p of s.positions) {
    const tr = document.createElement('tr');
    const plClass = (p.pl_val == null) ? '' : (p.pl_val >= 0 ? 'pl-pos' : 'pl-neg');
    const plText = (p.pl_val == null) ? '--' :
      fmtMoney(p.pl_val) + (p.pl_ratio != null ? ' (' + (p.pl_ratio >= 0 ? '+' : '') + p.pl_ratio.toFixed(2) + '%)' : '');
    const disabled = !s.armed ? 'disabled' : '';
    tr.innerHTML =
      '<td class="ticker">' + p.ticker + '</td>' +
      '<td class="triad-tag">' + (p.triad || '--') + '</td>' +
      '<td class="' + (p.side === 'SHORT' ? 'side-short' : 'side-long') + '">' + p.side + '</td>' +
      '<td class="num">' + p.qty + '</td>' +
      '<td class="num">' + (p.cost_price != null ? fmtMoney(p.cost_price) : '--') + '</td>' +
      '<td class="num">' + (p.market_val != null ? fmtMoney(p.market_val) : '--') + '</td>' +
      '<td class="num ' + plClass + '">' + plText + '</td>' +
      '<td style="text-align:right">' +
        '<button class="liquidate" ' + disabled + ' data-ticker="' + p.ticker + '">Liquidate</button>' +
      '</td>';
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll('button.liquidate').forEach(btn => {
    btn.addEventListener('click', () => liquidatePosition(btn.dataset.ticker));
  });
}

function renderTop(s) {
  const sub = document.getElementById('subline');
  const armBtn = document.getElementById('armBtn');
  armBtn.textContent = s.armed ? 'DISARM (' + s.trd_env + ')' : 'ARM (' + s.trd_env + ')';
  armBtn.className = 'arm-btn' + (s.armed ? ' armed' : '');
  if (s.armed) {
    document.getElementById('armForm').style.display = 'none';
    armBtn.style.display = '';
  }
  if (s.broker_error) {
    sub.className = 'status err';
    sub.textContent = s.broker_error;
  } else {
    sub.className = 'status';
    sub.textContent = (s.armed ? 'ARMED' : 'disarmed — dry run only') +
      ' · broker=' + s.broker + ' · trd_env=' + s.trd_env + ' · updated ' + s.ts;
  }
}

function logLine(text, cls) {
  const log = document.getElementById('log');
  const div = document.createElement('div');
  if (cls) div.className = cls;
  div.textContent = text;
  log.prepend(div);
  while (log.children.length > 60) log.removeChild(log.lastChild);
  return div;
}

async function refresh() {
  try {
    const res = await fetch('/api/state');
    state = await res.json();
    ensureTriadCards(state);
    renderTop(state);
    renderBalances(state);
    renderPositions(state);
    for (const t of state.triads) renderTriad(t);
  } catch (e) {
    logLine('refresh failed: ' + e, 'fail');
  }
}

async function placeOrder(ticker, side) {
  const entry = logLine(side + ' ' + ticker + ' — sending...');
  try {
    const res = await fetch('/api/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ticker, side})
    });
    const data = await res.json();
    if (data.ok) {
      entry.className = 'ok';
      entry.textContent = (data.mode === 'DRYRUN' ? 'DRYRUN ' : 'OK ') + side + ' ' + ticker +
               (data.qty ? (' x' + data.qty) : '') +
               (data.order_id ? (' -> ' + data.order_id) : '');
    } else {
      entry.className = 'fail';
      entry.textContent = 'FAIL ' + side + ' ' + ticker + ' — ' + data.error;
    }
  } catch (e) {
    entry.className = 'fail';
    entry.textContent = 'FAIL ' + side + ' ' + ticker + ' — ' + e;
  }
  refresh();
}

async function massOrder(triad, side) {
  const entry = logLine('MASS ' + side + ' ALL (' + triad + ') — sending...');
  try {
    const res = await fetch('/api/mass_order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({triad, side})
    });
    const data = await res.json();
    if (data.mode === 'DRYRUN') {
      entry.className = 'ok';
      entry.textContent = 'DRYRUN MASS ' + side + ' ALL (' + triad + ') — ' + data.note;
    } else {
      const okCount = data.results.filter(r => r.ok).length;
      entry.className = (okCount === data.results.length) ? 'ok' : 'fail';
      entry.textContent = 'MASS ' + side + ' ALL (' + triad + ') — ' + okCount + '/' + data.results.length + ' filled';
      for (const r of data.results) {
        logLine((r.ok ? 'OK ' : 'FAIL ') + side + ' ' + r.ticker +
                (r.qty ? (' x' + r.qty) : '') +
                (r.order_id ? (' -> ' + r.order_id) : '') +
                (r.error ? (' — ' + r.error) : ''),
                r.ok ? 'ok' : 'fail');
      }
    }
  } catch (e) {
    entry.className = 'fail';
    entry.textContent = 'FAIL MASS ' + side + ' ALL (' + triad + ') — ' + e;
  }
  refresh();
}

async function exitTriad(triad, name) {
  if (!confirm('Exit ALL open positions in ' + name + ' at market?')) return;
  const entry = logLine('EXIT TRIAD ' + name + ' — sending...');
  try {
    const res = await fetch('/api/liquidate_triad', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({triad})
    });
    const data = await res.json();
    if (data.mode === 'DRYRUN') {
      entry.className = 'ok';
      entry.textContent = 'DRYRUN EXIT TRIAD ' + name + ' — ' + data.note;
    } else if (!data.results || data.results.length === 0) {
      entry.className = 'ok';
      entry.textContent = 'EXIT TRIAD ' + name + ' — nothing open to exit';
    } else {
      const okCount = data.results.filter(r => r.ok).length;
      entry.className = (okCount === data.results.length) ? 'ok' : 'fail';
      entry.textContent = 'EXIT TRIAD ' + name + ' — ' + okCount + '/' + data.results.length + ' closed';
      for (const r of data.results) {
        logLine((r.ok ? 'OK ' : 'FAIL ') + 'EXIT ' + r.ticker +
                (r.qty ? (' x' + r.qty + ' ' + (r.side || '')) : '') +
                (r.order_id ? (' -> ' + r.order_id) : '') +
                (r.error ? (' — ' + r.error) : ''),
                r.ok ? 'ok' : 'fail');
      }
    }
  } catch (e) {
    entry.className = 'fail';
    entry.textContent = 'FAIL EXIT TRIAD ' + name + ' — ' + e;
  }
  refresh();
}

async function liquidatePosition(ticker) {
  if (!confirm('Liquidate the full ' + ticker + ' position at market?')) return;
  const entry = logLine('LIQUIDATE ' + ticker + ' — sending...');
  try {
    const res = await fetch('/api/liquidate', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ticker})
    });
    const data = await res.json();
    if (data.ok) {
      entry.className = 'ok';
      entry.textContent = (data.mode === 'DRYRUN' ? 'DRYRUN ' : 'OK ') + 'LIQUIDATE ' + ticker +
               (data.qty ? (' x' + data.qty + ' ' + data.side) : '') +
               (data.order_id ? (' -> ' + data.order_id) : '');
    } else {
      entry.className = 'fail';
      entry.textContent = 'FAIL LIQUIDATE ' + ticker + ' — ' + data.error;
    }
  } catch (e) {
    entry.className = 'fail';
    entry.textContent = 'FAIL LIQUIDATE ' + ticker + ' — ' + e;
  }
  refresh();
}

async function doDisarm() {
  const res = await fetch('/api/disarm', {method: 'POST'});
  const data = await res.json();
  if (!data.ok) logLine('DISARM failed: ' + data.error, 'fail');
  refresh();
}

async function doArm(pin) {
  if (state && state.requires_pin && !pin) {
    logLine('Enter your trade PIN first.', 'fail'); return;
  }
  const res = await fetch('/api/arm', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pwd: pin || ''})
  });
  const data = await res.json();
  document.getElementById('pinInput').value = '';
  if (!data.ok) {
    logLine('ARM failed: ' + data.error, 'fail');
  } else {
    document.getElementById('armForm').style.display = 'none';
    document.getElementById('armBtn').style.display = '';
  }
  refresh();
}

function doArmWithPin() {
  doArm(document.getElementById('pinInput').value);
}

document.getElementById('armBtn').addEventListener('click', () => {
  if (state && state.armed) {
    doDisarm();
  } else if (state && state.requires_pin) {
    document.getElementById('armBtn').style.display = 'none';
    document.getElementById('armForm').style.display = '';
    document.getElementById('pinInput').focus();
  } else {
    doArm();
  }
});

document.getElementById('pinConfirmBtn').addEventListener('click', doArmWithPin);
document.getElementById('pinInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') doArmWithPin();
});
document.getElementById('pinCancelBtn').addEventListener('click', () => {
  document.getElementById('pinInput').value = '';
  document.getElementById('armForm').style.display = 'none';
  document.getElementById('armBtn').style.display = '';
});

refresh();
setInterval(refresh, __REFRESH_MS__);
</script>
</body>
</html>
""".replace("__REFRESH_MS__", str(int(CFG.get("refresh_secs", 5)) * 1000))


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body: str):
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass  # quiet; app-level log_line() covers activity

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._html(PAGE)
        elif parsed.path == "/api/state":
            self._json(build_state())
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        global ARMED
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {}

        if parsed.path == "/api/arm":
            pwd = payload.get("pwd") or trade_pwd()
            if BROKER.requires_pin and not pwd:
                self._json({"ok": False, "error": "Enter your trade PIN to arm."})
                return
            with LOCK:
                _trade_pwd["value"] = pwd or None
                ARMED = True
            log_line(f"ARMED (broker={CFG.get('broker')}, trd_env={BROKER.trd_env_display})")
            self._json({"ok": True, "armed": True})

        elif parsed.path == "/api/disarm":
            with LOCK:
                ARMED = False
                _trade_pwd["value"] = None
            log_line("DISARMED")
            self._json({"ok": True, "armed": False})

        elif parsed.path == "/api/budget":
            triad = payload.get("triad")
            if triad not in TRIAD_BY_KEY:
                self._json({"ok": False, "error": "bad triad"})
                return
            try:
                b = float(payload.get("budget", _budgets[triad]))
                if b < 0:
                    raise ValueError
                _budgets[triad] = b
                log_line(f"{triad} budget set to ${b:,.2f}")
                self._json({"ok": True, "triad": triad, "budget": b})
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "invalid budget"})

        elif parsed.path == "/api/order":
            ticker = payload.get("ticker")
            side = payload.get("side")
            if ticker not in TICKER_TRIAD or side not in ("BUY", "SELL"):
                self._json({"ok": False, "error": "bad ticker/side"})
                return
            if not ARMED:
                log_line(f"DRYRUN {side} {ticker}")
                self._json({"ok": True, "mode": "DRYRUN",
                             "note": "DISARMED -- dry run only, nothing was placed."})
                return
            log_line(f"FIRE LIVE {side} {ticker}")
            result = place_order(ticker, side)
            result["mode"] = "LIVE"
            if result.get("ok"):
                log_line(f"  OK {side} {ticker} x{result.get('qty')} -> {result.get('order_id')}")
            else:
                log_line(f"  FAIL {side} {ticker} -> {result.get('error')}")
            self._json(result)

        elif parsed.path == "/api/mass_order":
            triad = payload.get("triad")
            side = payload.get("side")
            if triad not in TRIAD_BY_KEY or side not in ("BUY", "SELL"):
                self._json({"ok": False, "error": "bad triad/side"})
                return
            tickers = TICKERS_OF[triad]
            if not ARMED:
                log_line(f"DRYRUN MASS {side} ALL ({', '.join(tickers)})")
                self._json({"ok": True, "mode": "DRYRUN",
                             "note": "DISARMED -- dry run only, nothing was placed."})
                return
            log_line(f"FIRE LIVE MASS {side} ALL ({', '.join(tickers)})")
            results = place_orders_mass(triad, side)
            for r in results:
                if r.get("ok"):
                    log_line(f"  OK {side} {r['ticker']} x{r.get('qty')} -> {r.get('order_id')}")
                else:
                    log_line(f"  FAIL {side} {r['ticker']} -> {r.get('error')}")
            self._json({"ok": True, "mode": "LIVE", "results": results})

        elif parsed.path == "/api/liquidate":
            ticker = payload.get("ticker")
            if ticker not in TICKER_TRIAD:
                self._json({"ok": False, "error": "bad ticker"})
                return
            if not ARMED:
                log_line(f"DRYRUN LIQUIDATE {ticker}")
                self._json({"ok": True, "mode": "DRYRUN",
                             "note": "DISARMED -- dry run only, nothing was placed."})
                return
            log_line(f"FIRE LIVE LIQUIDATE {ticker}")
            result = liquidate_position(ticker)
            result["mode"] = "LIVE"
            if result.get("ok"):
                log_line(f"  OK LIQUIDATE {ticker} x{result.get('qty')} {result.get('side')} -> {result.get('order_id')}")
            else:
                log_line(f"  FAIL LIQUIDATE {ticker} -> {result.get('error')}")
            self._json(result)

        elif parsed.path == "/api/liquidate_triad":
            triad = payload.get("triad")
            if triad not in TRIAD_BY_KEY:
                self._json({"ok": False, "error": "bad triad"})
                return
            tickers = TICKERS_OF[triad]
            if not ARMED:
                log_line(f"DRYRUN EXIT TRIAD ({', '.join(tickers)})")
                self._json({"ok": True, "mode": "DRYRUN",
                             "note": "DISARMED -- dry run only, nothing was placed."})
                return
            log_line(f"FIRE LIVE EXIT TRIAD ({', '.join(tickers)})")
            results = liquidate_triad(triad)
            for r in results:
                if r.get("ok"):
                    log_line(f"  OK EXIT {r['ticker']} x{r.get('qty')} {r.get('side')} -> {r.get('order_id')}")
                else:
                    log_line(f"  FAIL EXIT {r['ticker']} -> {r.get('error')}")
            self._json({"ok": True, "mode": "LIVE", "results": results})

        else:
            self._json({"error": "not found"}, 404)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    triad_names = ", ".join(t["name"] for t in TRIADS)
    url = f"http://127.0.0.1:{PORT}"
    print(f"Triad Pendulum dashboard on {url}  "
          f"(broker={CFG.get('broker')}, trd_env={BROKER.trd_env_display}, "
          f"disarmed, triads: {triad_names})")
    # Opening the browser is a nice-to-have, never worth taking the server
    # down over -- a headless box with no default browser configured
    # should still serve the dashboard for someone to open by hand.
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
