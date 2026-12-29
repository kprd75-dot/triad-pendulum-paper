"""Where config.json/.env/logs live -- next to the running .exe when
PyInstaller has frozen this app into one, next to the project folder when
run as a plain script with `python app.py`. Both app.py and any broker
that reads its own file (brokers/alpaca.py's .env) import `app_dir()`
instead of computing this themselves, so there's exactly one place that
knows about frozen vs. script mode.
"""
import sys
from pathlib import Path


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent
