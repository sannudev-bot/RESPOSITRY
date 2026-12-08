# VPS Deployment Guide (Ubuntu 24.04 Noble + Headless MT5 + Lite Panel)

Repository: `https://github.com/sannudev-bot/RESPOSITRY.git`

## Step 1: System Packages & WineHQ Stable
```bash
apt update && apt install -y python3 python3-venv git nginx certbot python3-certbot-nginx xvfb xdotool wget curl gnupg2
dpkg --add-architecture i386
mkdir -pm755 /etc/apt/keyrings
wget -qO- https://dl.winehq.org/wine-builds/winehq.key | gpg --dearmor -o /etc/apt/keyrings/winehq-archive.key
wget -qNP /etc/apt/sources.list.d/ https://dl.winehq.org/wine-builds/ubuntu/dists/noble/winehq-noble.sources
apt update
apt install -y --install-recommends winehq-stable
```

## Step 2: Bot Server Setup (`/opt/spx500-bot`)
```bash
git clone https://github.com/sannudev-bot/RESPOSITRY.git /opt/spx500-bot
cd /opt/spx500-bot
cp env.example .env
nano .env   # Set WEBHOOK_TOKEN, EA_KEY, PANEL_USER, PANEL_PASS
sed -i 's/\r$//' .env
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Create Systemd Service (`/etc/systemd/system/spx500-bot.service` — keep `-w 1 --threads 4` for SQLite):
```bash
cat << 'EOF' > /etc/systemd/system/spx500-bot.service
[Unit]
Description=SPX500 MT5 Bridge Server
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/spx500-bot
EnvironmentFile=/opt/spx500-bot/.env
ExecStart=/opt/spx500-bot/.venv/bin/gunicorn -w 1 --threads 4 -b 127.0.0.1:8000 server:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now spx500-bot
```

## Step 3: Nginx + Free HTTPS (`YOUR_DOMAIN` or `spx.YOUR-VPS-IP.nip.io`)
```bash
DOMAIN="spx.YOUR-VPS-IP.nip.io"   # or your domain
cat << EOF > /etc/nginx/sites-available/spx-bot
server {
    listen 80;
    server_name ${DOMAIN};
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
ln -sf /etc/nginx/sites-available/spx-bot /etc/nginx/sites-enabled/spx-bot
nginx -t && systemctl enable --now nginx && systemctl reload nginx
certbot --nginx -d "${DOMAIN}" --non-interactive --agree-tos --register-unsafely-without-email --redirect
```

## Step 4: Headless MT5 Setup (`/opt/mt5`) — No VNC
On your Windows PC, run `.\pack_mt5.ps1` inside the project folder to generate `mt5_files.zip` cleanly (automatically gathers `terminal64.exe`, `Config/servers.dat`, `SPX500_Bridge_EA.ex5`, `SPX500_Shadow7_EA.ex5`, and `MQL5/Presets/spx500.set` without `accounts.dat`).

Upload `mt5_files.zip` via WinSCP / FileZilla / `scp` to `/opt/mt5/` and unzip on VPS:
```bash
mkdir -p /opt/mt5
apt install -y unzip
cd /opt/mt5 && unzip -o mt5_files.zip
```
Required structure inside `/opt/mt5`:
- `/opt/mt5/terminal64.exe`
- `/opt/mt5/Config/servers.dat`
- `/opt/mt5/MQL5/Experts/SPX500_Bridge_EA.ex5` (and/or `SPX500_Shadow7_EA.ex5`)
- `/opt/mt5/MQL5/Presets/spx500.set` (with `InpServerUrl=http://127.0.0.1:8000` and matching `InpEaKey`)

Create `/opt/mt5/startup.ini`:
```bash
cat << 'EOF' > /opt/mt5/startup.ini
[Common]
Login=YOUR_MT5_LOGIN
Password=YOUR_MT5_PASSWORD
Server=YOUR_BROKER_SERVER
ProxyEnable=0
KeepPrivate=1
NewsEnable=0
CertInstall=0

[Experts]
Enabled=1
AllowLiveTrading=1
AllowDllImport=0

[StartUp]
Expert=SPX500_Bridge_EA
ExpertParameters=spx500.set
Symbol=SPX500
Period=M5
EOF
```

Create `/etc/systemd/system/mt5-spx500.service`:
```bash
cat << 'EOF' > /etc/systemd/system/mt5-spx500.service
[Unit]
Description=MT5 Headless (SPX500 Bridge EA)
After=network.target spx500-bot.service

[Service]
Type=simple
WorkingDirectory=/opt/mt5
Environment=WINEPREFIX=/opt/mt5/.wine
Environment=WINEDEBUG=-all
Environment=WINEDLLOVERRIDES=mscoree,mshtml=
ExecStart=/usr/bin/xvfb-run -a -s "-screen 0 1280x800x24" /usr/bin/wine /opt/mt5/terminal64.exe /portable /config:startup.ini
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now mt5-spx500
sleep 20
```

## Step 5: Allow WebRequest (`http://127.0.0.1:8000`) Without VNC
```bash
DISP=$(ps aux | grep -oE 'Xvfb :[0-9]+' | head -n1 | awk '{print $2}')
XA=$(ps aux | grep "Xvfb $DISP" | grep -o "/tmp/xvfb-run.[^ ]*/Xauthority" | head -n1)
export DISPLAY="$DISP" XAUTHORITY="$XA"
xdotool mousemove 545 575 click 1; sleep 0.3
xdotool key ctrl+o; sleep 0.7
WID=$(xdotool search --name "Options" | head -n1)
xdotool mousemove --window "$WID" 145 90 click --window "$WID" 1; sleep 0.3
xdotool mousemove --window "$WID" 120 237; sleep 0.1
xdotool click --window "$WID" 1; sleep 0.15; xdotool click --window "$WID" 1; sleep 0.4
xdotool type --delay 30 "http://127.0.0.1:8000"; sleep 0.3
xdotool key Return; sleep 0.3
xdotool mousemove --window "$WID" 410 368 click --window "$WID" 1
```

## Step 6: Verify
```bash
systemctl is-active spx500-bot mt5-spx500 nginx
curl -s https://YOUR_DOMAIN/health
curl -s -u admin:YOUR_PANEL_PASS "https://YOUR_DOMAIN/lite/live?bot=normal" | head -c 400
curl -s -u admin:YOUR_PANEL_PASS "https://YOUR_DOMAIN/api/state?bot=normal" | head -c 400
iconv -f UTF-16LE -t UTF-8 /opt/mt5/MQL5/logs/$(date +%Y%m%d).log | tail -n 10
```

Open Lite control panel in browser:
- `https://YOUR_DOMAIN/lite?bot=normal`
- `https://YOUR_DOMAIN/lite?bot=shadow7`
