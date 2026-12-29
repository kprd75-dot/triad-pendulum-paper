"""Broker abstraction for Triad Pendulum -- PUBLIC PAPER-TRADING BUILD.

This build ships Alpaca only, and brokers/alpaca.py hard-codes paper=True
regardless of config.json. There is no live-money path in this build at
all: it isn't a config flag someone could flip, the live branch doesn't
exist here. (The private moomoo/live-capable build is a separate copy,
not this one.)
"""
from .base import Broker


def create_broker(cfg: dict) -> Broker:
    name = cfg.get("broker", "alpaca")
    if name != "alpaca":
        raise RuntimeError(
            f"config.json: broker={name!r}, but this public paper-trading "
            f"build only supports 'alpaca'.")

    sub_cfg = cfg.get("brokers", {}).get(name)
    if sub_cfg is None:
        raise RuntimeError(
            f"config.json: broker={name!r} but brokers.{name} is missing.")

    from .alpaca import AlpacaBroker
    return AlpacaBroker(sub_cfg)
