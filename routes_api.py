"""API routes for TradingView webhooks, MT5 EA polling/events, and dashboard AJAX calls."""
import csv
import io
import json
import time
import urllib.parse
from datetime import datetime

from flask import Blueprint, Response, jsonify, request

import auth
import config
import db
import notifier
import prediction
import strategy

api_bp = Blueprint("api", __name__)


def _to_float(val: object, default: float = 0.0) -> float:
    try:
        return float(val)  # type: ignore[arg-type]
    except Exception:
        return default


def _to_int(val: object, default: int = 0) -> int:
    try:
        return int(float(val))  # type: ignore[arg-type]
    except Exception:
        return default


def _req_bot(data: dict | None = None) -> str:
    raw = request.args.get("bot")
    if not raw and isinstance(data, dict):
        raw = data.get("bot")
    if not raw:
        raw = request.form.get("bot")
    return config.normalize_bot_id(str(raw) if raw is not None else None)


def _parse_positions(raw: str) -> list[dict]:
    items = []
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split("|")
        if len(parts) < 12:
            continue
        items.append(
            {
                "ticket": parts[0],
                "symbol": parts[1],
                "dir": parts[2],
                "lot": _to_float(parts[3]),
                "entry": _to_float(parts[4]),
                "current": _to_float(parts[5]),
                "sl": _to_float(parts[6]),
                "tp": _to_float(parts[7]),
                "profit": _to_float(parts[8]),
                "swap": _to_float(parts[9]),
                "open_ts": _to_int(parts[10]),
                "role": parts[11],
            }
        )
    return items


