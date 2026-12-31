# tgwatcher

Watches all your Telegram chats. When a message is deleted, it sends you the saved copy (text and media) through your own bot. It does the same for edits, with the text before and after.

Each report is two parts: an info card with real headings (a Telegram rich message, Bot API 10.2) followed by the exact copy of the message, with media sent as a normal file. If Telegram rejects the rich message, the card falls back to bold-header formatting and a warning is written to the log.

Telegram never says what a deleted message contained, so tgwatcher saves every message as it arrives (SQLite plus downloaded media) and looks it up when a deletion shows up.

- Self-destructing photos and videos are saved the moment they arrive and sent to you right away as normal media, marked "⏳ Self-destructing media". If that send fails, the copy is sent when the media expires instead.
- Polls: a deleted poll is sent with its question, options and vote counts. Nothing else about polls is sent to you. Changes (votes, revotes, retracted votes, new, removed or renamed options, a changed question, closing) are still tracked and logged, so you can read them with `python3 show_polls.py` (add `--last 20`, `--chat NAME` or `--state`). Public polls log who voted, anonymous polls only counts. Polls are re-checked every 60 seconds (`POLL_REFRESH_SECONDS`) for 7 days after they were posted, because Telegram doesn't push every change.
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

## Controlling it from the bot

History is saved from every chat. You choose which chats send you reports. All chats are on until you mute them.

- `/chats` lists your chats with a ✅ / 🔇 button for each. `/chats name` searches by name.
- `/muted` lists the muted chats.
- Each report card has a **🔇 Mute this chat** button.

Only your account can use these. Deletions and edits that happen while a chat is muted are not sent after you unmute it. The mute list is kept in `data/messages.db`, so `clear_data.sh` and `clear_everything.sh` reset it.

## When a whole chat is deleted

Instead of one report per message, you get a "🗑 Chat deleted" card and one zip:

- `index.html`: the chat laid out as bubbles. Photos show in place, video and voice play in the browser.
- `chat.md`: the same chat as Markdown.
- `media/`: the saved files. Above 1.9 GB they continue in further parts, which you unzip into the same folder.

It holds only what tgwatcher saved, so nothing from before it started or older than `RETENTION_DAYS`. A chat counts as deleted when 5 or more messages vanish and nothing is left in it. To tell the two apart, deletion reports arrive about 5 seconds late. Deleting a supergroup or channel itself may not report any message ids, and then nothing is sent.

## Deploy on a VPS

These steps are for a systemd server (Debian, Ubuntu, Fedora and similar). The repo uses SHA-256 object hashes, so you need **git 2.42 or newer**. Check with `git --version`.

1. Install the prerequisites.

   ```bash
   # Debian / Ubuntu
   sudo apt update && sudo apt install -y git python3 python3-venv
   # Fedora
   sudo dnf install -y git python3
   ```

2. Clone the repo. The unit file expects `~/tgwatcher`.

   ```bash
   cd ~
   git clone https://github.com/Artem4ik-47/tgwatcher.git
   cd tgwatcher
   ```

3. Create the virtualenv and install the dependencies.

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

4. Create the config.

   ```bash
   cp .env.example .env
   nano .env
   ```

   Set `API_ID`, `API_HASH` (from https://my.telegram.org) and `BOT_TOKEN` (from @BotFather). The rest can stay as it is.

5. Log in once, in the foreground. It asks for your phone number, the login code and your 2FA password if you have one. Sessions are saved in `data/`.

   ```bash
   .venv/bin/python tgwatcher.py
   ```

   Wait for the "✅ tgwatcher started" message from your bot, then stop it with Ctrl+C.

   ### The login code doesn't arrive on the VPS

   This happens on some servers. Telegram treats logins from data-center IP addresses as suspicious and may not send the code at all, or send it where you won't look. Nothing is wrong with tgwatcher or your credentials. Try these in order:

   1. Check the **"Telegram"** chat inside the Telegram app on your phone or computer. By default the code is delivered there, as a message from Telegram, and not by SMS. It can take up to a minute.
   2. Don't press retry over and over. Too many attempts make Telegram block code requests for hours.
   3. If nothing arrives, log in on your own computer, where the code does arrive, and copy the session file to the VPS:

   ```bash
   # on your computer, in the project folder
   .venv/bin/python tgwatcher.py        # log in, wait for "✅ tgwatcher started", press Ctrl+C
   scp data/user.session USER@VPS:tgwatcher/data/
   rm data/user.session                 # never run the same session in two places at once
   ```

   Then continue with the next step. Don't run tgwatcher on both machines with the same session at the same time. Telegram then ends the session and you have to log in again. After copying, the VPS shows up as a new device in Telegram's **Settings → Devices**, which is expected.

   If it says the bot can't reach you, open your bot in Telegram, press **Start**, and run it again.

6. Install the service so it runs in the background and survives reboots.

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

```bash
cd ~/tgwatcher
git pull
.venv/bin/pip install -r requirements.txt
systemctl --user restart tgwatcher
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
