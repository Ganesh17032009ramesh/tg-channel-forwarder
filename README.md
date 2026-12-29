# Telegram Channel → Group Copy Forwarder

Copies messages (including photos, videos, documents, captions, formatting, and multi-item albums) from one or more **private/public channels** to **per-channel mapped groups** using your **Pyrogram / Pyrofork StringSession** — without any `"Forwarded from"` header.

Includes a **separate Telegram Control Bot** (locked strictly to your `ADMIN_IDS`) with inline buttons and slash commands so you can add/remove multiple source channels and link target groups straight from Telegram.

## Features

- **Copy/resend (no forward tag):** uses `copy_message` and `copy_media_group` (albums deduplicated automatically).
- **Per-channel routing:** each source channel has its own list of target groups.
- **Easy discovery:** scan private channels and groups directly from your user account via buttons, or forward a message from any channel/group to the control bot.
- **Safe delivery:** sequential queue, configurable delay between sends, `FloodWait` retry handling, pause/resume toggle, per-route sent/failed stats.
- **Access diagnostics:** `Check Access` button (`/test <channel_id>`) verifies the source channel isn't content-protected and checks sending status in each linked group.
- **SQLite persistence:** channels, groups, routes, and settings survive restarts.
- **Python 3.14 ready:** uses `pyrofork>=2.3.69` (drop-in maintained Pyrogram fork).

## Setup

1. Install dependency:
   ```bash
   pip install -r requirements.txt
   ```
   *(Optional: `tgcrypto` speeds up encryption if your system has a C compiler.)*

2. Copy `.env.example` to `.env` and fill in your credentials:
   ```bash
   cp .env.example .env
   ```
   Required variables:
   - `API_ID` and `API_HASH` from https://my.telegram.org
   - `USER_STRING_SESSION` (your existing Pyrogram/Pyrofork StringSession, or generate one with `python3 generate_session.py`)
   - `BOT_TOKEN` from `@BotFather`
   - `ADMIN_IDS` — your numeric Telegram user ID (comma-separated if multiple)

3. Run:
   ```bash
   python3 main.py
   ```

4. Open your control bot in Telegram and send `/start`.

## Control Bot Commands

| Command | Description |
| --- | --- |
| `/start` or `/menu` | Open interactive dashboard |
| `/channels` | List configured source channels |
| `/groups` | List saved target groups |
| `/addchannel <id\|@user\|link>` | Add a source channel manually |
| `/addgroup <id\|@user\|link>` | Save a target group manually |
| `/link <channel_id> <group_id>` | Link a group to a channel |
| `/unlink <channel_id> <group_id>` | Unlink a group from a channel |
| `/pause` / `/resume` | Pause or resume forwarding |
| `/delay <seconds>` | Set delay between target sends (0–60s) |
| `/status` | Show queue, stats, and per-channel summary |
| `/test <channel_id>` | Check access & permissions (read-only) |

## Deploy (Render / Railway / Koyeb / Docker)

- **Worker / Procfile:** uses `Procfile` (`worker: python3 -u main.py`).
- **Docker:** uses `Dockerfile`. Mount a persistent volume at `/app/data` (or set `DB_PATH`) so your channels, groups, and routes survive redeploys.
- Set these **Environment Variables / Secrets** in your host dashboard (do **not** commit `.env`):
  - `API_ID`
  - `API_HASH`
  - `USER_STRING_SESSION`
  - `BOT_TOKEN`
  - `ADMIN_IDS`
  - Optional: `DB_PATH`, `DEFAULT_DELAY_SECONDS`, `MAX_RETRIES`, `LOG_LEVEL`

## Notes

- Your **user account** must be a member of every source private channel and every target group.
- Channels with **content protection (`has_protected_content`)** cannot be copied by Telegram's API; the bot logs a clear error instead of crashing.
- Never share or commit `.env` or `USER_STRING_SESSION`.