def _parse_candles(raw: str) -> list[dict]:
    candles = []
    for chunk in (raw or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split("|")
        if len(parts) < 5:
            continue
        candles.append(
            {
                "t": _to_int(parts[0]),
                "o": _to_float(parts[1]),
                "h": _to_float(parts[2]),
                "l": _to_float(parts[3]),
                "c": _to_float(parts[4]),
            }
        )
    candles.sort(key=lambda x: x["t"])
    return candles


def _fmt_ist(ts_int: int) -> str:
    if not ts_int:
        return "--"
    return datetime.fromtimestamp(ts_int, config.IST).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_dur(open_ts: int, close_ts: int) -> str:
    if not open_ts or not close_ts:
        return "--"
    sec = max(0, close_ts - open_ts)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s"


@api_bp.get("/health")
def health():
    return "ok"


@api_bp.post("/webhook")
def webhook():
    try:
        payload = json.loads(request.get_data(as_text=True))
        assert isinstance(payload, dict)
    except Exception:
        notifier.notify_event("webhook_rejected", "malformed body")
        return "bad request", 400

    ok, reason = strategy.process_signal(payload)
    if reason == "bad_token":
        notifier.notify_event("webhook_rejected", "bad token")
        return "forbidden", 403

    notifier.notify_event(
        "signal_queued" if ok else "signal_rejected",
        f"{payload.get('signal')} {payload.get('signal_id')} -> {reason}",
        notify=True,
        category="signal",
    )
    return Response(f"{'OK' if ok else 'IGNORED'}: {reason}", 200)


@api_bp.route("/poll", methods=["GET", "POST"])
def poll():
    if not auth.verify_ea_key():
        return "forbidden", 403

    if request.method == "POST":
        parsed = urllib.parse.parse_qs(request.get_data(as_text=True), keep_blank_values=True)
        params = {k: v[0] for k, v in parsed.items()}
    else:
        params = dict(request.args)

    bot_id = config.normalize_bot_id(params.get("bot") or request.args.get("bot"))

    with db.lock:
        db.set_setting("ea_hb", time.time(), bot_id=bot_id)
        db.set_setting("ea_status", params.get("st", ""), bot_id=bot_id)
        db.set_setting("ea_pos", params.get("pos", ""), bot_id=bot_id)

        if "bal" in params:
            bid_val = _to_float(params.get("bid"))
            ask_val = _to_float(params.get("ask"))
            if bid_val > 0:
                prediction.record_tick(time.time(), bid_val, ask_val)
            db.save_telemetry(
                {
                    "balance": _to_float(params.get("bal")),
                    "equity": _to_float(params.get("eq")),
                    "free_margin": _to_float(params.get("fm")),
                    "margin_level": _to_float(params.get("ml")),
                    "managed_floating": _to_float(params.get("fpl")),
                    "account_floating": _to_float(params.get("afpl")),
                    "bid": _to_float(params.get("bid")),
                    "ask": _to_float(params.get("ask")),
                    "digits": _to_int(params.get("digits"), 1),
                    "spread_pts": _to_float(params.get("spread_pts")),
                    "max_spread": _to_float(params.get("max_spread")),
                    "ea_win_start": _to_int(params.get("ea_win_start"), 0),
                    "ea_win_end": _to_int(params.get("ea_win_end"), 1439),
                    "algo_allowed": _to_int(params.get("algo")),
                    "init_dir": _to_int(params.get("init_dir")),
                    "init_pid": params.get("init_pid", "0"),
                    "rec_pid": params.get("rec_pid", "0"),
                    "margin_mode": _to_int(params.get("margin_mode"), 2),
                    "st_dir": _to_int(params.get("st_dir"), 0),
                    "st_px": _to_float(params.get("st_px")),
                    "ut_last": (params.get("ut_last") or "NONE")[:16],
                    "positions": _parse_positions(params.get("positions", "")),
                },
                bot_id=bot_id,
            )

        with db.connect() as conn:
            conn.execute(
                "UPDATE signals SET status='expired' WHERE status='pending' AND COALESCE(bot_id, 'normal')=? AND ts < ?",
                (bot_id, time.time() - config.SIGNAL_TTL_SECONDS),
            )
            sig = conn.execute(
                "SELECT id, dir, candle_time FROM signals WHERE status='pending' AND COALESCE(bot_id, 'normal')=? ORDER BY ts LIMIT 1",
                (bot_id,),
            ).fetchone()
            if sig:
                conn.execute("UPDATE signals SET status='delivered' WHERE id=?", (sig["id"],))

        cmd = db.pop_next_command(ttl_seconds=config.SIGNAL_TTL_SECONDS, bot_id=bot_id)
        s = db.get_settings(bot_id)
        if "candles" in params and params.get("candles"):
            tf = (params.get("tf") or s.get("chart_tf") or "M5").upper()
            db.save_candles(tf, _parse_candles(params.get("candles", "")))
        day = strategy.trading_day(datetime.now(config.IST))
        today_pl = db.get_day_stats(day, bot_id=bot_id)["today_pl"]
        try:
            win_start = strategy.parse_hm(s.get("start", "19:00"))
        except Exception:
            win_start = 1140
        try:
            win_end = strategy.parse_hm(s.get("end", "23:59"))
        except Exception:
            win_end = 1439

    lines = [
        f"auto={s['auto']}",
        f"stop={s['stop']}",
        f"close_all={s['close_all']}",
        f"initial_lot={s['initial_lot']}",
        f"recovery_lot={s['recovery_lot']}",
        f"tp={s['tp']}",
        f"sl={s['sl']}",
        f"rtp={s['rtp']}",
        f"rsl={s.get('rsl', '0')}",
        f"win_start={win_start}",
        f"win_end={win_end}",
        f"chart_tf={s.get('chart_tf', 'M5')}",
        f"daily_loss_limit={s.get('daily_loss_limit', '0')}",
        f"daily_profit_target={s.get('daily_profit_target', '0')}",
        f"profit_close_open={s.get('profit_close_open', '1')}",
        f"max_lot={s.get('max_lot', '1.00')}",
        f"max_daily_trades={s.get('max_daily_trades', '1')}",
        f"max_spread={s.get('max_spread', '3.0')}",
        f"ut_key={s.get('ut_key', '1.0')}",
        f"ut_atr={s.get('ut_atr', '10')}",
        f"st_factor={s.get('st_factor', '3.0')}",
        f"st_atr={s.get('st_atr', '10')}",
        f"today_pl={today_pl:.2f}",
        f"sig_id={sig['id'] if sig else ''}",
        f"sig_dir={sig['dir'] if sig else ''}",
        f"cmd_id={cmd['id'] if cmd else ''}",
        f"cmd_action={cmd['action'] if cmd else ''}",
        f"cmd_ticket={cmd['ticket'] if cmd else ''}",
        f"cmd_sl={cmd['sl'] if cmd else ''}",
        f"cmd_tp={cmd['tp'] if cmd else ''}",
    ]
    return Response("\n".join(lines), mimetype="text/plain")


@api_bp.post("/event")
def event():
    if not auth.verify_ea_key():
        return "forbidden", 403

    q = urllib.parse.parse_qs(request.get_data(as_text=True), keep_blank_values=True)
    t = q.get("type", [""])[0]
    d = q.get("detail", [""])[0]
    bot_id = config.normalize_bot_id(q.get("bot", [""])[0] or request.args.get("bot"))

    with db.lock:
        if t == "close_all_done":
            db.set_setting("close_all", "0", bot_id=bot_id)
            notifier.notify_event(t, d, notify=True, category="safety", bot_id=bot_id)
            return "ok"

        if t == "signal_result":
            sid, _, res = d.partition("|")
            with db.connect() as conn:
                conn.execute("UPDATE signals SET status=? WHERE id=?", ("ea:" + res, sid))
            if sid.startswith("AUTO_") and "OPENED:" in res:
                day = strategy.trading_day(datetime.now(config.IST))
                db.increment_day_usage(day, sid, bot_id=bot_id)
            notifier.notify_event(t, d, notify=("IGNORED" not in d), category="trade", bot_id=bot_id)
            return "ok"

        if t == "cmd_result":
            parts = d.split("|", 2)
            cmd_id = _to_int(parts[0]) if parts else 0
            status = "done" if (len(parts) > 1 and parts[1] == "OK") else "failed"
            msg = parts[2] if len(parts) > 2 else d
            if cmd_id:
                db.update_command_result(cmd_id, status, msg)
            notifier.notify_event(f"cmd_{status}", f"#{cmd_id}: {msg}", notify=True, category="trade", bot_id=bot_id)
            return "ok"

        if t == "trade_opened":
            parts = d.split("|")
            if len(parts) >= 8:
                role, side, sym, lot, entry, sl_v, tp_v, pid = parts[:8]
                ev_name = "RECOVERY_OPENED" if role == "RECOVERY" else "INITIAL_OPENED"
                cat = "recovery" if role == "RECOVERY" else "trade"
                sl_txt = sl_v if _to_float(sl_v) > 0 else "NO SL"
                notifier.notify_event(
                    ev_name,
                    f"{side} {sym} lot={lot} @ {entry} | SL={sl_txt} | TP={tp_v} | ticket={pid}",
                    notify=True,
                    category=cat,
                    bot_id=bot_id,
                )
            return "ok"

        if t == "trade_closed":
            parts = d.split("|")
            if len(parts) >= 14:
                profit = _to_float(parts[8])
                comm = _to_float(parts[9])
                swap = _to_float(parts[10])
                net = round(profit + comm + swap, 2)
                reason_code = _to_int(parts[11])
                reason_txt = strategy.reason_label(reason_code)
                open_ts = _to_int(parts[12])
                close_ts = _to_int(parts[13], int(time.time()))
                sl_v = _to_float(parts[14]) if len(parts) > 14 else 0.0
                tp_v = _to_float(parts[15]) if len(parts) > 15 else 0.0
                day = strategy.trading_day(datetime.fromtimestamp(close_ts, config.IST))
                inserted = db.record_trade_history(
                    {
                        "deal_id": parts[0],
                        "position_id": parts[1],
                        "symbol": parts[2],
                        "direction": parts[3],
                        "role": parts[4],
                        "volume": _to_float(parts[5]),
                        "entry_price": _to_float(parts[6]),
                        "exit_price": _to_float(parts[7]),
                        "profit": profit,
                        "commission": comm,
                        "swap": swap,
                        "net_profit": net,
                        "reason": reason_code,
                        "open_ts": open_ts,
                        "close_ts": close_ts,
                        "day": day,
                        "sl": sl_v,
                        "tp": tp_v,
                        "close_reason_text": reason_txt,
                    },
                    bot_id=bot_id,
                )
                if inserted:
                    notifier.notify_event(
                        "TRADE_CLOSED",
                        f"{parts[4]} {parts[3]} {parts[2]} lot={parts[5]} | {parts[6]} -> {parts[7]} | net=${net:+.2f} | {reason_txt} | dur={_fmt_dur(open_ts, close_ts)}",
                        notify=True,
                        category="recovery" if parts[4] == "RECOVERY" else "trade",
                        bot_id=bot_id,
                    )
            return "ok"

        cat = "safety" if t in ("DAY_LOCKED", "EMERGENCY_CUTOFF", "RECOVERY_FAILED") else "trade"
        notifier.notify_event(t, d, notify=(t != "shadow_skip"), category=cat, bot_id=bot_id)
    return "ok"


@api_bp.get("/api/state")
@auth.require_panel_auth
def api_state():
    bot_id = _req_bot()
    with db.lock:
        runtime = strategy.sync_runtime_state(bot_id)
        s = db.get_settings(bot_id)
        email_cfg = db.get_settings(config.BOT_NORMAL)
        tel = db.get_telemetry(bot_id)
        other_bot = config.BOT_SHADOW7 if bot_id == config.BOT_NORMAL else config.BOT_NORMAL
        other_tel = db.get_telemetry(other_bot)
        mkt_tel = tel if tel.get("has_data") else (other_tel if other_tel.get("has_data") else tel)
        day = strategy.trading_day(datetime.now(config.IST))
        day_stats = db.get_day_stats(day, bot_id=bot_id)
        trades_used_today = db.get_day_usage(day, bot_id=bot_id)
        events = db.list_events(150, bot_id=bot_id)
        all_recent_trades = db.list_recent_trades(200, bot_id=bot_id)
        raw_trades = all_recent_trades[:50]
        chart_tf = (s.get("chart_tf") or "M5").upper()
        candles = db.get_candles(chart_tf)

        bots_overview = {}
        for bid_k in config.VALID_BOTS:
            bs = db.get_settings(bid_k)
            bt = db.get_telemetry(bid_k)
            bd = db.get_day_stats(day, bot_id=bid_k)
            bhb = float(bs.get("ea_hb", 0) or 0)
            b_age = int(time.time() - bhb) if bhb > 0 else None
            bots_overview[bid_k] = {
                "ea_online": b_age is not None and b_age < 30,
                "ea_status": bs.get("ea_status") or "UNKNOWN",
                "auto": bs.get("auto") == "1",
                "stop": bs.get("stop") == "1",
                "open_count": len(bt.get("positions", [])),
                "today_pl": bd["today_pl"],
                "floating_pl": round(_to_float(bt.get("managed_floating")), 2),
                "st_dir": _to_int(bt.get("st_dir"), 0),
                "st_px": _to_float(bt.get("st_px")),
                "ut_last": bt.get("ut_last") or "NONE",
                "chart_tf": (bs.get("chart_tf") or "M5").upper(),
            }

    recent_trades = []
    for tr in raw_trades:
        t_item = dict(tr)
        t_item["open_time_ist"] = _fmt_ist(int(tr.get("open_ts") or 0))
        t_item["close_time_ist"] = _fmt_ist(int(tr.get("close_ts") or 0))
        t_item["duration_str"] = _fmt_dur(int(tr.get("open_ts") or 0), int(tr.get("close_ts") or 0))
        if not t_item.get("close_reason_text"):
            t_item["close_reason_text"] = strategy.reason_label(int(tr.get("reason") or 0))
        recent_trades.append(t_item)

    hb = float(s.get("ea_hb", 0) or 0)
    hb_age = int(time.time() - hb) if hb > 0 else None
    ea_online = hb_age is not None and hb_age < 30

    positions = tel.get("positions", [])
    rec_pos = next((p for p in positions if p.get("role") == "RECOVERY"), None)
    init_pos = next((p for p in positions if p.get("role") == "INITIAL"), None)

    ea_status = s.get("ea_status") or "UNKNOWN"
    if rec_pos or ea_status == "RECOVERY_OPEN":
        rec_state = "ACTIVE"
        rec_sl_val = _to_float(s.get("rsl"))
        rec_sl_desc = f"SL {rec_sl_val:g} pts" if rec_sl_val > 0 else "NO SL"
        next_cond = f"Targeting +{s['rtp']} pts TP ({rec_sl_desc})"
    elif ea_status == "INITIAL_OPEN":
        rec_state = "ARMED"
        next_cond = "Triggers automatically if initial trade hits SL"
    elif ea_status in ("COMPLETE", "LOCKED"):
        rec_state = ea_status
        next_cond = "Locked/complete until next 19:00 IST reset"
    else:
        rec_state = "STANDBY"
        next_cond = "Waiting for initial trade setup"

    brain = strategy.evaluate_bot_brain(s, tel, bot_id=bot_id)
    shadow_snap = strategy.evaluate_shadow_snapshot(candles, s, tel)
    pred_report = prediction.evaluate_prediction(candles, _to_float(mkt_tel.get("bid")), chart_tf)
    probability = strategy.evaluate_signal_probability(candles, _to_float(mkt_tel.get("bid")), chart_tf)
    loss_factor = strategy.compute_loss_factor(
        all_recent_trades,
        today_pl=day_stats["today_pl"],
        floating_pl=_to_float(tel.get("managed_floating")),
        daily_loss_limit=_to_float(s.get("daily_loss_limit")),
    )

    cfg_max_spread = _to_float(s.get("max_spread"), _to_float(tel.get("max_spread"), 3.0))
    safe_settings = {
        "auto": s["auto"] == "1",
        "stop": s["stop"] == "1",
        "close_all": s["close_all"] == "1",
        "initial_lot": s["initial_lot"],
        "recovery_lot": s["recovery_lot"],
        "tp": s["tp"],
        "sl": s["sl"],
        "rtp": s["rtp"],
        "rsl": s.get("rsl", "0"),
        "start": s["start"],
        "end": s["end"],
        "lot_min": config.LOT_MIN,
        "lot_max": config.LOT_MAX,
        "daily_loss_limit": s.get("daily_loss_limit", "0"),
        "daily_profit_target": s.get("daily_profit_target", "0"),
        "profit_close_open": s.get("profit_close_open", "1") == "1",
        "max_lot": s.get("max_lot", "1.00"),
        "max_daily_trades": s.get("max_daily_trades", "1"),
        "max_spread": s.get("max_spread", "3.0"),
        "ut_key": s.get("ut_key", "1.0"),
        "ut_atr": s.get("ut_atr", "10"),
        "st_factor": s.get("st_factor", "3.0"),
        "st_atr": s.get("st_atr", "10"),
        "chart_tf": chart_tf,
        "email_enabled": email_cfg["email_enabled"] == "1",
        "email_to": email_cfg["email_to"],
        "email_from": email_cfg.get("email_from", ""),
        "smtp_host": email_cfg["smtp_host"],
        "smtp_port": email_cfg["smtp_port"],
        "smtp_user": email_cfg["smtp_user"],
        "smtp_tls": email_cfg["smtp_tls"] == "1",
        "has_smtp_pass": bool(email_cfg.get("smtp_pass")),
        "notify_trades": email_cfg["notify_trades"] == "1",
        "notify_signals": email_cfg["notify_signals"] == "1",
        "notify_offline": email_cfg["notify_offline"] == "1",
        "notify_safety": email_cfg["notify_safety"] == "1",
    }

    return jsonify(
        {
            "bot_id": bot_id,
            "bots_overview": bots_overview,
            "ea": {
                "online": ea_online,
                "hb_age": hb_age,
                "status": ea_status,
                "updated_ts": tel.get("updated_ts"),
            },
            "account": {
                "has_data": tel.get("has_data", False),
                "balance": round(_to_float(mkt_tel.get("balance")), 2),
                "equity": round(_to_float(mkt_tel.get("equity")), 2),
                "free_margin": round(_to_float(mkt_tel.get("free_margin")), 2),
                "margin_level": round(_to_float(mkt_tel.get("margin_level")), 1),
                "floating_pl": round(_to_float(tel.get("managed_floating")), 2),
                "account_floating": round(_to_float(mkt_tel.get("account_floating")), 2),
                "today_pl": day_stats["today_pl"],
                "total_trades": day_stats["total_trades"],
                "winning_trades": day_stats["winning_trades"],
                "losing_trades": day_stats["losing_trades"],
                "win_rate": day_stats["win_rate"],
                "trades_used_today": trades_used_today,
                "max_daily_trades": int(float(s.get("max_daily_trades") or 1)),
            },
            "market": {
                "symbol": next(iter(config.ALLOWED_SYMBOLS), "SPX500"),
                "bid": _to_float(mkt_tel.get("bid")),
                "ask": _to_float(mkt_tel.get("ask")),
                "digits": _to_int(mkt_tel.get("digits"), 1),
                "spread_pts": round(_to_float(mkt_tel.get("spread_pts")), 2),
                "max_spread": round(cfg_max_spread, 2),
            },
            "shadow_live": {
                "st_dir": _to_int(tel.get("st_dir"), 0),
                "st_px": _to_float(tel.get("st_px")),
                "ut_last": tel.get("ut_last") or "NONE",
                "margin_mode": _to_int(mkt_tel.get("margin_mode"), 2),
            },
            "positions": positions,
            "recovery": {
                "active": bool(rec_pos or ea_status == "RECOVERY_OPEN"),
                "state": rec_state,
                "init_dir": "BUY" if _to_int(tel.get("init_dir")) > 0 else ("SELL" if _to_int(tel.get("init_dir")) < 0 else "NONE"),
                "init_pos": init_pos,
                "rec_pos": rec_pos,
                "recovery_lot": s["recovery_lot"],
                "recovery_tp": s["rtp"],
                "recovery_sl": s.get("rsl", "0"),
                "next_condition": next_cond,
            },
            "brain": brain,
            "shadow_snap": shadow_snap,
            "prediction": pred_report,
            "market_stats": {
                "probability": probability,
                "loss_factor": loss_factor,
            },
            "runtime": runtime,
            "chart_tf": chart_tf,
            "candles": candles,
            "risk": {
                "daily_loss_limit": _to_float(s.get("daily_loss_limit")),
                "daily_profit_target": _to_float(s.get("daily_profit_target")),
                "profit_close_open": s.get("profit_close_open", "1") == "1",
                "max_lot": _to_float(s.get("max_lot"), 1.0),
                "today_realized_pl": day_stats["today_pl"],
                "live_day_pl": round(day_stats["today_pl"] + _to_float(tel.get("managed_floating")), 2),
            },
            "settings": safe_settings,
            "events": events,
            "recent_trades": recent_trades,
        }
    )


@api_bp.post("/api/settings")
@auth.require_panel_auth
def api_save_settings():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    errs = []
    with db.lock:
        max_lot_cap = min(config.LOT_MAX, max(config.LOT_MIN, _to_float(db.get_settings(bot_id).get("max_lot"), config.LOT_MAX)))
        for k in ("initial_lot", "recovery_lot"):
            try:
                v = float(data[k])
                assert config.LOT_MIN <= v <= max_lot_cap
                db.set_setting(k, f"{v:.2f}", bot_id=bot_id)
            except Exception:
                errs.append(f"{k} (allowed {config.LOT_MIN}-{max_lot_cap:.2f})")
        for k in ("tp", "sl", "rtp"):
            try:
                v = float(data[k])
                assert v > 0
                db.set_setting(k, v, bot_id=bot_id)
            except Exception:
                errs.append(k)
        if "rsl" in data:
            try:
                v = float(data.get("rsl", 0) or 0)
                assert v >= 0
                db.set_setting("rsl", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("rsl")
        if "max_daily_trades" in data:
            try:
                v = int(float(data.get("max_daily_trades", 1) or 1))
                assert 1 <= v <= config.MAX_DAILY_TRADES_CAP
                db.set_setting("max_daily_trades", str(v), bot_id=bot_id)
            except Exception:
                errs.append(f"max_daily_trades (1-{config.MAX_DAILY_TRADES_CAP})")
        if "max_spread" in data:
            try:
                v = float(data.get("max_spread", 3.0) or 0)
                assert v >= 0
                db.set_setting("max_spread", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("max_spread")
        if "ut_key" in data:
            try:
                v = float(data["ut_key"])
                assert 0.1 <= v <= 10.0
                db.set_setting("ut_key", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("ut_key")
        if "ut_atr" in data:
            try:
                v = int(float(data["ut_atr"]))
                assert 2 <= v <= 100
                db.set_setting("ut_atr", str(v), bot_id=bot_id)
            except Exception:
                errs.append("ut_atr")
        if "st_factor" in data:
            try:
                v = float(data["st_factor"])
                assert 0.5 <= v <= 15.0
                db.set_setting("st_factor", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("st_factor")
        if "st_atr" in data:
            try:
                v = int(float(data["st_atr"]))
                assert 2 <= v <= 100
                db.set_setting("st_atr", str(v), bot_id=bot_id)
            except Exception:
                errs.append("st_atr")
        if "chart_tf" in data:
            tf_v = str(data.get("chart_tf", "M5")).strip().upper()
            if tf_v in config.TIMEFRAMES:
                db.set_setting("chart_tf", tf_v, bot_id=bot_id)
            else:
                errs.append("chart_tf")
        for k in ("start", "end"):
            try:
                strategy.parse_hm(str(data[k]))
                db.set_setting(k, str(data[k]).strip(), bot_id=bot_id)
            except Exception:
                errs.append(k)
        if errs:
            return jsonify({"ok": False, "error": "Invalid fields: " + ", ".join(errs)}), 400
        notifier.notify_event(
            "settings_changed",
            {k: data.get(k) for k in ("initial_lot", "recovery_lot", "tp", "sl", "rtp", "rsl", "start", "end", "chart_tf", "max_daily_trades", "max_spread", "ut_key", "ut_atr", "st_factor", "st_atr") if k in data},
            notify=True,
            category="safety",
            bot_id=bot_id,
        )
    return jsonify({"ok": True})


@api_bp.post("/api/toggle")
@auth.require_panel_auth
def api_toggle():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    k = data.get("key")
    if k not in ("auto", "stop"):
        return jsonify({"ok": False, "error": "invalid toggle key"}), 400
    with db.lock:
        new_val = "0" if db.get_settings(bot_id)[k] == "1" else "1"
        db.set_setting(k, new_val, bot_id=bot_id)
        runtime = strategy.sync_runtime_state(bot_id)
        notifier.notify_event(f"{k}_{'on' if new_val == '1' else 'off'}", "via panel", notify=True, category="safety", bot_id=bot_id)
    return jsonify({"ok": True, "value": new_val == "1", "runtime": runtime})


@api_bp.post("/api/runtime/reset")
@auth.require_panel_auth
def api_runtime_reset():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    runtime = strategy.reset_runtime_state(bot_id)
    notifier.notify_event("runtime_timer_reset", "manual reset via panel", notify=False, bot_id=bot_id)
    return jsonify({"ok": True, "runtime": runtime})


@api_bp.post("/api/close_all")
@auth.require_panel_auth
def api_close_all():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    with db.lock:
        db.set_setting("auto", "0", bot_id=bot_id)
        db.set_setting("close_all", "1", bot_id=bot_id)
        strategy.sync_runtime_state(bot_id)
        notifier.notify_event("close_all_requested", "via panel (auto turned OFF)", notify=True, category="safety", bot_id=bot_id)
    return jsonify({"ok": True})


@api_bp.post("/api/day/reset")
@auth.require_panel_auth
def api_day_reset():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    ok, msg = strategy.perform_day_reset("panel", bot_id=bot_id)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "day": msg})


@api_bp.post("/api/position/close")
@auth.require_panel_auth
def api_close_position():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    ticket = str(data.get("ticket", "")).strip()
    if not ticket.isdigit():
        return jsonify({"ok": False, "error": "invalid ticket"}), 400
    cmd_id = db.queue_command("CLOSE", ticket, bot_id=bot_id)
    notifier.notify_event("cmd_queued", f"CLOSE ticket {ticket} (cmd #{cmd_id})", notify=False, bot_id=bot_id)
    return jsonify({"ok": True, "cmd_id": cmd_id})


@api_bp.post("/api/position/modify")
@auth.require_panel_auth
def api_modify_position():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    ticket = str(data.get("ticket", "")).strip()
    if not ticket.isdigit():
        return jsonify({"ok": False, "error": "invalid ticket"}), 400
    try:
        sl = float(data.get("sl", 0) or 0)
        tp = float(data.get("tp", 0) or 0)
        assert sl >= 0 and tp >= 0
    except Exception:
        return jsonify({"ok": False, "error": "invalid SL/TP value"}), 400
    cmd_id = db.queue_command("MODIFY", ticket, sl=sl, tp=tp, bot_id=bot_id)
    notifier.notify_event("cmd_queued", f"MODIFY ticket {ticket} SL={sl} TP={tp} (cmd #{cmd_id})", notify=False, bot_id=bot_id)
    return jsonify({"ok": True, "cmd_id": cmd_id})


@api_bp.post("/api/email")
@auth.require_panel_auth
def api_save_email():
    data = request.get_json(silent=True) or {}
    try:
        port = int(data.get("smtp_port", 587))
        assert 1 <= port <= 65535
    except Exception:
        return jsonify({"ok": False, "error": "Invalid SMTP port"}), 400

    with db.lock:
        db.set_setting("email_enabled", "1" if data.get("email_enabled") else "0")
        db.set_setting("email_to", str(data.get("email_to", "")).strip())
        db.set_setting("email_from", str(data.get("email_from", "")).strip())
        db.set_setting("smtp_host", str(data.get("smtp_host", "smtp.gmail.com")).strip())
        db.set_setting("smtp_port", str(port))
        db.set_setting("smtp_user", str(data.get("smtp_user", "")).strip())
        db.set_setting("smtp_tls", "1" if data.get("smtp_tls", True) else "0")
        new_pass = str(data.get("smtp_pass", "")).strip()
        if new_pass:
            db.set_setting("smtp_pass", new_pass)
        for k in ("notify_trades", "notify_signals", "notify_offline", "notify_safety"):
            db.set_setting(k, "1" if data.get(k, True) else "0")
        db.add_event("email_settings_saved", f"enabled={bool(data.get('email_enabled'))} to={str(data.get('email_to', '')).strip()}", category="EMAIL")
    return jsonify({"ok": True})


@api_bp.get("/api/email/preview")
@auth.require_panel_auth
def api_preview_email():
    _, html_doc = notifier.build_dashboard_email("STATUS_REPORT", "Live dashboard email layout preview")
    return Response(html_doc, mimetype="text/html")


@api_bp.post("/api/email/test")
@auth.require_panel_auth
def api_test_email():
    s = db.get_settings()
    if s.get("email_enabled") != "1":
        s = dict(s)
        s["email_enabled"] = "1"
    plain_body, html_body = notifier.build_dashboard_email("STATUS_REPORT", "Manual status & SMTP test requested from /panel", s)
    ok, msg = notifier.send_email_sync("[SPX500 Bot] Live Dashboard Status", plain_body, s, html_body=html_body)
    if not ok:
        db.add_event("email_test_failed", msg, category="EMAIL")
        return jsonify({"ok": False, "error": msg}), 400
    db.add_event("email_test_sent", f"sent to {s.get('email_to')}", category="EMAIL")
    return jsonify({"ok": True, "message": f"Status email sent to {s.get('email_to')}"})


@api_bp.post("/api/risk")
@auth.require_panel_auth
def api_save_risk():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    try:
        loss_lim = round(float(data.get("daily_loss_limit", 0) or 0), 2)
        prof_tgt = round(float(data.get("daily_profit_target", 0) or 0), 2)
        max_lot = round(float(data.get("max_lot", 1.0) or 1.0), 2)
        assert loss_lim >= 0 and prof_tgt >= 0
        assert config.LOT_MIN <= max_lot <= config.LOT_MAX
    except Exception:
        return jsonify({"ok": False, "error": f"Invalid risk values (max_lot must be {config.LOT_MIN}-{config.LOT_MAX})"}), 400

    with db.lock:
        db.set_setting("daily_loss_limit", f"{loss_lim:.2f}", bot_id=bot_id)
        db.set_setting("daily_profit_target", f"{prof_tgt:.2f}", bot_id=bot_id)
        db.set_setting("profit_close_open", "1" if data.get("profit_close_open", True) else "0", bot_id=bot_id)
        db.set_setting("max_lot", f"{max_lot:.2f}", bot_id=bot_id)
        notifier.notify_event(
            "RISK_LIMITS_UPDATED",
            f"DailyMaxLoss=${loss_lim:.2f}, DailyProfitTarget=${prof_tgt:.2f} (closeOpen={bool(data.get('profit_close_open', True))}), MaxLot={max_lot:.2f}",
            notify=True,
            category="safety",
            bot_id=bot_id,
        )
    return jsonify({"ok": True})


@api_bp.post("/api/chart")
@auth.require_panel_auth
def api_set_chart_tf():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    tf = str(data.get("tf", "M5")).upper()
    if tf not in config.TIMEFRAMES:
        return jsonify({"ok": False, "error": "Unsupported timeframe"}), 400
    db.set_setting("chart_tf", tf, bot_id=bot_id)
    return jsonify({"ok": True, "tf": tf})


@api_bp.post("/api/events/clear")
@auth.require_panel_auth
def api_clear_events():
    data = request.get_json(silent=True) or {}
    bot_id = _req_bot(data)
    deleted = db.clear_events(bot_id=bot_id)
    return jsonify({"ok": True, "deleted": deleted})


@api_bp.post("/api/prediction/reset")
@auth.require_panel_auth
def api_reset_prediction_log():
    deleted = db.clear_prediction_log()
    return jsonify({"ok": True, "deleted": deleted})


@api_bp.get("/api/trades/export.csv")
@auth.require_panel_auth
def api_export_trades_csv():
    bot_id = _req_bot()
    trades = db.list_recent_trades(500, bot_id=bot_id)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Deal ID", "Position ID", "Symbol", "Role", "Side", "Lot",
        "Entry Price", "Exit Price", "SL", "TP", "Gross Profit",
        "Commission", "Swap", "Net P/L", "Close Reason",
        "Open Time (IST)", "Close Time (IST)", "Duration",
    ])
    for tr in trades:
        open_ts = int(tr.get("open_ts") or 0)
        close_ts = int(tr.get("close_ts") or 0)
        writer.writerow([
            tr["deal_id"], tr["position_id"], tr["symbol"], tr["role"], tr["direction"],
            f"{float(tr['volume']):.2f}", tr["entry_price"], tr["exit_price"],
            tr.get("sl", 0), tr.get("tp", 0), tr["profit"], tr["commission"],
            tr["swap"], tr["net_profit"],
            tr.get("close_reason_text") or strategy.reason_label(int(tr.get("reason") or 0)),
            _fmt_ist(open_ts), _fmt_ist(close_ts), _fmt_dur(open_ts, close_ts),
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=spx500_{bot_id}_trades.csv"},
    )
