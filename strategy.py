"""Signal validation, trading window checks, and day-reset logic."""
import hmac
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import config
import db


def parse_hm(s: str) -> int:
    h, m = s.strip().split(":")
    hh, mm = int(h), int(m)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("invalid time")
    return hh * 60 + mm


def in_window(ist: datetime, start: str, end: str) -> bool:
    m, s, e = ist.hour * 60 + ist.minute, parse_hm(start), parse_hm(end)
    return s <= m <= e if s <= e else (m >= s or m <= e)


def trading_day(ist: datetime) -> str:
    return (ist - timedelta(hours=config.RESET_HOUR_IST)).strftime("%Y%m%d")


def reason_label(code: int) -> str:
    return {
        0: "Client",
        1: "Mobile",
        2: "Web",
        3: "Manual / Panel",
        4: "SL Hit",
        5: "TP Hit",
        6: "Stop Out",
        7: "Expert / Risk",
    }.get(code, f"Code {code}")


def sync_runtime_state(bot_id: str = config.BOT_NORMAL) -> dict:
    """Start, resume, or pause the persistent bot running timer based on auto/stop flags."""
    b = config.normalize_bot_id(bot_id)
    with db.lock:
        s = db.get_settings(b)
        active = (s.get("auto") == "1") and (s.get("stop") != "1")
        accum = float(s.get("runtime_accum_sec") or 0.0)
        started_raw = (s.get("runtime_started_ts") or "").strip()
        first_at = (s.get("runtime_first_started_at") or "").strip()
        now = time.time()

        if active and not started_raw:
            db.set_setting("runtime_started_ts", f"{now:.3f}", bot_id=b)
            if not first_at:
                first_at = datetime.now(config.IST).strftime("%Y-%m-%d %H:%M:%S IST")
                db.set_setting("runtime_first_started_at", first_at, bot_id=b)
            started_raw = f"{now:.3f}"
        elif not active and started_raw:
            accum += max(0.0, now - float(started_raw))
            db.set_setting("runtime_accum_sec", f"{accum:.3f}", bot_id=b)
            db.set_setting("runtime_started_ts", "", bot_id=b)
            started_raw = ""

        elapsed = accum + (max(0.0, now - float(started_raw)) if started_raw else 0.0)
        return {
            "running": active,
            "elapsed_sec": int(elapsed),
            "first_started_at": first_at,
        }


def perform_day_reset(source: str = "panel", bot_id: str = config.BOT_NORMAL) -> tuple[bool, str]:
    """Reset today's initial-trade counter on server DB and queue RESET_DAY on MT5 EA."""
    import notifier  # local import avoids circular dependency at module load

    b = config.normalize_bot_id(bot_id)
    with db.lock:
        tel = db.get_telemetry(b)
        if tel.get("positions"):
            return False, "Close all open positions first"
        day = trading_day(datetime.now(config.IST))
        db.reset_day_state(day, bot_id=b)
        db.set_setting("close_all", "0", bot_id=b)
        db.set_setting("stop", "0", bot_id=b)
        cmd_id = db.queue_command("RESET_DAY", "0", bot_id=b)
        notifier.notify_event("day_reset", f"day {day} reset (cmd #{cmd_id}) via {source}", notify=True, category="safety", bot_id=b)
    return True, day


def reset_runtime_state(bot_id: str = config.BOT_NORMAL) -> dict:
    """Explicitly zero out the running timer (only called by manual Reset button)."""
    b = config.normalize_bot_id(bot_id)
    with db.lock:
        s = db.get_settings(b)
        active = (s.get("auto") == "1") and (s.get("stop") != "1")
        now = time.time()
        db.set_setting("runtime_accum_sec", "0", bot_id=b)
        if active:
            first_at = datetime.now(config.IST).strftime("%Y-%m-%d %H:%M:%S IST")
            db.set_setting("runtime_started_ts", f"{now:.3f}", bot_id=b)
            db.set_setting("runtime_first_started_at", first_at, bot_id=b)
        else:
            db.set_setting("runtime_started_ts", "", bot_id=b)
            db.set_setting("runtime_first_started_at", "", bot_id=b)
            first_at = ""
        return {"running": active, "elapsed_sec": 0, "first_started_at": first_at}


