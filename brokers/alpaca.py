"""Alpaca implementation of the Broker interface.

Needs `alpaca-py` (`pip install alpaca-py`) and an API key/secret -- no PIN,
no local gateway process (unlike moomoo/OpenD): auth is the key pair alone,
loaded once at startup from an env file beside this app, never typed into
the page.

Data note: Alpaca's free/base data plan serves the IEX feed, not full SIP
consolidated tape -- thin pre/post-market volume on IEX can show a stale or
off-tape last price for a few minutes around the open/close (same caveat
already noted in ../mu_fade_bot/common.py). Fine for RTH use; don't trust
it for pre-market decisions without upgrading the data plan.

PUBLIC PAPER-TRADING BUILD: `paper=True` is hard-coded below and ignores
whatever config.json says. This build has no live-money path -- it is not
a flag a user could flip in config.json, since the constructor never
reads one.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from .base import Broker
from ._paths import app_dir

try:
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import OrderSide, TimeInForce, PositionSide
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockLatestTradeRequest, StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
except ImportError:
    sys.exit("alpaca-py not installed. Run:  pip install alpaca-py")


class AlpacaBroker(Broker):
    requires_pin = False  # auth is the API key pair, loaded at startup

    def __init__(self, cfg: dict):
        env_file = cfg.get("env_file", ".env")
        here = app_dir()
        load_dotenv(here / env_file, override=True)

        api_key = os.environ.get(cfg.get("api_key_env", "ALPACA_API_KEY"))
        api_secret = os.environ.get(cfg.get("api_secret_env", "ALPACA_SECRET_KEY"))
        if not api_key or not api_secret:
            raise RuntimeError(
                f"Alpaca broker: {cfg.get('api_key_env', 'ALPACA_API_KEY')} / "
                f"{cfg.get('api_secret_env', 'ALPACA_SECRET_KEY')} not set in "
                f"{here / env_file} -- fill in an API key before running.")

        self.paper = True  # hard-coded -- public paper-trading build, not a config flag
        self.trading = TradingClient(api_key, api_secret, paper=self.paper)
        self.data = StockHistoricalDataClient(api_key, api_secret)

    @property
    def trd_env_display(self) -> str:
        return "PAPER"

    def check_connection(self) -> None:
        try:
            self.trading.get_account()
        except Exception as e:
            raise RuntimeError(f"Alpaca not reachable: {e}")

    def get_quotes(self, tickers: list) -> dict:
        req = StockLatestTradeRequest(symbol_or_symbols=tickers)
        trades = self.data.get_stock_latest_trade(req)
        return {t: float(trades[t].price) for t in tickers if t in trades}

    def get_daily_closes(self, ticker: str, days: int) -> dict:
        # Calendar days back wide enough to cover `days` trading days
        # (weekends + a handful of holidays), then trimmed by the caller.
        start = datetime.now(timezone.utc) - timedelta(days=int(days * 1.6) + 10)
        req = StockBarsRequest(
            symbol_or_symbols=ticker, timeframe=TimeFrame.Day,
            start=start, limit=days + 20,
        )
        bars = self.data.get_stock_bars(req)
        rows = bars[ticker] if ticker in bars.data else []
        return {b.timestamp.strftime("%Y-%m-%d"): float(b.close) for b in rows}

    def get_account_balance(self) -> dict:
        acct = self.trading.get_account()

        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        long_mv = num(acct.long_market_value) or 0.0
        short_mv = num(acct.short_market_value) or 0.0
        return {
            "cash": num(acct.cash),
            "total_assets": num(acct.portfolio_value),
            "market_val": long_mv + short_mv,
        }

    def get_positions(self, tickers: list) -> list:
        wanted = set(tickers)
        out = []
        for p in self.trading.get_all_positions():
            if p.symbol not in wanted:
                continue

            def num(v):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            out.append({
                "ticker": p.symbol,
                "side": "SHORT" if p.side == PositionSide.SHORT else "LONG",
                "qty": abs(num(p.qty) or 0),
                "cost_price": num(p.avg_entry_price),
                "market_val": num(p.market_value),
                "pl_val": num(p.unrealized_pl),
                "pl_ratio": (num(p.unrealized_plpc) or 0) * 100,
            })
        return out

    def place_order(self, ticker: str, side: str, qty: int, pin: str = None) -> dict:
        try:
            order = self.trading.submit_order(MarketOrderRequest(
                symbol=ticker, qty=qty,
                side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
            ))
            return {"ok": True, "order_id": str(order.id)}
        except Exception as e:
            return {"ok": False, "error": str(e)}
