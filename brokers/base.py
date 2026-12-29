"""Broker interface every implementation (moomoo, Alpaca, ...) satisfies.

All tickers passed in and returned are plain symbols ("SOXX", "TQQQ") --
any broker-specific code (moomoo's "US.SOXX", say) is built and stripped
inside the implementation, never seen by app.py. Every method raises on
failure (connection down, bad response, ...); app.py wraps each call with
its own wall-clock timeout and turns the exception into a page-level error
message, so implementations should not swallow errors or retry silently.
"""
from abc import ABC, abstractmethod


class Broker(ABC):
    # True only for a broker whose trade PIN/password must be supplied at
    # ARM time before it will place real orders (moomoo REAL). Alpaca and
    # moomoo SIMULATE authenticate entirely via config/env, so this is False
    # for them -- the dashboard skips the PIN prompt accordingly.
    requires_pin = False

    def check_connection(self) -> None:
        """Raise RuntimeError if the broker isn't reachable right now.
        Default: no-op: the first real call will surface the error."""
        return

    @abstractmethod
    def get_quotes(self, tickers: list) -> dict:
        """{ticker: last_price}. Omit a ticker from the dict rather than
        guessing a price for it if its quote isn't available."""

    @abstractmethod
    def get_daily_closes(self, ticker: str, days: int) -> dict:
        """{date_str ("YYYY-MM-DD"): close}, for roughly the trailing
        `days` trading days (a little slack either way is fine -- callers
        sort and slice). Used for the 200DMA meter and the realized
        cost-of-leverage calculation."""

    @abstractmethod
    def get_account_balance(self) -> dict:
        """{"cash": float|None, "total_assets": float|None,
        "market_val": float|None}, all in USD."""

    @abstractmethod
    def get_positions(self, tickers: list) -> list:
        """Open positions restricted to `tickers`, each a dict with
        ticker, side ("LONG"/"SHORT"), qty (always positive), cost_price,
        market_val, pl_val, pl_ratio (percent). Tickers with no open
        position are omitted."""

    @abstractmethod
    def place_order(self, ticker: str, side: str, qty: int, pin: str = None) -> dict:
        """side is "BUY" or "SELL", a plain MARKET/DAY order. Returns
        {"ok": True, "order_id": str} or {"ok": False, "error": str}. `pin`
        is only meaningful when requires_pin is True."""
