"""Send a valid test webhook signal to the local SPX500 bridge server."""
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TF_MAP = {
    "M1": ("1", 1),
    "M5": ("5", 5),
    "M15": ("15", 15),
    "M30": ("30", 30),
    "H1": ("60", 60),
    "H4": ("240", 240),
    "D1": ("D", 1440),
}


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def active_timeframe(db_path: Path) -> tuple[str, int]:
    try:
        with sqlite3.connect(db_path, timeout=3) as conn:
            row = conn.execute("SELECT v FROM settings WHERE k='chart_tf'").fetchone()
        key = (row[0] if row else "M5").upper()
    except Exception:
        key = "M5"
    return TF_MAP.get(key, ("5", 5))


def main() -> None:
    direction = (sys.argv[1] if len(sys.argv) > 1 else "BUY").upper()
    if direction not in ("BUY", "SELL"):
        raise SystemExit("Usage: python send_test_signal.py [BUY|SELL]")

    env = load_env(Path(__file__).with_name(".env"))
    db_file = Path(env.get("DB_PATH", "bridge.db"))
    if not db_file.is_absolute():
        db_file = Path(__file__).with_name(db_file.name)
    tv_tf, tf_mins = active_timeframe(db_file)
    ist = timezone(timedelta(hours=5, minutes=30))
    # Set candle_time tf_mins ago so age since candle close is ~0s
    candle_open = (datetime.now(ist) - timedelta(minutes=tf_mins)).strftime("%Y-%m-%dT%H:%M:%S%z")
    sig_id = f"TEST_{int(datetime.now(timezone.utc).timestamp())}_{direction}"

    payload = {
        "token": env["WEBHOOK_TOKEN"],
        "strategy": "SPX500_UT_SUPERTREND",
        "symbol": "SPX500",
        "timeframe": tv_tf,
        "signal": direction,
        "utbot": direction,
        "supertrend": direction,
        "candle_closed": True,
        "candle_time": candle_open,
        "signal_id": sig_id,
    }

    req = urllib.request.Request(
        "http://127.0.0.1:8000/webhook",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(resp.status, resp.read().decode("utf-8"))
        print("Sent signal_id:", sig_id)


if __name__ == "__main__":
    main()
