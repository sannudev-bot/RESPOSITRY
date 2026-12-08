"""Web control panel routes (renders /lite UI)."""
from datetime import datetime
import time

from flask import Blueprint, Response, current_app, jsonify, make_response, redirect, render_template, request

import auth
import config
import db
import notifier
import strategy

panel_bp = Blueprint("panel", __name__)


def _req_bot(default: str = config.BOT_NORMAL) -> str:
    raw = request.args.get("bot") or request.form.get("bot") or default
    return config.normalize_bot_id(raw)


def _lite_url(bot_id: str, msg: str = "") -> str:
    b = config.normalize_bot_id(bot_id)
    base = f"/lite?bot={b}"
    return f"{base}&msg={msg}" if msg else base


def _safe_next(bot_id: str = config.BOT_NORMAL, default: str = "/lite") -> str:
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/lite"):
        return _lite_url(bot_id)
    return _lite_url(bot_id) if default == "/lite" else default


@panel_bp.get("/")
@auth.require_panel_auth
def index():
    return redirect("/lite")


@panel_bp.get("/panel")
@auth.require_panel_auth
def panel():
    return redirect("/lite")


@panel_bp.get("/simple")
@auth.require_panel_auth
def simple_alias():
    return redirect("/lite")


def _compute_bot_mood(
    s: dict, hb: int, st: str, tel: dict, mkt_tel: dict, snap: dict, trades_used: int
) -> dict:
    """Summarize whether the bot is RUNNING, WAITING, STOPPED, or in ERROR."""
    st_up = (st or "").strip().upper()
    try:
        max_tr = max(1, int(float(s.get("max_daily_trades") or 1)))
    except Exception:
        max_tr = 1
    try:
        max_sp = float(s.get("max_spread") or 0)
    except Exception:
        max_sp = 0.0
    cur_sp = float(mkt_tel.get("spread_pts") or 0.0)
    open_cnt = len(tel.get("positions", []))

    if hb >= 30:
        age = f"{hb}s ago" if hb < 9999 else "no heartbeat"
        return {"state": "ERROR (EA OFFLINE)", "level": "bad", "reason": f"MT5 EA disconnected ({age}) — check MT5 terminal."}
    if s.get("stop") == "1":
        return {"state": "STOPPED (EMERGENCY STOP)", "level": "bad", "reason": "Emergency stop is ACTIVE — click 'Release emergency stop' to resume."}
    if "LOCK" in st_up or s.get("close_all") == "1":
        return {"state": "LOCKED / STOPPED", "level": "bad", "reason": "Day is LOCKED — click 'RESET DAY' to allow new trades."}
    if open_cnt > 0 or st_up in ("INITIAL_OPEN", "RECOVERY_OPEN", "RECOVERY_WAIT"):
        return {"state": f"RUNNING ({open_cnt} TRADE OPEN)" if open_cnt else f"RUNNING ({st_up})", "level": "ok", "reason": "Bot is actively managing open trade(s) (TP/SL/Recovery live)."}
    if s.get("auto") != "1":
        return {"state": "STOPPED (AUTO OFF)", "level": "warn", "reason": "Settings are saved, but Auto Trading is OFF — click 'Turn Auto ON' to start."}
    if tel.get("has_data") and int(tel.get("algo_allowed") or 0) != 1:
        return {"state": "ERROR (MT5 ALGO OFF)", "level": "bad", "reason": "MT5 'Algo Trading' button is OFF — enable it in the MT5 toolbar."}
    if "COMPLETE" in st_up or trades_used >= max_tr:
        return {"state": "STOPPED (DAILY LIMIT FULL)", "level": "warn", "reason": f"Daily limit reached ({trades_used}/{max_tr} trades) — click 'RESET DAY' or wait for next day."}
    if not snap.get("window_ok"):
        return {"state": "WAITING (OUTSIDE WINDOW)", "level": "warn", "reason": f"Trading window ({snap.get('window_str', '')}) is currently closed — waits until start time."}
    if max_sp > 0 and mkt_tel.get("has_data") and cur_sp > max_sp:
        return {"state": "WAITING (HIGH SPREAD)", "level": "warn", "reason": f"Live spread {cur_sp:.1f} > max {max_sp:g} pts — waiting for lower spread."}
    if snap.get("match_text") in ("BUY (MATCH)", "SELL (MATCH)"):
        return {"state": f"RUNNING / SIGNAL ({snap['match_text']})", "level": "ok", "reason": "All checks OK and signal matched — ready for entry."}
    return {"state": "WAITING FOR SIGNAL (READY)", "level": "ok", "reason": "All checks OK — waiting for Supertrend + UT Bot match on candle close."}