def process_signal(payload: dict, bot_id: str | None = None) -> tuple[bool, str]:
    b = config.normalize_bot_id(bot_id or payload.get("bot"))
    if not hmac.compare_digest(str(payload.get("token", "")), config.WEBHOOK_TOKEN or ""):
        return False, "bad_token"
    if payload.get("strategy") != "SPX500_UT_SUPERTREND":
        return False, "bad_strategy"
    if str(payload.get("symbol", "")) not in config.ALLOWED_SYMBOLS:
        return False, "bad_symbol"
    active_tf = (db.get_settings(b).get("chart_tf") or "M5").upper()
    if active_tf not in config.TIMEFRAMES:
        active_tf = "M5"
    tv_codes, tf_minutes = config.TIMEFRAMES[active_tf]
    if str(payload.get("timeframe", "")).strip().upper() not in tv_codes:
        return False, f"bad_timeframe(expected_{active_tf})"
    if payload.get("candle_closed") is not True:
        return False, "candle_not_closed"

    sig = str(payload.get("signal", "")).upper()
    ut = str(payload.get("utbot", "")).upper()
    st = str(payload.get("supertrend", "")).upper()
    if sig not in ("BUY", "SELL") or ut != sig or st != sig:
        return False, "indicators_disagree"

    sid = str(payload.get("signal_id", ""))
    if not sid or len(sid) > 120:
        return False, "bad_signal_id"

    try:
        ct = datetime.strptime(str(payload.get("candle_time")), "%Y-%m-%dT%H:%M:%S%z")
    except Exception:
        return False, "bad_candle_time"

    now = datetime.now(timezone.utc)
    age = (now - (ct + timedelta(minutes=tf_minutes))).total_seconds()
    if age < -10 or age > config.STALE_SECONDS:
        return False, f"stale_or_future({int(age)}s)"

    ist = now.astimezone(config.IST)
    with db.lock, db.connect() as conn:
        try:
            conn.execute(
                "INSERT INTO signals(id, dir, candle_time, ts, status, bot_id) VALUES(?, ?, ?, ?, ?, ?)",
                (sid, sig, str(payload.get("candle_time")), time.time(), "received", b),
            )
        except sqlite3.IntegrityError:
            return False, "duplicate"

        s = db.get_settings(b)
        reason = None
        day = trading_day(ist)
        today_pl = db.get_day_stats(day, bot_id=b)["today_pl"]
        tel = db.get_telemetry(b)
        live_pl = today_pl + float(tel.get("managed_floating", 0.0) if tel.get("has_data") else 0.0)
        loss_lim = float(s.get("daily_loss_limit") or 0.0)
        prof_tgt = float(s.get("daily_profit_target") or 0.0)

        if s["auto"] != "1":
            reason = "auto_off"
        elif s["stop"] == "1":
            reason = "emergency_stop"
        elif loss_lim > 0 and live_pl <= -loss_lim:
            reason = "daily_loss_limit_reached"
        elif prof_tgt > 0 and today_pl >= prof_tgt:
            reason = "daily_profit_target_reached"
        elif not in_window(ist, s["start"], s["end"]):
            reason = "outside_window"
        else:
            max_trades = max(1, min(config.MAX_DAILY_TRADES_CAP, int(float(s.get("max_daily_trades") or 1))))
            conn.execute("INSERT OR IGNORE INTO bot_day_state(bot_id, day, initial_used, initial_sig) VALUES(?, ?, 0, '')", (b, day))
            used_count = int(conn.execute("SELECT initial_used FROM bot_day_state WHERE bot_id=? AND day=?", (b, day)).fetchone()[0] or 0)
            if used_count >= max_trades:
                reason = "initial_already_used" if max_trades <= 1 else f"daily_trade_limit_reached({used_count}/{max_trades})"

        if reason:
            conn.execute("UPDATE signals SET status=? WHERE id=?", ("rejected:" + reason, sid))
            return False, reason

        conn.execute("UPDATE bot_day_state SET initial_used=initial_used+1, initial_sig=? WHERE bot_id=? AND day=?", (sid, b, day))
        conn.execute("UPDATE signals SET status='pending' WHERE id=?", (sid,))
    return True, "queued"


