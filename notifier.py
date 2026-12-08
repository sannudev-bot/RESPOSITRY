"""Asynchronous email (SMTP) with rich dashboard HTML layout and optional Telegram alerts."""
import html
import smtplib
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage

import config
import db
import strategy


def _send_telegram(text: str) -> None:
    tok = config._env("TELEGRAM_BOT_TOKEN")
    chat = config._env("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=8)
    except Exception:
        pass


_last_offline_alert_states: dict[str, bool | None] = {}
_monitor_started = False


def send_email_sync(
    subject: str,
    body: str,
    settings: dict[str, str] | None = None,
    html_body: str | None = None,
) -> tuple[bool, str]:
    s = settings or db.get_settings()
    if s.get("email_enabled") != "1":
        return False, "email_disabled"

    to_raw = (s.get("email_to") or "").strip()
    host = (s.get("smtp_host") or "").strip()
    port = int(s.get("smtp_port") or "587")
    user = (s.get("smtp_user") or "").strip()
    mail_from = (s.get("email_from") or "").strip() or user
    password = s.get("smtp_pass") or ""
    use_tls = s.get("smtp_tls", "1") == "1"

    recipients = [r.strip() for r in to_raw.split(",") if r.strip()]
    if not recipients or not host or not user or not password:
        return False, "incomplete_smtp_config"
    if "@" not in mail_from:
        return False, "missing_valid_mail_from (set Mail From e.g. Name <you@domain.com>)"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as smtp:
                smtp.login(user, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                if use_tls:
                    smtp.starttls(context=ctx)
                smtp.login(user, password)
                smtp.send_message(msg)
        return True, "sent"
    except Exception as exc:
        return False, str(exc)[:250]


def _should_email(category: str, s: dict[str, str]) -> bool:
    if s.get("email_enabled") != "1":
        return False
    mapping = {
        "trade": "notify_trades",
        "recovery": "notify_trades",
        "signal": "notify_signals",
        "offline": "notify_offline",
        "safety": "notify_safety",
    }
    key = mapping.get(category, "notify_trades")
    return s.get(key, "1") == "1"


def build_dashboard_email(
    event_type: str,
    detail: object,
    s: dict[str, str] | None = None,
    bot_id: str = config.BOT_NORMAL,
) -> tuple[str, str]:
    """Return (plain_text, html_layout) containing full live dashboard status & event context."""
    b = config.normalize_bot_id(bot_id)
    s = s or db.get_settings(b)
    tel = db.get_telemetry(b)
    day = strategy.trading_day(datetime.now(config.IST))
    day_stats = db.get_day_stats(day, bot_id=b)
    recent_trades = db.list_recent_trades(5, bot_id=b)
    now_ist = datetime.now(config.IST).strftime("%Y-%m-%d %H:%M:%S IST")

    hb = float(s.get("ea_hb", 0) or 0)
    hb_age = int(time.time() - hb) if hb > 0 else -1
    ea_online = 0 <= hb_age < 30
    ea_state = f"ONLINE ({hb_age}s ago)" if ea_online else ("OFFLINE" if hb_age >= 0 else "NEVER CONNECTED")

    has_data = bool(tel.get("has_data"))
    bal = float(tel.get("balance", 0) or 0)
    eq = float(tel.get("equity", 0) or 0)
    fm = float(tel.get("free_margin", 0) or 0)
    fpl = float(tel.get("managed_floating", 0) or 0)
    bid = float(tel.get("bid", 0) or 0)
    ask = float(tel.get("ask", 0) or 0)
    spread = float(tel.get("spread_pts", 0) or 0)
    digits = int(tel.get("digits", 1) or 1)
    positions = tel.get("positions", [])

    auto_txt = "ON" if s.get("auto") == "1" else "OFF"
    stop_txt = "ACTIVE" if s.get("stop") == "1" else "clear"
    day_status = s.get("ea_status") or "UNKNOWN"

    plain_lines = [
        f"SPX500 Automation Report - {event_type}",
        f"Time: {now_ist}",
        f"Detail: {detail}",
        "",
        f"EA: {ea_state} | Day Status: {day_status} | Auto: {auto_txt} | Emergency Stop: {stop_txt}",
        f"Balance: ${bal:,.2f} | Equity: ${eq:,.2f} | Free Margin: ${fm:,.2f}",
        f"Floating P/L: ${fpl:+.2f} | Today Realized P/L: ${day_stats['today_pl']:+.2f} ({day_stats['winning_trades']}W/{day_stats['losing_trades']}L)",
        f"SPX500: Bid {bid:.{digits}f} / Ask {ask:.{digits}f} (Spread {spread:.1f} pts)",
        f"Limits: MaxLoss=${s.get('daily_loss_limit', '0')} | ProfitTarget=${s.get('daily_profit_target', '0')} | MaxLot={s.get('max_lot', '1.00')}",
        f"Open Positions ({len(positions)}):",
    ]
    for p in positions:
        plain_lines.append(
            f"  - #{p['ticket']} {p['role']} {p['dir']} {p['lot']:.2f} @ {p['entry']:.{digits}f} (SL {p['sl']:.{digits}f} / TP {p['tp']:.{digits}f}) P/L ${p['profit'] + p['swap']:+.2f}"
        )

    esc = html.escape
    ev_color = "#22c55e" if "OPEN" in event_type or "TP" in event_type or "STATUS" in event_type else ("#f59e0b" if "RECOVERY" in event_type else "#ef4444" if any(k in event_type for k in ("SL", "LOCK", "CUTOFF", "STOP", "OFFLINE")) else "#3b82f6")

    pos_rows = "".join(
        f"<tr>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{esc(p['ticket'])}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{esc(p['role'])}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{esc(p['dir'])}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{p['lot']:.2f}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{p['entry']:.{digits}f}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148'>{p['sl']:.{digits}f} / {p['tp']:.{digits}f}</td>"
        f"<td style='padding:7px;border-bottom:1px solid #233148;color:{'#4ade80' if (p['profit']+p['swap'])>=0 else '#f87171'};font-weight:700'>${p['profit']+p['swap']:+.2f}</td>"
        f"</tr>"
        for p in positions
    ) or "<tr><td colspan='7' style='padding:10px;color:#8b9bb4;text-align:center'>No open bot positions</td></tr>"

    trade_rows = "".join(
        f"<tr>"
        f"<td style='padding:6px;border-bottom:1px solid #233148'>{esc(t['role'])}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #233148'>{esc(t['direction'])}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #233148'>{float(t['volume']):.2f}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #233148'>{float(t['entry_price']):.{digits}f} &rarr; {float(t['exit_price']):.{digits}f}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #233148'>{esc(t.get('close_reason_text') or '')}</td>"
        f"<td style='padding:6px;border-bottom:1px solid #233148;color:{'#4ade80' if t['net_profit']>=0 else '#f87171'};font-weight:700'>${t['net_profit']:+.2f}</td>"
        f"</tr>"
        for t in recent_trades
    ) or "<tr><td colspan='6' style='padding:10px;color:#8b9bb4;text-align:center'>No closed trades yet</td></tr>"

    html_doc = f"""<!doctype html>
<html><body style="margin:0;padding:16px;background:#0b1018;color:#e6edf7;font-family:Segoe UI,Arial,sans-serif;font-size:13px">
  <div style="max-width:680px;margin:0 auto;background:#121926;border:1px solid #233148;border-radius:12px;overflow:hidden">
    <div style="padding:16px 20px;border-bottom:1px solid #233148;background:#182234">
      <div style="font-size:11px;color:#8b9bb4;text-transform:uppercase;letter-spacing:1px">SPX500 Automation Pro</div>
      <div style="font-size:18px;font-weight:700;margin-top:4px;color:{ev_color}">{esc(event_type)}</div>
      <div style="font-size:12px;color:#8b9bb4;margin-top:2px">{esc(now_ist)}</div>
      <div style="margin-top:8px;padding:8px 10px;background:#0b1018;border-radius:6px;border-left:3px solid {ev_color}">{esc(str(detail))}</div>
    </div>

    <div style="padding:16px 20px">
      <table style="width:100%;border-collapse:collapse;margin-bottom:14px">
        <tr>
          <td style="padding:8px;background:#0b1018;border:1px solid #233148;width:25%"><div style="font-size:11px;color:#8b9bb4">Account Balance</div><div style="font-size:15px;font-weight:700">${bal:,.2f}</div></td>
          <td style="padding:8px;background:#0b1018;border:1px solid #233148;width:25%"><div style="font-size:11px;color:#8b9bb4">Equity</div><div style="font-size:15px;font-weight:700">${eq:,.2f}</div></td>
          <td style="padding:8px;background:#0b1018;border:1px solid #233148;width:25%"><div style="font-size:11px;color:#8b9bb4">Floating P/L</div><div style="font-size:15px;font-weight:700;color:{'#4ade80' if fpl>=0 else '#f87171'}">${fpl:+.2f}</div></td>
          <td style="padding:8px;background:#0b1018;border:1px solid #233148;width:25%"><div style="font-size:11px;color:#8b9bb4">Today P/L ({day_stats['winning_trades']}W/{day_stats['losing_trades']}L)</div><div style="font-size:15px;font-weight:700;color:{'#4ade80' if day_stats['today_pl']>=0 else '#f87171'}">${day_stats['today_pl']:+.2f}</div></td>
        </tr>
      </table>

      <div style="padding:10px 12px;background:#0b1018;border:1px solid #233148;border-radius:8px;margin-bottom:14px;line-height:1.7">
        <strong>EA Status:</strong> {esc(ea_state)} &nbsp;|&nbsp;
        <strong>Day Status:</strong> {esc(day_status)} &nbsp;|&nbsp;
        <strong>Auto:</strong> {esc(auto_txt)} &nbsp;|&nbsp;
        <strong>Stop:</strong> {esc(stop_txt)}<br>
        <strong>SPX500 Market:</strong> {f"Bid {bid:.{digits}f} / Ask {ask:.{digits}f} (Spread {spread:.1f} pts)" if has_data else "Waiting for MT5 feed"}<br>
        <strong>Risk Limits:</strong> Max Loss ${esc(s.get('daily_loss_limit','0'))} &nbsp;|&nbsp; Profit Target ${esc(s.get('daily_profit_target','0'))} &nbsp;|&nbsp; Max Lot {esc(s.get('max_lot','1.00'))} &nbsp;|&nbsp; Window {esc(s.get('start'))}-{esc(s.get('end'))} IST
      </div>

      <div style="font-weight:700;margin-bottom:6px">Open Positions ({len(positions)})</div>
      <table style="width:100%;border-collapse:collapse;font-size:12px;margin-bottom:14px">
        <tr style="color:#8b9bb4;text-align:left"><th style="padding:6px">Ticket</th><th>Role</th><th>Side</th><th>Lot</th><th>Entry</th><th>SL / TP</th><th>P/L</th></tr>
        {pos_rows}
      </table>

      <div style="font-weight:700;margin-bottom:6px">Recent Closed Trades</div>
      <table style="width:100%;border-collapse:collapse;font-size:12px">
        <tr style="color:#8b9bb4;text-align:left"><th style="padding:6px">Role</th><th>Side</th><th>Lot</th><th>Entry &rarr; Exit</th><th>Reason</th><th>Net P/L</th></tr>
        {trade_rows}
      </table>
    </div>
  </div>
</body></html>"""
    return "\n".join(plain_lines), html_doc


def notify_event(event_type: str, detail: object, notify: bool = False, category: str = "trade", bot_id: str = config.BOT_NORMAL) -> None:
    b = config.normalize_bot_id(bot_id)
    db.add_event(event_type, detail, category=category, bot_id=b)
    if not notify:
        return
    email_cfg = db.get_settings(config.BOT_NORMAL)
    bot_settings = db.get_settings(b) if b != config.BOT_NORMAL else email_cfg
    plain_text, html_doc = build_dashboard_email(event_type, detail, bot_settings, bot_id=b)
    tag = "SPX500 Bot" if b == config.BOT_NORMAL else "SPX500 7PM Shadow Bot"

    def _worker() -> None:
        _send_telegram(plain_text)
        if _should_email(category, email_cfg):
            ok, err = send_email_sync(f"[{tag}] {event_type}", plain_text, email_cfg, html_body=html_doc)
            if not ok and err != "email_disabled":
                db.add_event("email_error", f"{event_type}: {err}", category="EMAIL", bot_id=b)

    threading.Thread(target=_worker, daemon=True).start()


def build_status_summary(bot_id: str = config.BOT_NORMAL) -> str:
    plain, _ = build_dashboard_email("STATUS_REPORT", "Live dashboard status snapshot", bot_id=bot_id)
    return plain


def start_heartbeat_monitor() -> None:
    global _monitor_started
    if _monitor_started:
        return
    _monitor_started = True

    def _loop() -> None:
        while True:
            time.sleep(15)
            for b in config.VALID_BOTS:
                try:
                    s = db.get_settings(b)
                    hb = float(s.get("ea_hb", 0) or 0)
                    if hb <= 0:
                        continue
                    is_offline = (time.time() - hb) >= 45
                    prev = _last_offline_alert_states.get(b)
                    if prev is None:
                        _last_offline_alert_states[b] = is_offline
                        continue
                    if is_offline and not prev:
                        _last_offline_alert_states[b] = True
                        notify_event("EA_OFFLINE", f"MT5 EA disconnected ({int(time.time() - hb)}s without heartbeat)", notify=True, category="offline", bot_id=b)
                    elif not is_offline and prev:
                        _last_offline_alert_states[b] = False
                        notify_event("EA_BACK_ONLINE", "MT5 EA reconnected", notify=True, category="offline", bot_id=b)
                except Exception:
                    pass

    threading.Thread(target=_loop, daemon=True).start()