def _lite_context(bot_id: str) -> dict:
    with db.lock:
        s = db.get_settings(bot_id)
        tel = db.get_telemetry(bot_id)
        other_bot = config.BOT_SHADOW7 if bot_id == config.BOT_NORMAL else config.BOT_NORMAL
        other_tel = db.get_telemetry(other_bot)
        mkt_tel = tel if tel.get("has_data") else (other_tel if other_tel.get("has_data") else tel)
        events = db.list_events(40, bot_id=bot_id)
        day = strategy.trading_day(datetime.now(config.IST))
        day_stats = db.get_day_stats(day, bot_id=bot_id)
        trades_used = db.get_day_usage(day, bot_id=bot_id)
        chart_tf = (s.get("chart_tf") or "M5").upper()
        candles = db.get_candles(chart_tf)
        snap = strategy.evaluate_shadow_snapshot(candles, s, tel)

        bots_overview = {}
        for bid_k in config.VALID_BOTS:
            bs = db.get_settings(bid_k)
            bt = db.get_telemetry(bid_k)
            bhb = float(bs.get("ea_hb", 0) or 0)
            b_age = int(time.time() - bhb) if bhb > 0 else None
            bots_overview[bid_k] = {
                "online": b_age is not None and b_age < 30,
                "auto": bs.get("auto") == "1",
                "open_count": len(bt.get("positions", [])),
            }

    hb_raw = float(s.get("ea_hb", 0) or 0)
    hb = int(time.time() - hb_raw) if hb_raw > 0 else 9999
    st_val = s.get("ea_status") or "?"
    mood = _compute_bot_mood(s, hb, st_val, tel, mkt_tel, snap, trades_used)
    return {
        "bot_id": bot_id,
        "bots_overview": bots_overview,
        "s": type("S", (), s),
        "hb": hb,
        "st": st_val,
        "pos": s.get("ea_pos") or "",
        "tel": tel,
        "mkt_tel": mkt_tel,
        "day_stats": day_stats,
        "snap": snap,
        "mood": mood,
        "ev": events,
        "lmin": config.LOT_MIN,
        "lmax": min(config.LOT_MAX, float(s.get("max_lot") or config.LOT_MAX)),
        "trades_used": trades_used,
        "max_trades_cap": config.MAX_DAILY_TRADES_CAP,
        "timeframes": list(config.TIMEFRAMES.keys()),
        "msg": (request.args.get("msg") or "").strip(),
    }


@panel_bp.get("/lite")
@auth.require_panel_auth
def lite_panel():
    resp = make_response(render_template("lite.html", **_lite_context(_req_bot())))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@panel_bp.get("/lite/live")
@auth.require_panel_auth
def lite_live():
    ctx = _lite_context(_req_bot())
    mod = current_app.jinja_env.get_template("_lite_macros.html").module
    return jsonify(
        {
            "ok": True,
            "bot_id": ctx["bot_id"],
            "auto_on": ctx["s"].auto == "1",
            "stop_on": ctx["s"].stop == "1",
            "bots_html": str(mod.render_bots(ctx["bot_id"], ctx["bots_overview"])),
            "status_html": str(
                mod.render_status(
                    ctx["bot_id"],
                    ctx["s"],
                    ctx["hb"],
                    ctx["st"],
                    ctx["pos"],
                    ctx["mkt_tel"],
                    ctx["day_stats"],
                    ctx["snap"],
                    ctx["trades_used"],
                    ctx["mood"],
                    ctx["tel"],
                )
            ),
            "running_html": str(mod.render_running(ctx["tel"])),
            "events_html": str(mod.render_events(ctx["ev"])),
        }
    )


