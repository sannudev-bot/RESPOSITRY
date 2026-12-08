# SPX500 UT Bot + Supertrend → MT5 Bridge (Lite Panel)

Two-bot isolated MT5 automation server with a lightweight live-updating web panel at `/lite`.

## Project Files
- `server.py` & `run_local.py` — Flask + Waitress (local Windows) / Gunicorn (Linux VPS) entrypoint.
- `routes_panel.py` & `templates/lite.html`, `templates/_lite_macros.html` — Lite panel UI (`/lite?bot=normal` & `/lite?bot=shadow7`) with 2s auto-refresh, Bot Mood status banner, and live running trades table.
- `routes_api.py`, `strategy.py`, `db.py`, `notifier.py`, `auth.py`, `config.py` — Webhook receiver (`/webhook`), MT5 EA sync (`/poll`, `/event`), health (`/health`), SQLite persistence, and notifications.
- `SPX500_Bridge_EA.mq5` / `SPX500_Bridge_EA.ex5` — Bot 1 EA (Magic `50050001`).
- `ut_supertrend_alert.pine` — TradingView closed-bar alert script for Bot 1.
- `sdcsdc.set` — Sample MT5 preset inputs.
- `VPS_SETUP.md` — Complete Ubuntu VPS + Headless Wine/MT5 deployment guide.

## Quick Local Start (Windows)
1. Copy `env.example` to `.env` and fill `WEBHOOK_TOKEN`, `EA_KEY`, `PANEL_USER`, `PANEL_PASS`.
2. Run `.venv\Scripts\python.exe run_local.py`.
3. Open `http://127.0.0.1:8000/lite` (redirects from `/`).

## VPS Deployment (Ubuntu + Gunicorn + Nginx + Headless MT5)
Follow [VPS_SETUP.md](VPS_SETUP.md) to clone, configure `.env`, run `gunicorn -w 1 --threads 4 -b 127.0.0.1:8000 server:app`, enable HTTPS with Nginx/Certbot, and run headless MT5.
