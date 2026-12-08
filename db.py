"""SQLite persistence layer for settings, signals, telemetry, commands, and trade history."""
import json
import sqlite3
import threading
import time
from datetime import datetime

import config

lock = threading.RLock()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with lock, connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings(
                k TEXT PRIMARY KEY,
                v TEXT
            );
            CREATE TABLE IF NOT EXISTS signals(
                id TEXT PRIMARY KEY,
                dir TEXT,
                candle_time TEXT,
                ts REAL,
                status TEXT
            );
            CREATE TABLE IF NOT EXISTS day_state(
                day TEXT PRIMARY KEY,
                initial_used INT,
                initial_sig TEXT
            );
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                type TEXT,
                detail TEXT,
                category TEXT DEFAULT 'SYSTEM'
            );
            CREATE TABLE IF NOT EXISTS market_candles(
                tf TEXT PRIMARY KEY,
                candles_json TEXT,
                updated_ts REAL
            );
            CREATE TABLE IF NOT EXISTS telemetry(
                id INTEGER PRIMARY KEY CHECK (id = 1),
                updated_ts REAL,
                balance REAL,
                equity REAL,
                free_margin REAL,
                margin_level REAL,
                managed_floating REAL,
                account_floating REAL,
                bid REAL,
                ask REAL,
                digits INT,
                spread_pts REAL,
                max_spread REAL,
                ea_win_start INT,
                ea_win_end INT,
                algo_allowed INT,
                init_dir INT,
                init_pid TEXT,
                rec_pid TEXT,
                positions_json TEXT
            );
            CREATE TABLE IF NOT EXISTS bot_telemetry(
                bot_id TEXT PRIMARY KEY,
                updated_ts REAL,
                balance REAL,
                equity REAL,
                free_margin REAL,
                margin_level REAL,
                managed_floating REAL,
                account_floating REAL,
                bid REAL,
                ask REAL,
                digits INT,
                spread_pts REAL,
                max_spread REAL,
                ea_win_start INT,
                ea_win_end INT,
                algo_allowed INT,
                init_dir INT,
                init_pid TEXT,
                rec_pid TEXT,
                margin_mode INT DEFAULT 2,
                st_dir INT DEFAULT 0,
                st_px REAL DEFAULT 0,
                ut_last TEXT DEFAULT 'NONE',
                positions_json TEXT
            );
            CREATE TABLE IF NOT EXISTS bot_day_state(
                bot_id TEXT NOT NULL,
                day TEXT NOT NULL,
                initial_used INT,
                initial_sig TEXT,
                PRIMARY KEY (bot_id, day)
            );
            CREATE TABLE IF NOT EXISTS commands(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT,
                ticket TEXT,
                sl REAL,
                tp REAL,
                status TEXT,
                result TEXT,
                ts REAL,
                bot_id TEXT DEFAULT 'normal'
            );
            CREATE TABLE IF NOT EXISTS trade_history(
                deal_id TEXT PRIMARY KEY,
                position_id TEXT,
                symbol TEXT,
                direction TEXT,
                role TEXT,
                volume REAL,
                entry_price REAL,
                exit_price REAL,
                profit REAL,
                commission REAL,
                swap REAL,
                net_profit REAL,
                reason INT,
                open_ts INT,
                close_ts INT,
                day TEXT,
                sl REAL DEFAULT 0,
                tp REAL DEFAULT 0,
                close_reason_text TEXT DEFAULT '',
                bot_id TEXT DEFAULT 'normal'
            );
            CREATE TABLE IF NOT EXISTS prediction_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL,
                target_ts REAL,
                horizon_sec INT,
                tf TEXT,
                entry_px REAL,
                pred_dir TEXT,
                pred_pct REAL,
                pred_pts REAL,
                prob_up REAL,
                regime TEXT,
                resolved INT DEFAULT 0,
                actual_px REAL DEFAULT 0,
                actual_pct REAL DEFAULT 0,
                actual_pts REAL DEFAULT 0,
                hit INT DEFAULT 0
            );
            """
        )
        sig_cols = {r["name"] for r in conn.execute("PRAGMA table_info(signals)")}
        if "bot_id" not in sig_cols:
            conn.execute("ALTER TABLE signals ADD COLUMN bot_id TEXT DEFAULT 'normal'")
        ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        if "category" not in ev_cols:
            conn.execute("ALTER TABLE events ADD COLUMN category TEXT DEFAULT 'SYSTEM'")
        if "bot_id" not in ev_cols:
            conn.execute("ALTER TABLE events ADD COLUMN bot_id TEXT DEFAULT 'normal'")
        cmd_cols = {r["name"] for r in conn.execute("PRAGMA table_info(commands)")}
        if "bot_id" not in cmd_cols:
            conn.execute("ALTER TABLE commands ADD COLUMN bot_id TEXT DEFAULT 'normal'")
        tr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trade_history)")}
        if "sl" not in tr_cols:
            conn.execute("ALTER TABLE trade_history ADD COLUMN sl REAL DEFAULT 0")
        if "tp" not in tr_cols:
            conn.execute("ALTER TABLE trade_history ADD COLUMN tp REAL DEFAULT 0")
        if "close_reason_text" not in tr_cols:
            conn.execute("ALTER TABLE trade_history ADD COLUMN close_reason_text TEXT DEFAULT ''")
        if "bot_id" not in tr_cols:
            conn.execute("ALTER TABLE trade_history ADD COLUMN bot_id TEXT DEFAULT 'normal'")

        # Migrate legacy single-bot telemetry & day_state rows into multi-bot tables once
        if not conn.execute("SELECT 1 FROM bot_telemetry WHERE bot_id='normal'").fetchone():
            leg_tel = conn.execute("SELECT * FROM telemetry WHERE id=1").fetchone()
            if leg_tel:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO bot_telemetry(
                        bot_id, updated_ts, balance, equity, free_margin, margin_level,
                        managed_floating, account_floating, bid, ask, digits,
                        spread_pts, max_spread, ea_win_start, ea_win_end,
                        algo_allowed, init_dir, init_pid, rec_pid, positions_json
                    ) VALUES ('normal', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        leg_tel["updated_ts"], leg_tel["balance"], leg_tel["equity"],
                        leg_tel["free_margin"], leg_tel["margin_level"], leg_tel["managed_floating"],
                        leg_tel["account_floating"], leg_tel["bid"], leg_tel["ask"], leg_tel["digits"],
                        leg_tel["spread_pts"], leg_tel["max_spread"], leg_tel["ea_win_start"],
                        leg_tel["ea_win_end"], leg_tel["algo_allowed"], leg_tel["init_dir"],
                        leg_tel["init_pid"], leg_tel["rec_pid"], leg_tel["positions_json"],
                    ),
                )
        conn.execute(
            """
            INSERT OR IGNORE INTO bot_day_state(bot_id, day, initial_used, initial_sig)
            SELECT 'normal', day, initial_used, initial_sig FROM day_state
            """
        )


def _setting_key(k: str, bot_id: str) -> str:
    b = config.normalize_bot_id(bot_id)
    return k if b == config.BOT_NORMAL else f"{b}:{k}"


def get_settings(bot_id: str = config.BOT_NORMAL) -> dict[str, str]:
    b = config.normalize_bot_id(bot_id)
    base = config.DEFAULT_SETTINGS if b == config.BOT_NORMAL else config.SHADOW7_DEFAULT_SETTINGS
    result = dict(base)
    with lock, connect() as conn:
        if b == config.BOT_NORMAL:
            for row in conn.execute("SELECT k, v FROM settings WHERE instr(k, ':') = 0"):
                result[row["k"]] = row["v"]
        else:
            prefix = f"{b}:"
            for row in conn.execute("SELECT k, v FROM settings WHERE k LIKE ?", (prefix + "%",)):
                result[row["k"][len(prefix):]] = row["v"]
    return result


def set_setting(k: str, v: object, bot_id: str = config.BOT_NORMAL) -> None:
    sk = _setting_key(k, bot_id)
    with lock, connect() as conn:
        conn.execute(
            "INSERT INTO settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (sk, str(v)),
        )


def classify_event(event_type: str) -> str:
    t = (event_type or "").upper()
    if "RECOVERY" in t:
        return "RECOVERY"
    if any(k in t for k in ("TRADE", "INITIAL_", "OPEN", "CLOSE")):
        return "TRADE"
    if any(k in t for k in ("SIGNAL", "WEBHOOK")):
        return "SIGNAL"
    if any(k in t for k in ("STOP", "LOCK", "LIMIT", "CUTOFF", "RISK", "AUTO_", "SETTINGS", "CLOSE_ALL")):
        return "RISK"
    if "CMD" in t:
        return "CMD"
    if "EMAIL" in t:
        return "EMAIL"
    return "SYSTEM"


def add_event(event_type: str, detail: object, category: str | None = None, bot_id: str = config.BOT_NORMAL) -> str:
    b = config.normalize_bot_id(bot_id)
    ts = datetime.now(config.IST).strftime("%Y-%m-%d %H:%M:%S")
    text = str(detail)[:500]
    raw_cat = (category or classify_event(event_type)).upper()
    cat = {"SAFETY": "RISK", "OFFLINE": "SYSTEM"}.get(raw_cat, raw_cat)
    with lock, connect() as conn:
        conn.execute(
            "INSERT INTO events(ts, type, detail, category, bot_id) VALUES(?, ?, ?, ?, ?)",
            (ts, event_type, text, cat, b),
        )
    return ts


def list_events(limit: int = 150, bot_id: str = config.BOT_NORMAL) -> list[dict]:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        rows = conn.execute(
            "SELECT id, ts, type, detail, COALESCE(category, 'SYSTEM') AS category FROM events WHERE COALESCE(bot_id, 'normal')=? ORDER BY id DESC LIMIT ?",
            (b, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def clear_events(bot_id: str = config.BOT_NORMAL) -> int:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        cur = conn.execute("DELETE FROM events WHERE COALESCE(bot_id, 'normal')=?", (b,))
        return cur.rowcount or 0


def save_candles(tf: str, candles: list[dict]) -> None:
    if not tf or not candles:
        return
    with lock, connect() as conn:
        conn.execute(
            """
            INSERT INTO market_candles(tf, candles_json, updated_ts) VALUES(?, ?, ?)
            
            ON CONFLICT(tf) DO UPDATE SET candles_json=excluded.candles_json, updated_ts=excluded.updated_ts
            """,
            (tf.upper(), json.dumps(candles), time.time()),
        )


def get_candles(tf: str) -> list[dict]:
    with lock, connect() as conn:
        row = conn.execute("SELECT candles_json FROM market_candles WHERE tf=?", (tf.upper(),)).fetchone()
    if not row:
        return []
    try:
        return json.loads(row["candles_json"] or "[]")
    except Exception:
        return []


def save_telemetry(data: dict, bot_id: str = config.BOT_NORMAL) -> None:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        conn.execute(
            """
            INSERT INTO bot_telemetry(
                bot_id, updated_ts, balance, equity, free_margin, margin_level,
                managed_floating, account_floating, bid, ask, digits,
                spread_pts, max_spread, ea_win_start, ea_win_end,
                algo_allowed, init_dir, init_pid, rec_pid,
                margin_mode, st_dir, st_px, ut_last, positions_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(bot_id) DO UPDATE SET
                updated_ts=excluded.updated_ts,
                balance=excluded.balance,
                equity=excluded.equity,
                free_margin=excluded.free_margin,
                margin_level=excluded.margin_level,
                managed_floating=excluded.managed_floating,
                account_floating=excluded.account_floating,
                bid=excluded.bid,
                ask=excluded.ask,
                digits=excluded.digits,
                spread_pts=excluded.spread_pts,
                max_spread=excluded.max_spread,
                ea_win_start=excluded.ea_win_start,
                ea_win_end=excluded.ea_win_end,
                algo_allowed=excluded.algo_allowed,
                init_dir=excluded.init_dir,
                init_pid=excluded.init_pid,
                rec_pid=excluded.rec_pid,
                margin_mode=excluded.margin_mode,
                st_dir=excluded.st_dir,
                st_px=excluded.st_px,
                ut_last=excluded.ut_last,
                positions_json=excluded.positions_json
            """,
            (
                b,
                time.time(),
                data.get("balance", 0.0),
                data.get("equity", 0.0),
                data.get("free_margin", 0.0),
                data.get("margin_level", 0.0),
                data.get("managed_floating", 0.0),
                data.get("account_floating", 0.0),
                data.get("bid", 0.0),
                data.get("ask", 0.0),
                data.get("digits", 1),
                data.get("spread_pts", 0.0),
                data.get("max_spread", 0.0),
                data.get("ea_win_start", 1140),
                data.get("ea_win_end", 1439),
                data.get("algo_allowed", 0),
                data.get("init_dir", 0),
                data.get("init_pid", "0"),
                data.get("rec_pid", "0"),
                data.get("margin_mode", 2),
                data.get("st_dir", 0),
                data.get("st_px", 0.0),
                data.get("ut_last", "NONE"),
                json.dumps(data.get("positions", [])),
            ),
        )


def get_telemetry(bot_id: str = config.BOT_NORMAL) -> dict:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        row = conn.execute("SELECT * FROM bot_telemetry WHERE bot_id = ?", (b,)).fetchone()
    if not row:
        return {"has_data": False, "positions": []}
    d = dict(row)
    d["has_data"] = True
    try:
        d["positions"] = json.loads(d.pop("positions_json") or "[]")
    except Exception:
        d["positions"] = []
    return d


def queue_command(action: str, ticket: str, sl: float = 0.0, tp: float = 0.0, bot_id: str = config.BOT_NORMAL) -> int:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        cur = conn.execute(
            "INSERT INTO commands(action, ticket, sl, tp, status, result, ts, bot_id) VALUES(?, ?, ?, ?, 'pending', '', ?, ?)",
            (action, str(ticket), sl, tp, time.time(), b),
        )
        return int(cur.lastrowid)


def pop_next_command(ttl_seconds: int = 60, bot_id: str = config.BOT_NORMAL) -> dict | None:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        conn.execute(
            "UPDATE commands SET status='expired' WHERE status='pending' AND COALESCE(bot_id, 'normal')=? AND ts < ?",
            (b, time.time() - ttl_seconds),
        )
        row = conn.execute(
            "SELECT id, action, ticket, sl, tp FROM commands WHERE status='pending' AND COALESCE(bot_id, 'normal')=? ORDER BY id LIMIT 1",
            (b,),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE commands SET status='sent' WHERE id=?", (row["id"],))
        return dict(row)


def update_command_result(cmd_id: int, status: str, result: str) -> None:
    with lock, connect() as conn:
        conn.execute(
            "UPDATE commands SET status=?, result=? WHERE id=?",
            (status, result[:300], cmd_id),
        )


def record_trade_history(item: dict, bot_id: str = config.BOT_NORMAL) -> bool:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        try:
            conn.execute(
                """
                INSERT INTO trade_history(
                    deal_id, position_id, symbol, direction, role, volume,
                    entry_price, exit_price, profit, commission, swap, net_profit,
                    reason, open_ts, close_ts, day, sl, tp, close_reason_text, bot_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(item["deal_id"]),
                    str(item["position_id"]),
                    str(item["symbol"]),
                    str(item["direction"]),
                    str(item["role"]),
                    float(item["volume"]),
                    float(item["entry_price"]),
                    float(item["exit_price"]),
                    float(item["profit"]),
                    float(item["commission"]),
                    float(item["swap"]),
                    float(item["net_profit"]),
                    int(item["reason"]),
                    int(item["open_ts"]),
                    int(item["close_ts"]),
                    str(item["day"]),
                    float(item.get("sl", 0.0)),
                    float(item.get("tp", 0.0)),
                    str(item.get("close_reason_text", "")),
                    b,
                ),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def get_day_stats(day: str, bot_id: str = config.BOT_NORMAL) -> dict:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        rows = conn.execute(
            "SELECT * FROM trade_history WHERE day=? AND COALESCE(bot_id, 'normal')=? ORDER BY close_ts DESC",
            (day, b),
        ).fetchall()
        
    trades = [dict(r) for r in rows]
    total = len(trades)
    wins = sum(1 for t in trades if t["net_profit"] > 0)
    losses = sum(1 for t in trades if t["net_profit"] < 0)
    today_pl = round(sum(t["net_profit"] for t in trades), 2)
    win_rate = round((wins / total) * 100, 1) if total else 0.0
    return {
        "today_pl": today_pl,
        "total_trades": total,
        "winning_trades": wins,
        "losing_trades": losses,
        "win_rate": win_rate,
        "trades": trades,
    }


def get_day_usage(day: str, bot_id: str = config.BOT_NORMAL) -> int:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        row = conn.execute("SELECT initial_used FROM bot_day_state WHERE bot_id=? AND day=?", (b, day)).fetchone()
    return int(row[0] or 0) if row else 0


def reset_day_state(day: str, bot_id: str = config.BOT_NORMAL) -> None:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        conn.execute(
            "INSERT INTO bot_day_state(bot_id, day, initial_used, initial_sig) VALUES(?, ?, 0, '') "
            "ON CONFLICT(bot_id, day) DO UPDATE SET initial_used=0, initial_sig=''",
            (b, day),
        )


def increment_day_usage(day: str, sig_id: str = "", bot_id: str = config.BOT_NORMAL) -> None:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        conn.execute(
            "INSERT INTO bot_day_state(bot_id, day, initial_used, initial_sig) VALUES(?, ?, 1, ?) "
            "ON CONFLICT(bot_id, day) DO UPDATE SET initial_used=initial_used+1, initial_sig=excluded.initial_sig",
            (b, day, sig_id),
        )


def list_recent_trades(limit: int = 20, bot_id: str = config.BOT_NORMAL) -> list[dict]:
    b = config.normalize_bot_id(bot_id)
    with lock, connect() as conn:
        rows = conn.execute(
            "SELECT * FROM trade_history WHERE COALESCE(bot_id, 'normal')=? ORDER BY close_ts DESC LIMIT ?",
            (b, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def maybe_log_prediction(
    horizon_sec: int,
    tf: str,
    entry_px: float,
    pred_dir: str,
    pred_pct: float,
    pred_pts: float,
    prob_up: float,
    regime: str,
    now_ts: float | None = None,
) -> bool:
    if not entry_px or entry_px <= 0:
        return False
    now = float(now_ts if now_ts is not None else time.time())
    hz = int(horizon_sec)
    min_gap = max(55.0, float(hz) - 2.0)
    with lock, connect() as conn:
        last = conn.execute(
            "SELECT ts FROM prediction_log WHERE horizon_sec=? ORDER BY id DESC LIMIT 1",
            (hz,),
        ).fetchone()
        if last and (now - float(last["ts"] or 0.0)) < min_gap:
            return False
        conn.execute(
            """
            INSERT INTO prediction_log(
                ts, target_ts, horizon_sec, tf, entry_px, pred_dir,
                pred_pct, pred_pts, prob_up, regime, resolved
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                now,
                now + float(hz),
                hz,
                str(tf or "M1").upper(),
                round(float(entry_px), 2),
                str(pred_dir or "FLAT").upper(),
                round(float(pred_pct), 4),
                round(float(pred_pts), 2),
                round(float(prob_up), 1),
                str(regime or "RANDOM_WALK"),
            ),
        )
        conn.execute(
            "DELETE FROM prediction_log WHERE id NOT IN (SELECT id FROM prediction_log ORDER BY id DESC LIMIT 500)"
        )
    return True


def resolve_due_predictions(current_px: float, now_ts: float | None = None) -> int:
    if not current_px or current_px <= 0:
        return 0
    now = float(now_ts if now_ts is not None else time.time())
    cur_px = float(current_px)
    updated = 0
    with lock, connect() as conn:
        rows = conn.execute(
            "SELECT id, target_ts, horizon_sec, entry_px, pred_dir FROM prediction_log WHERE resolved=0 AND target_ts<=?",
            (now,),
        ).fetchall()
        for r in rows:
            entry_px = float(r["entry_px"] or 0.0)
            if entry_px <= 0:
                conn.execute("UPDATE prediction_log SET resolved=1, hit=-1 WHERE id=?", (r["id"],))
                continue
            hz = int(r["horizon_sec"] or 60)
            stale_limit = max(600.0, float(hz) * 3.0)
            diff_pts = round(cur_px - entry_px, 2)
            diff_pct = round((diff_pts / entry_px) * 100.0, 4)
            if (now - float(r["target_ts"] or now)) > stale_limit or abs(diff_pts) < 0.05:
                hit_val = -1
            else:
                pred_dir = str(r["pred_dir"] or "").upper()
                if pred_dir == "UP":
                    hit_val = 1 if diff_pts > 0 else 0
                elif pred_dir == "DOWN":
                    hit_val = 1 if diff_pts < 0 else 0
                else:
                    hit_val = -1
            conn.execute(
                """
                UPDATE prediction_log
                SET resolved=1, actual_px=?, actual_pct=?, actual_pts=?, hit=?
                WHERE id=?
                """,
                (round(cur_px, 2), diff_pct, diff_pts, hit_val, r["id"]),
            )
            updated += 1
    return updated


def get_prediction_stats(limit_recent: int = 8) -> dict:
    def _empty_hz() -> dict:
        return {"total": 0, "hits": 0, "accuracy_pct": 0.0, "mae_pts": 0.0}

    out = {"h60": _empty_hz(), "h300": _empty_hz(), "pending": 0, "recent": []}
    with lock, connect() as conn:
        pend = conn.execute("SELECT COUNT(*) FROM prediction_log WHERE resolved=0").fetchone()
        out["pending"] = int(pend[0] or 0) if pend else 0

        for hz, key in ((60, "h60"), (300, "h300")):
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(CASE WHEN hit=1 THEN 1 ELSE 0 END), 0) AS hits,
                       COALESCE(AVG(ABS(actual_pts - pred_pts)), 0.0) AS mae
                FROM prediction_log
                WHERE resolved=1 AND horizon_sec=? AND hit IN (0, 1)
                """,
                (hz,),
            ).fetchone()
            total = int(row["cnt"] or 0) if row else 0
            hits = int(row["hits"] or 0) if row else 0
            mae = float(row["mae"] or 0.0) if row else 0.0
            out[key] = {
                "total": total,
                "hits": hits,
                "accuracy_pct": round((hits / total) * 100.0, 1) if total else 0.0,
                "mae_pts": round(mae, 2),
            }

        rec_rows = conn.execute(
            """
            SELECT ts, horizon_sec, tf, entry_px, pred_dir, pred_pts, actual_px, actual_pts, hit
            FROM prediction_log
            WHERE resolved=1
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(limit_recent),),
        ).fetchall()
    for r in rec_rows:
        hit_v = int(r["hit"] or 0)
        outcome = "HIT" if hit_v == 1 else ("FLAT" if hit_v < 0 else "MISS")
        out["recent"].append(
            {
                "time_ist": datetime.fromtimestamp(float(r["ts"] or 0.0), config.IST).strftime("%H:%M:%S"),
                "horizon_sec": int(r["horizon_sec"] or 60),
                "tf": r["tf"] or "M1",
                "entry_px": round(float(r["entry_px"] or 0.0), 1),
                "pred_dir": r["pred_dir"] or "FLAT",
                "pred_pts": round(float(r["pred_pts"] or 0.0), 2),
                "actual_px": round(float(r["actual_px"] or 0.0), 1),
                "actual_pts": round(float(r["actual_pts"] or 0.0), 2),
                "hit": hit_v == 1,
                "outcome": outcome,
            }
        )
    return out


def clear_prediction_log() -> int:
    with lock, connect() as conn:
        cur = conn.execute("DELETE FROM prediction_log")
        return cur.rowcount or 0