def evaluate_bot_brain(s: dict[str, str], tel: dict, bot_id: str = config.BOT_NORMAL) -> dict:
    b = config.normalize_bot_id(bot_id)
    now_ist = datetime.now(config.IST)
    hb = float(s.get("ea_hb", 0) or 0)
    hb_age = int(time.time() - hb) if hb > 0 else None
    ea_online = hb_age is not None and hb_age < 30
    algo_ok = bool(tel.get("algo_allowed", 0)) if tel.get("has_data") else False

    win_ok = in_window(now_ist, s.get("start", "19:00"), s.get("end", "23:59"))
    auto_on = s.get("auto") == "1"
    stop_on = s.get("stop") == "1"
    ea_status = s.get("ea_status") or "UNKNOWN"

    spread = float(tel.get("spread_pts", 0) or 0)
    max_spread = float(s.get("max_spread") if s.get("max_spread") not in (None, "") else (tel.get("max_spread", 0) or 0))
    spread_ok = (max_spread <= 0) or (spread <= max_spread)

    day = trading_day(now_ist)
    today_pl = db.get_day_stats(day, bot_id=b)["today_pl"]
    live_pl = today_pl + (float(tel.get("managed_floating", 0.0)) if tel.get("has_data") else 0.0)
    loss_lim = float(s.get("daily_loss_limit") or 0.0)
    prof_tgt = float(s.get("daily_profit_target") or 0.0)
    loss_hit = loss_lim > 0 and live_pl <= -loss_lim
    profit_hit = prof_tgt > 0 and today_pl >= prof_tgt

    margin_mode = int(tel.get("margin_mode", 2)) if tel.get("has_data") else 2
    netting_warn = (b == config.BOT_SHADOW7 and tel.get("has_data") and margin_mode == 0)

    ea_win_mismatch = False
    if tel.get("has_data"):
        ea_s = int(tel.get("ea_win_start", 0))
        ea_e = int(tel.get("ea_win_end", 1439))
        m = now_ist.hour * 60 + now_ist.minute
        ea_win_ok = (ea_s <= m <= ea_e) if ea_s <= ea_e else (m >= ea_s or m <= ea_e)
        if win_ok and not ea_win_ok:
            ea_win_mismatch = True

    blockers = []
    if not ea_online:
        blockers.append("MT5 EA offline")
    elif not tel.get("has_data"):
        blockers.append("Waiting for EA telemetry")
    elif not algo_ok:
        blockers.append("MT5 Algo Trading disabled")
    if netting_warn:
        blockers.append("Account is NETTING mode (Hedging needed for 2 bots)")
    if stop_on:
        blockers.append("Emergency stop active")
    if not auto_on:
        blockers.append("Auto trading OFF")
    if loss_hit:
        blockers.append(f"Daily loss limit hit (${live_pl:.2f} <= -${loss_lim:.2f})")
    if profit_hit:
        blockers.append(f"Daily profit target hit (${today_pl:.2f} >= ${prof_tgt:.2f})")
    if not win_ok:
        blockers.append(f"Outside window ({s.get('start')}-{s.get('end')} IST)")
    elif ea_win_mismatch:
        blockers.append("EA input window blocks current IST time")
    if ea_status in ("LOCKED", "COMPLETE"):
        blockers.append(f"Day {ea_status.lower()}")
    elif ea_status in ("INITIAL_OPEN", "RECOVERY_OPEN"):
        blockers.append(f"Position active ({ea_status})")
    if tel.get("has_data") and not spread_ok:
        blockers.append(f"Spread high ({spread:.1f} > {max_spread:.1f})")

    if not blockers:
        if b == config.BOT_SHADOW7:
            headline = f"Ready — watching {s.get('chart_tf', 'M5')} closed bar for UT+Supertrend match"
        else:
            headline = "Ready — waiting for confirmed signal"
    else:
        headline = blockers[0]

    risk_text = f"Loss ${max(0.0, -live_pl):.2f} / ${loss_lim:.2f}" if loss_lim > 0 else "No Loss Limit (0)"
    checks = [
        {"name": "EA Connection", "ok": ea_online, "text": f"ONLINE ({hb_age}s ago)" if ea_online else "OFFLINE"},
        {"name": "MT5 Algo Trading", "ok": algo_ok, "text": "ENABLED" if algo_ok else ("DISABLED" if tel.get("has_data") else "UNKNOWN")},
        {"name": "Auto Trading", "ok": auto_on, "text": "ON" if auto_on else "OFF"},
        {"name": "Emergency Stop", "ok": not stop_on, "text": "CLEAR" if not stop_on else "ACTIVE"},
        {"name": "Daily Risk Guard", "ok": not loss_hit and not profit_hit, "text": risk_text},
        {"name": "Trading Window", "ok": win_ok and not ea_win_mismatch, "text": "IN WINDOW" if (win_ok and not ea_win_mismatch) else ("EA INPUT MISMATCH" if ea_win_mismatch else f"CLOSED ({s.get('start')}-{s.get('end')})")},
        {"name": "Spread Filter", "ok": spread_ok, "text": f"{spread:.1f} / {max_spread:.1f} pts" if tel.get("has_data") else "Waiting"},
        {"name": "Daily Slot", "ok": ea_status == "WAITING", "text": ea_status},
    ]
    if b == config.BOT_SHADOW7:
        st_dir = int(tel.get("st_dir", 0) or 0)
        st_px = float(tel.get("st_px", 0) or 0)
        st_lbl = "GREEN BUY SHADOW" if st_dir < 0 else ("RED SELL SHADOW" if st_dir > 0 else "WAITING")
        if st_px > 0:
            st_lbl += f" ({st_px:.1f})"
        checks.append({"name": "Supertrend Shadow", "ok": st_dir != 0, "text": st_lbl})
        if tel.get("has_data"):
            checks.append({"name": "MT5 Margin Mode", "ok": margin_mode != 0, "text": "HEDGING OK" if margin_mode != 0 else "NETTING (CONFLICT RISK)"})

    return {
        "ready": len(blockers) == 0,
        "headline": headline,
        "blockers": blockers,
        "checks": checks,
        "now_ist": now_ist.strftime("%H:%M:%S IST"),
    }


