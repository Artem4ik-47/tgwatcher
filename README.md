# tgwatcher

Watches all your Telegram chats. When a message is deleted, it sends you the saved copy (text and media) through your own bot. It does the same for edits, with the text before and after.

Each report is two parts: an info card with real headings (a Telegram rich message, Bot API 10.2) followed by the exact copy of the message, with media sent as a normal file. If Telegram rejects the rich message, the card falls back to bold-header formatting and a warning is written to the log.

Telegram never says what a deleted message contained, so tgwatcher saves every message as it arrives (SQLite plus downloaded media) and looks it up when a deletion shows up.

- Self-destructing photos and videos are saved the moment they arrive and sent to you right away as normal media, marked "⏳ Self-destructing media". If that send fails, the copy is sent when the media expires instead.
- Polls: a deleted poll is sent with its question, options and vote counts. Changes to a poll are reported as "📊 Poll updated": a new, removed or renamed option, a changed question, the poll being closed, and new votes, retracted votes and changed votes. Public polls say who voted. Anonymous polls only report counts. Polls are re-checked every 60 seconds (`POLL_REFRESH_SECONDS`) for 7 days after they were posted, because Telegram doesn't push every change.
- Other message types: locations (including live ones), venues and contacts are resent as the real thing. Dice, games, invoices, giveaways, stories, to-do lists, paid media and link previews are described in text. Reports also show where a message was forwarded from and what it replied to, and the copy keeps the original formatting (bold, links, quotes).
- Edits: changed text is reported as before and after, and so is formatting-only changes. If the photo, video or file in a message is swapped, the old one is sent to you. Link previews and moving live locations are updated silently.
- Per-file media limit: 200 MB (`MEDIA_MAX_MB`). Bigger files are logged as text only.
- Total media limit: 30 GB (`MEDIA_TOTAL_MAX_GB`). When it's full, the oldest media is deleted first.
- Messages and media older than 30 days are removed (`RETENTION_DAYS`).
- Self-destructing media is best effort: Telegram may refuse to give a view-once item to a third-party client. If the download fails, you get a text notice instead of the media.
- Secret chats can't be watched. Deletions that happen while tgwatcher is off are only caught if Telegram replays them on reconnect.

## How it works

Two Telegram clients run in one process:

- a **user client** logged in as your account with `API_ID` and `API_HASH`. It sees all your chats.
- a **bot client** using `BOT_TOKEN`. It sends the reports to you.

## Deploy on a VPS

The code is copied to the server with `rsync`, so the repo can stay private and the server needs no GitHub access. The steps assume a systemd server (Debian, Ubuntu, Fedora and similar). Replace `USER@VPS` with your login, for example `root@1.2.3.4` or an SSH alias.

1. **On your computer**, fill in the config in the project folder.

   ```bash
   cp .env.example .env
   nano .env
   ```

   Set `API_ID`, `API_HASH` (from https://my.telegram.org) and `BOT_TOKEN` (from @BotFather). The rest can stay as it is.

2. **On the VPS**, install Python.

   ```bash
   # Debian / Ubuntu
   sudo apt update && sudo apt install -y python3 python3-venv rsync
   # Fedora
   sudo dnf install -y python3 rsync
   ```

3. **On your computer**, copy the files to `~/tgwatcher` on the VPS. This includes your `.env`, which travels over SSH. It skips local data, sessions and the virtualenv.

   ```bash
   rsync -av --exclude '.git' --exclude '.venv' --exclude 'data' \
         --exclude '__pycache__' --exclude '*.session*' \
         ./ USER@VPS:tgwatcher/
   ```

   Run it from the project folder. Without `rsync`, use `tar` instead:

   ```bash
   tar --exclude=.git --exclude=.venv --exclude=data --exclude=__pycache__ --exclude='*.session*' -czf - . \
     | ssh USER@VPS 'mkdir -p tgwatcher && tar -xzf - -C tgwatcher'
   ```

4. **On the VPS**, create the virtualenv and install the dependencies.

   ```bash
   cd ~/tgwatcher
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   chmod 600 .env
   ```

5. **On the VPS**, log in once in the foreground. It asks for your phone number with country code, the login code Telegram sends you and your 2FA password if you have one. Type your phone number, not the bot token. The sessions are saved in `data/`.

   ```bash
   .venv/bin/python tgwatcher.py
   ```

   Wait for the "✅ tgwatcher started" message from your bot, then stop it with Ctrl+C.

   If it says the bot can't reach you, open your bot in Telegram, press **Start**, and run it again.

6. **On the VPS**, install the service so it runs in the background and survives reboots.

   ```bash
   mkdir -p ~/.config/systemd/user
   cp tgwatcher.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now tgwatcher
   loginctl enable-linger "$USER"   # keep it running after you log out
   ```

7. Check that it works.

   ```bash
   systemctl --user status tgwatcher
   journalctl --user -u tgwatcher -f
   ```

   Then send yourself a message from another account, delete it, and the copy should arrive from the bot.

## Update

Run the same `rsync` command from step 3 on your computer. It never touches `data/` or the sessions on the server. Then restart:

```bash
ssh USER@VPS 'cd ~/tgwatcher && .venv/bin/pip install -q -r requirements.txt && systemctl --user restart tgwatcher'
```

## Run locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill it in
.venv/bin/python tgwatcher.py
```

## Files and backups

| Path | What it is |
| --- | --- |
| `.env` | Your secrets. Never committed. |
| `data/user.session` | Your logged-in Telegram session. Treat it like a password. |
| `data/bot.session` | The bot session. |
| `data/messages.db` | Saved messages and edit history. |
| `data/media/` | Saved media, in `<chat id>/<message id>/` folders. |

Back up `data/` if you want to keep the history. Keep `.env` and `data/` private. Anyone with `user.session` has access to your account.

## Security

If your bot token or API hash was ever posted anywhere public, revoke the token in @BotFather (`/revoke`) and put the new one in `.env`.
