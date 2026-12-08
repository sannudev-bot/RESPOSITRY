"""Application configuration, constants, and environment validation."""
import os
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _env(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, default)


WEBHOOK_TOKEN = _env("WEBHOOK_TOKEN")
EA_KEY = _env("EA_KEY")
PANEL_USER = _env("PANEL_USER")
PANEL_PASS = _env("PANEL_PASS")

if not all([WEBHOOK_TOKEN, EA_KEY, PANEL_USER, PANEL_PASS]):
    raise SystemExit("Set WEBHOOK_TOKEN, EA_KEY, PANEL_USER, PANEL_PASS (see env.example)")

ALLOWED_SYMBOLS = {s.strip() for s in (_env("ALLOWED_SYMBOLS", "SPX500") or "SPX500").split(",") if s.strip()}
RESET_HOUR_IST = int(_env("RESET_HOUR_IST", "19") or "19")
STALE_SECONDS = int(_env("STALE_SECONDS", "120") or "120")
SIGNAL_TTL_SECONDS = int(_env("SIGNAL_TTL_SECONDS", "60") or "60")
LOT_MIN = float(_env("LOT_MIN", "0.01") or "0.01")
LOT_MAX = float(_env("LOT_MAX", "10") or "10")
MAX_DAILY_TRADES_CAP = 20
TIMEFRAMES = {
    "M1": ({"1"}, 1),
    "M5": ({"5"}, 5),
    "M15": ({"15"}, 15),
    "M30": ({"30"}, 30),
    "H1": ({"60"}, 60),
    "H4": ({"240"}, 240),
    "D1": ({"D", "1D", "1440"}, 1440),
}
DB_PATH = _env("DB_PATH", "bridge.db") or "bridge.db"

BOT_NORMAL = "normal"
BOT_SHADOW7 = "shadow7"
VALID_BOTS = (BOT_NORMAL, BOT_SHADOW7)


def normalize_bot_id(bot_id: str | None) -> str:
    b = (bot_id or "").strip().lower()
    return b if b in VALID_BOTS else BOT_NORMAL


DEFAULT_SETTINGS = {
    "auto": "0",
    "stop": "0",
    "close_all": "0",
    "initial_lot": "0.10",
    "recovery_lot": "0.10",
    "tp": "50",
    "sl": "11.5",
    "rtp": "48.5",
    "rsl": "0",
    "start": "19:00",
    "end": "23:59",
    # Email notification defaults (editable from /panel)
    "email_enabled": _env("EMAIL_ENABLED", "0") or "0",
    "email_to": _env("EMAIL_TO", "") or "",
    "email_from": _env("MAIL_FROM", "") or "",
    "smtp_host": _env("SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com",
    "smtp_port": _env("SMTP_PORT", "587") or "587",
    "smtp_user": _env("SMTP_USER", "") or "",
    "smtp_pass": _env("SMTP_PASS", "") or "",
    "smtp_tls": _env("SMTP_TLS", "1") or "1",
    "notify_trades": "1",
    "notify_signals": "1",
    "notify_offline": "1",
    "notify_safety": "1",
    # Risk & money safety limits (0 = disabled for loss/profit limits)
    "daily_loss_limit": _env("DAILY_LOSS_LIMIT", "0") or "0",
    "daily_profit_target": _env("DAILY_PROFIT_TARGET", "0") or "0",
    "profit_close_open": "1",
    "max_lot": _env("MAX_LOT", "1.00") or "1.00",
    "max_daily_trades": _env("MAX_DAILY_TRADES", "1") or "1",
    "max_spread": _env("MAX_SPREAD_PTS", "3.0") or "3.0",
    "chart_tf": "M5",
    # Persistent bot running stopwatch (accumulated seconds + active start timestamp)
    "runtime_accum_sec": "0",
    "runtime_started_ts": "",
    "runtime_first_started_at": "",
}

SHADOW7_DEFAULT_SETTINGS = {
    "auto": "0",
    "stop": "0",
    "close_all": "0",
    "initial_lot": "0.10",
    "recovery_lot": "0.10",
    "tp": "6.0",
    "sl": "6.0",
    "rtp": "6.0",
    "rsl": "0",
    "start": "19:00",
    "end": "23:59",
    "daily_loss_limit": "0",
    "daily_profit_target": "0",
    "profit_close_open": "1",
    "max_lot": _env("MAX_LOT", "1.00") or "1.00",
    "max_daily_trades": "2",
    "max_spread": _env("MAX_SPREAD_PTS", "3.0") or "3.0",
    "chart_tf": "M5",
    "ut_key": "1.0",
    "ut_atr": "10",
    "st_factor": "3.0",
    "st_atr": "10",
    "runtime_accum_sec": "0",
    "runtime_started_ts": "",
    "runtime_first_started_at": "",
}