@panel_bp.post("/panel/save")
@auth.require_panel_auth
def legacy_save():
    f, errs = request.form, []
    bot_id = _req_bot()
    with db.lock:
        max_lot_cap = min(config.LOT_MAX, float(db.get_settings(bot_id).get("max_lot") or config.LOT_MAX))
        for k in ("initial_lot", "recovery_lot"):
            try:
                v = float(f[k])
                assert config.LOT_MIN <= v <= max_lot_cap
                db.set_setting(k, f"{v:.2f}", bot_id=bot_id)
            except Exception:
                errs.append(k)
        for k in ("tp", "sl", "rtp"):
            try:
                v = float(f[k])
                assert v > 0
                db.set_setting(k, v, bot_id=bot_id)
            except Exception:
                errs.append(k)
        try:
            rsl_v = float(f.get("rsl", "0") or 0)
            assert rsl_v >= 0
            db.set_setting("rsl", f"{rsl_v:g}", bot_id=bot_id)
        except Exception:
            errs.append("rsl")
        try:
            mt_v = int(float(f.get("max_daily_trades", "1") or 1))
            assert 1 <= mt_v <= config.MAX_DAILY_TRADES_CAP
            db.set_setting("max_daily_trades", str(mt_v), bot_id=bot_id)
        except Exception:
            errs.append("max_daily_trades")
        try:
            ms_v = float(f.get("max_spread", "3.0") or 0)
            assert ms_v >= 0
            db.set_setting("max_spread", f"{ms_v:g}", bot_id=bot_id)
        except Exception:
            errs.append("max_spread")
        if "ut_key" in f:
            try:
                v = float(f["ut_key"])
                assert 0.1 <= v <= 10.0
                db.set_setting("ut_key", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("ut_key")
        if "ut_atr" in f:
            try:
                v = int(float(f["ut_atr"]))
                assert 2 <= v <= 100
                db.set_setting("ut_atr", str(v), bot_id=bot_id)
            except Exception:
                errs.append("ut_atr")
        if "st_factor" in f:
            try:
                v = float(f["st_factor"])
                assert 0.5 <= v <= 15.0
                db.set_setting("st_factor", f"{v:g}", bot_id=bot_id)
            except Exception:
                errs.append("st_factor")
        if "st_atr" in f:
            try:
                v = int(float(f["st_atr"]))
                assert 2 <= v <= 100
                db.set_setting("st_atr", str(v), bot_id=bot_id)
            except Exception:
                errs.append("st_atr")
        for k in ("start", "end"):
            try:
                strategy.parse_hm(f[k])
                db.set_setting(k, f[k], bot_id=bot_id)
            except Exception:
                errs.append(k)
        tf_v = (f.get("chart_tf") or "M5").strip().upper()
        if tf_v in config.TIMEFRAMES:
            db.set_setting("chart_tf", tf_v, bot_id=bot_id)
        else:
            errs.append("chart_tf")
        if not errs:
            notifier.notify_event("settings_changed", {k: f[k] for k in f if k not in ("next", "bot")}, notify=True, category="safety", bot_id=bot_id)
    if errs:
        return Response("Invalid: " + ", ".join(errs), 400)
    nxt = _safe_next(bot_id)
    return redirect(_lite_url(bot_id, "saved") if nxt.startswith("/lite") else nxt)


@panel_bp.post("/panel/toggle")
@auth.require_panel_auth
def legacy_toggle():
    bot_id = _req_bot()
    k = request.form.get("k")
    if k in ("auto", "stop"):
        with db.lock:
            new_val = "0" if db.get_settings(bot_id)[k] == "1" else "1"
            db.set_setting(k, new_val, bot_id=bot_id)
            strategy.sync_runtime_state(bot_id)
            notifier.notify_event(f"{k}_{'on' if new_val == '1' else 'off'}", "via lite panel", notify=True, category="safety", bot_id=bot_id)
    return redirect(_safe_next(bot_id))


@panel_bp.post("/panel/close_all")
@auth.require_panel_auth
def legacy_close_all():
    bot_id = _req_bot()
    with db.lock:
        db.set_setting("auto", "0", bot_id=bot_id)
        db.set_setting("close_all", "1", bot_id=bot_id)
        strategy.sync_runtime_state(bot_id)
        notifier.notify_event("close_all_requested", "via lite panel (auto turned OFF)", notify=True, category="safety", bot_id=bot_id)
    return redirect(_safe_next(bot_id))


@panel_bp.post("/panel/reset_day")
@auth.require_panel_auth
def legacy_reset_day():
    bot_id = _req_bot()
    ok, _ = strategy.perform_day_reset("lite panel", bot_id=bot_id)
    return redirect(_lite_url(bot_id, "day_reset" if ok else "close_first"))
