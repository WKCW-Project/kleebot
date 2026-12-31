# kleebot

Mirror posts from a public Telegram source channel to your own channel via a
Telegram bot. New posts are sent automatically, edited source posts are edited
in your channel too, and posts that already exist in your channel (e.g. posted
manually) can be skipped by matching their Download link.

## Requirements

- Python 3.10+
- A Telegram bot from [@BotFather](https://t.me/BotFather)
- The bot must be an **admin** in your target channel (post/edit permission)
- Source channel must be **public** with web preview enabled

## Setup

```bash
cd kleebot
pip install -r requirements.txt
cp .env.example .env
nano .env
```

Fill in `.env`:

| Variable | Required | Description |
|---|---|---|
| `BOT_TOKEN` | yes | Bot token from BotFather |
| `TARGET_CHAT` | yes | Your channel, `@username` or `-100xxxxxxxxxx` |
| `SOURCE_CHANNELS` | yes | Public source channel(s), comma separated: `@src1,@src2` |
| `KEYWORDS` | no | Comma-separated keyword filter (case-insensitive). Empty = all posts |
| `POLL_INTERVAL` | no | Seconds between checks (default `60`, minimum `10`) |
| `POST_EXISTING` | no | `1` = also post existing source posts on first run |
| `SHOW_SOURCE` | no | `1` = append a "Source" link to each post |
| `LINK_WITH_URL` | no | `0` = link label is clickable and URL is hidden (default); `1` = show links as `Download (https://...)` |
| `REPLACE_CHANNELS` | no | Replace mentions/links, format `@old=@new,@old2=@new2` |
| `DEDUPE_TARGET` | no | `1` = skip a post if its Download link already exists in your channel |
| `TARGET_PREVIEW` | no | Public username of your channel for dedupe if `TARGET_CHAT` is `-100...` |
| `STICKER_ID` | no | Sticker `file_id` sent to the target channel before each new post. Empty = disabled. Get it via `--get-sticker` or `--sticker-pack <name>` |
| `STICKER_DELAY` | no | Seconds to wait after the sticker before posting (default `30`) |
| `DB_PATH` | no | SQLite state file (default `mirror.db` in the script folder) |

## Usage

```bash
# Check that source posts can be read (sends nothing)
python3 mirror.py --check --limit 5

# Verify the bot can post to your channel
python3 mirror.py --test

# Get the sticker file_id to use for STICKER_ID, method 1:
# send a sticker to the bot privately (or post it in the target channel) first
python3 mirror.py --get-sticker

# Method 2: list all stickers and file_ids from a sticker pack
python3 mirror.py --sticker-pack heybyben_by_fStikBot

# Run one poll and exit (good for cron)
python3 mirror.py --once

# Run continuously, polling every POLL_INTERVAL seconds
python3 mirror.py
```

On the first run with `POST_EXISTING=0`, existing posts visible in the source
preview (about the last 20) are marked as already seen and skipped; only new
posts after that are mirrored. Set `POST_EXISTING=1` if you want those existing
posts to be posted too (dedupe still skips ones already in your channel).

## Run 24/7 with systemd (optional)

```ini
# ~/.config/systemd/user/kleebot.service
[Unit]
Description=kleebot Telegram channel mirror

[Service]
WorkingDirectory=/path/to/kleebot
ExecStart=/usr/bin/python3 /path/to/kleebot/mirror.py
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now kleebot
journalctl --user -u kleebot -f
```

Or use cron every minute with `python3 mirror.py --once`.

## Notes

- Only public channels with web preview are supported. The preview shows about
  the last 20 posts, so lower `POLL_INTERVAL` for very busy channels.
- Photos: only the first photo is sent. Videos, files/ROM zips, polls and photo
  albums are not downloaded; such posts are sent as text if they have text.
- Dedupe compares the Download link (anchor labeled "Download"/"Unduh") of a
  source post with posts visible in your target channel preview. URLs are
  normalized (http/https, `www.`, trailing slash, `utm_*`/`usp` ignored).
- Post edits are applied to posts sent by the bot. Manually posted duplicates
  are skipped and not updated when the source post changes.
- Sticker: when a new post is detected, the bot sends the sticker to the target
  channel first, waits `STICKER_DELAY` seconds, then posts the message. Edits
  and first-run backfills (`POST_EXISTING=1`) do not send a sticker.
- If you want to reset state, delete `mirror.db` and run again.
- To troubleshoot: `--check` empty means wrong username/private channel/no web
  preview; `--test` fails means wrong token, wrong `TARGET_CHAT`, or bot is not
  an admin in the channel.