def _ema_last(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def evaluate_signal_probability(candles: list[dict], bid: float = 0.0, tf: str = "M5") -> dict:
    """Estimate live directional BUY/SELL probability (%) from recent Octa MT5 bars and tick price."""
    if len(candles) < 21:
        return {
            "ready": False,
            "tf": tf,
            "buy_pct": 50,
            "sell_pct": 50,
            "bias": "NEUTRAL",
            "rsi": 50.0,
            "ema_trend": "FLAT",
            "summary": f"{tf} · Waiting for 21+ bars ({len(candles)})",
        }

    closes = [float(c["c"]) for c in candles]
    live_px = float(bid) if bid and bid > 0 else closes[-1]
    series = closes[:-1] + [live_px]

    ema9 = _ema_last(series[-40:], 9)
    ema21 = _ema_last(series[-60:], 21)

    deltas = [series[i] - series[i - 1] for i in range(-14, 0)]
    gains = sum(d for d in deltas if d > 0) / 14.0
    losses = sum(-d for d in deltas if d < 0) / 14.0
    if losses == 0.0:
        rsi = 100.0 if gains > 0 else 50.0
    else:
        rs = gains / losses
        rsi = 100.0 - (100.0 / (1.0 + rs))

    trs = []
    for i in range(-14, 0):
        c_cur = candles[i]
        prev_c = float(candles[i - 1]["c"])
        hi, lo = float(c_cur["h"]), float(c_cur["l"])
        trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
    atr = max(sum(trs) / len(trs), 1e-6)

    score = 0.0
    score += 10.0 if ema9 > ema21 else (-10.0 if ema9 < ema21 else 0.0)
    if live_px > ema9 and live_px > ema21:
        score += 10.0
    elif live_px < ema9 and live_px < ema21:
        score -= 10.0

    score += max(-15.0, min(15.0, (rsi - 50.0) * 0.5))
    roc_norm = (live_px - series[-6]) / (atr * 2.0)
    score += max(-10.0, min(10.0, roc_norm * 10.0))

    bar_delta = (live_px - float(candles[-1]["o"])) / atr
    score += max(-5.0, min(5.0, bar_delta * 5.0))

    buy_pct = max(15, min(85, int(round(50.0 + score * 0.7))))
    sell_pct = 100 - buy_pct
    bias = "BUY" if buy_pct >= 55 else ("SELL" if sell_pct >= 55 else "NEUTRAL")
    ema_trend = "UP" if ema9 > ema21 else ("DOWN" if ema9 < ema21 else "FLAT")
    arrow = "↑" if ema_trend == "UP" else ("↓" if ema_trend == "DOWN" else "→")

    return {
        "ready": True,
        "tf": tf,
        "buy_pct": buy_pct,
        "sell_pct": sell_pct,
        "bias": bias,
        "rsi": round(rsi, 1),
        "ema_trend": ema_trend,
        "summary": f"{tf} · EMA {arrow} · RSI {rsi:.0f}",
    }


def compute_loss_factor(
    trades: list[dict],
    today_pl: float = 0.0,
    floating_pl: float = 0.0,
    daily_loss_limit: float = 0.0,
) -> dict:
    """Compute realized Loss Factor (gross_loss / gross_profit), loss rate %, and daily risk usage."""
    total = len(trades)
    gross_profit = round(sum(float(t["net_profit"]) for t in trades if float(t["net_profit"]) > 0), 2)
    gross_loss = round(abs(sum(float(t["net_profit"]) for t in trades if float(t["net_profit"]) < 0)), 2)
    losses = sum(1 for t in trades if float(t["net_profit"]) < 0)
    loss_rate_pct = round((losses / total) * 100.0, 1) if total else 0.0

    if gross_profit > 0:
        ratio = round(gross_loss / gross_profit, 2)
        display = f"{ratio:.2f}x"
        level = "ok" if ratio < 1.0 else ("warn" if ratio <= 1.5 else "bad")
    elif gross_loss > 0:
        ratio = None
        display = "INF"
        level = "bad"
    else:
        ratio = 0.0
        display = "0.00x"
        level = "ok"

    live_pl = today_pl + floating_pl
    risk_used_pct = None
    if daily_loss_limit and daily_loss_limit > 0:
        risk_used_pct = round(min(100.0, max(0.0, -live_pl) / daily_loss_limit * 100.0), 1)

    if total == 0:
        summary = "No closed trades yet"
    else:
        summary = f"Loss {loss_rate_pct:.0f}% ({losses}L/{total}) · -${gross_loss:.2f}"
        if risk_used_pct is not None:
            summary += f" · Risk {risk_used_pct:.0f}%"

    return {
        "ratio": ratio,
        "display": display,
        "level": level,
        "total_trades": total,
        "losing_trades": losses,
        "loss_rate_pct": loss_rate_pct,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "risk_used_pct": risk_used_pct,
        "summary": summary,
    }


def _rma_atr_series(bars: list[dict], period: int) -> list[float | None]:
    atr: list[float | None] = [None] * len(bars)
    if len(bars) < period or period < 1:
        return atr
    sum_tr = 0.0
    prev_atr = 0.0
    for i, b in enumerate(bars):
        hi, lo = float(b["h"]), float(b["l"])
        if i == 0:
            tr = hi - lo
        else:
            prev_c = float(bars[i - 1]["c"])
            tr = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
        if i < period - 1:
            sum_tr += tr
        elif i == period - 1:
            sum_tr += tr
            prev_atr = sum_tr / period
            atr[i] = prev_atr
        else:
            prev_atr = (prev_atr * (period - 1) + tr) / period
            atr[i] = prev_atr
    return atr


def evaluate_shadow_snapshot(candles: list[dict], s: dict[str, str], tel: dict) -> dict:
    """Compute live IST window + closed-bar Supertrend(10,3) & UT Bot(1,10) status for /lite."""
    now_ist = datetime.now(config.IST)
    start_s = s.get("start", "19:00")
    end_s = s.get("end", "23:59")
    try:
        win_ok = in_window(now_ist, start_s, end_s)
    except Exception:
        win_ok = False

    ut_key = float(s.get("ut_key") or 1.0)
    ut_atr_len = max(2, int(float(s.get("ut_atr") or 10)))
    st_factor = float(s.get("st_factor") or 3.0)
    st_atr_len = max(2, int(float(s.get("st_atr") or 10)))

    st_dir = int(tel.get("st_dir") or 0) if tel.get("has_data") else 0
    st_px = float(tel.get("st_px") or 0.0) if tel.get("has_data") else 0.0
    ut_closed = "NOTHING"
    last_ut = "NOTHING"

    bars = candles[:-1] if len(candles) >= 2 else []
    if len(bars) >= max(ut_atr_len, st_atr_len) + 5:
        st_atr = _rma_atr_series(bars, st_atr_len)
        prev_upper = 0.0
        prev_lower = 0.0
        st_init = False
        calc_dir = 0
        calc_px = 0.0
        for i, b in enumerate(bars):
            a = st_atr[i]
            if a is None:
                continue
            hi, lo, cl = float(b["h"]), float(b["l"]), float(b["c"])
            hl2 = (hi + lo) / 2.0
            b_upper = hl2 + st_factor * a
            b_lower = hl2 - st_factor * a
            if not st_init:
                prev_upper, prev_lower = b_upper, b_lower
                calc_dir = -1 if cl >= hl2 else 1
                st_init = True
            else:
                p_close = float(bars[i - 1]["c"])
                lower = b_lower if (b_lower > prev_lower or p_close < prev_lower) else prev_lower
                upper = b_upper if (b_upper < prev_upper or p_close > prev_upper) else prev_upper
                calc_dir = (-1 if cl > upper else 1) if calc_dir == 1 else (1 if cl < lower else -1)
                prev_lower, prev_upper = lower, upper
            calc_px = prev_lower if calc_dir < 0 else prev_upper
        if st_init:
            st_dir = calc_dir
            st_px = calc_px

        ut_atr = _rma_atr_series(bars, ut_atr_len)
        prev_trail = 0.0
        prev_valid = False
        last_idx = len(bars) - 1
        for i, b in enumerate(bars):
            a = ut_atr[i]
            if a is None:
                continue
            src = float(b["c"])
            p_src = float(bars[i - 1]["c"]) if i > 0 else src
            n_loss = ut_key * a
            if src > prev_trail and p_src > prev_trail:
                trail = max(prev_trail, src - n_loss)
            elif src < prev_trail and p_src < prev_trail:
                trail = min(prev_trail, src + n_loss)
            elif src > prev_trail:
                trail = src - n_loss
            else:
                trail = src + n_loss
            sig_here = "NOTHING"
            if prev_valid:
                if src > trail and p_src <= prev_trail:
                    sig_here = "BUY"
                    last_ut = "BUY"
                elif src < trail and p_src >= prev_trail:
                    sig_here = "SELL"
                    last_ut = "SELL"
            if i == last_idx:
                ut_closed = sig_here
            prev_trail = trail
            prev_valid = True

    if st_dir < 0:
        st_text = f"GREEN (BUY) @ {st_px:.1f}" if st_px > 0 else "GREEN (BUY)"
        st_level = "ok"
    elif st_dir > 0:
        st_text = f"RED (SELL) @ {st_px:.1f}" if st_px > 0 else "RED (SELL)"
        st_level = "bad"
    else:
        st_text = "NOTHING"
        st_level = "muted"

    if ut_closed == "BUY" and st_dir < 0:
        match_text, match_level = "BUY (MATCH)", "ok"
    elif ut_closed == "SELL" and st_dir > 0:
        match_text, match_level = "SELL (MATCH)", "bad"
    elif ut_closed == "BUY" and st_dir > 0:
        match_text, match_level = "MISMATCH (UT BUY vs ST RED - NO TRADE)", "warn"
    elif ut_closed == "SELL" and st_dir < 0:
        match_text, match_level = "MISMATCH (UT SELL vs ST GREEN - NO TRADE)", "warn"
    else:
        match_text, match_level = "NOTHING", "muted"

    return {
        "now_ist": now_ist.strftime("%H:%M:%S IST"),
        "window_str": f"{start_s} - {end_s} IST",
        "window_ok": win_ok,
        "st_text": st_text,
        "st_level": st_level,
        "ut_text": ut_closed,
        "last_ut": last_ut,
        "match_text": match_text,
        "match_level": match_level,
    }
