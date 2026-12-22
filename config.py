"""
EEYCASCADE CEX configuration.
Set credentials as Render environment variables; never put API keys in the browser.
"""
import os

EXCHANGE_IDS = {
    "bybit": "bybit",
    "bitget": "bitget",
    "mexc": "mexc",
    "okx": "okx",
    "gateio": "gateio",
    "kucoin": "kucoinfutures",
}
DEFAULT_EXCHANGE = os.getenv("DEFAULT_EXCHANGE", "okx").lower()
DEFAULT_SYMBOL = os.getenv("DEFAULT_SYMBOL", "BTC/USDT:USDT")
DEFAULT_TIMEFRAME = "5m"
DASH_USER = os.getenv("DASH_USER", "admin")
DASH_PASS = os.getenv("DASH_PASS", "")
LIVE_TRADING_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
