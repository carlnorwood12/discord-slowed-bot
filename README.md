# Audiophile Slowed + Reverb Discord Bot

Discord bot powered by the exact **48 kHz / 32-bit float Spotify Pedalboard + 33-bit `libsoxr` varispeed** mastering engine behind `Car Bass 0.91x`.

## Commands

| Command | What it does |
| --- | --- |
| `/slowed` | Attach any audio file (`.mp3`, `.wav`, `.flac`, `.m4a`, `.aac`, `.ogg`, `.opus`), pick one of 12 studio presets (default: **Car Bass 0.91x**, including **8D Audio 1.00x**), optionally tweak `speed`, `bass_db`, `wet_db`, `rt60`, or `output_format`, and get back the mastered file + 1-click remix buttons. |
| `/presets` | Show all 12 studio presets (`car-bass`, `classic`, `subtle`, `dreamy`, `rnb-hall`, `bathroom`, `8d-audio`, `8d-slowed`, `vhs-tape`, `screwed`, `cathedral`, `rainy-night`). |
| `/play` | Render an uploaded track through the studio engine and stream it losslessly (`48 kHz` → `256 kbps Opus`) into your Voice Channel. |
| `/skip`, `/stop`, `/leave` | Voice Channel playback controls. |

## Setup (3 Minutes)

### 1. Create a Discord Bot
1. Open the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. Go to **Bot** → click **Reset Token** and copy your token. *(No privileged intents are required!)*
3. Go to **OAuth2 → URL Generator**:
   - **Scopes:** `bot`, `applications.commands`
   - **Bot Permissions:** `Send Messages`, `Attach Files`, `Embed Links`, `Connect`, `Speak`
4. Open the generated URL to invite the bot to your server.

### 2. Configure `.env`
```bash
cp .env.example .env
# Edit .env and paste your DISCORD_TOKEN (and optionally DISCORD_GUILD_ID for instant slash-command sync)
```

### 3. Run Locally (macOS / Linux)
Requires `ffmpeg` (with `libsoxr` and `libmp3lame`) installed on your system (`brew install ffmpeg` on macOS).

```bash
# Using the existing workspace virtualenv:
../.venv/bin/python bot.py
```

### Or Run with Docker (VPS / Railway / Fly.io)
```bash
docker build -t slowed-reverb-bot .
docker run --env-file .env slowed-reverb-bot
```

## Free 24/7 Cloud Hosting (Render + UptimeRobot, No Credit Card)

This bot is pre-configured for **Render's Free Web Service** (512 MB RAM, native Docker with `ffmpeg`/`libsoxr`/`libopus`, 750 free hours/month) with streaming low-RAM DSP and a built-in `/health` endpoint.

### 1. Push to a Private GitHub Repo
```bash
cd discord-slowed-bot
git remote add origin https://github.com/<YOUR_USER>/discord-slowed-bot.git
git push -u origin main
```
*(Your local `.env` is ignored by `.gitignore` and `.dockerignore` and will never be uploaded.)*

### 2. Deploy on Render (Free, No Card Required)
1. Sign up / log in at [dashboard.render.com](https://dashboard.render.com) with GitHub.
2. Click **New + → Blueprint** (or **Web Service**), select your `discord-slowed-bot` repo.
   - If using **Blueprint**, Render reads `render.yaml` automatically — just paste your `DISCORD_TOKEN` when prompted and click **Apply**.
   - If using **Web Service**, choose **Docker** runtime, **Free** instance type, Health Check Path `/health`, and add environment variables `DISCORD_TOKEN` and `MAX_CONCURRENT_JOBS=1`.
3. Wait ~2–3 minutes for the Docker image to build and deploy. Copy your live URL: `https://<your-service>.onrender.com`.

### 3. Keep It Online 24/7 with UptimeRobot (Free)
Render free web services sleep after 15 minutes without an HTTP request. Ping `/health` every 5 minutes to keep the bot awake 24/7:
1. Sign up free at [uptimerobot.com](https://uptimerobot.com) (or [cron-job.org](https://cron-job.org)).
2. Click **Add New Monitor**:
   - **Monitor Type:** `HTTP(s)`
   - **URL:** `https://<your-service>.onrender.com/health`
   - **Monitoring Interval:** `5 minutes`
3. Save — your Discord bot is now online 24/7 for free.
