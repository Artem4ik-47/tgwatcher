#!/usr/bin/env python3
"""tgwatcher: keeps a copy of your Telegram messages and sends you the copy
(through your own bot) when a message is deleted or edited.

Two Telethon clients:
  * user client: logs in as your account, sees all your chats
  * bot client:  uses the bot token, sends the reports to you
"""
import asyncio
import html
import json
import logging
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.tl.types import PeerChannel, User

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")


def need(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"Missing {name}. Copy .env.example to .env and fill it in.")
    return value


API_ID = int(need("API_ID"))
API_HASH = need("API_HASH")
BOT_TOKEN = need("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "").strip() or 0)  # 0 = the logged-in account
MEDIA_MAX_BYTES = int(float(os.getenv("MEDIA_MAX_MB", "200")) * 1024**2)
MEDIA_TOTAL_MAX_BYTES = int(float(os.getenv("MEDIA_TOTAL_MAX_GB", "30")) * 1024**3)
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "30"))
DATA = Path(os.getenv("DATA_DIR", "") or BASE / "data")
MEDIA_DIR = DATA / "media"
DOWNLOAD_CONCURRENCY = 3

DATA.mkdir(parents=True, exist_ok=True)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("tgwatcher")

# ----------------------------------------------------------------- storage

db = sqlite3.connect(DATA / "messages.db")
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS messages (
        chat_id     INTEGER NOT NULL,
        msg_id      INTEGER NOT NULL,
        is_channel  INTEGER NOT NULL,
        sender_id   INTEGER,
        sender_name TEXT,
        chat_title  TEXT,
        date        TEXT NOT NULL,
        text        TEXT NOT NULL DEFAULT '',
        media_kind  TEXT,
        media_path  TEXT,
        media_size  INTEGER NOT NULL DEFAULT 0,
        media_note  TEXT,
        deleted     INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        PRIMARY KEY (chat_id, msg_id)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_id ON messages (msg_id, is_channel);
    CREATE INDEX IF NOT EXISTS idx_created ON messages (created_at);
    CREATE TABLE IF NOT EXISTS edits (
        chat_id  INTEGER NOT NULL,
        msg_id   INTEGER NOT NULL,
        old_text TEXT,
        new_text TEXT,
        ts       TEXT NOT NULL
    );
    """
)
if "ttl_seconds" not in {r["name"] for r in db.execute("PRAGMA table_info(messages)")}:
    db.execute("ALTER TABLE messages ADD COLUMN ttl_seconds INTEGER")  # self-destruct timer
db.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fmt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def remove_media_file(path: str | None) -> None:
    if not path:
        return
    p = Path(path)
    try:
        p.unlink(missing_ok=True)
        for parent in (p.parent, p.parent.parent):  # message dir, chat dir
            if parent != MEDIA_DIR and parent.is_relative_to(MEDIA_DIR):
                parent.rmdir()
    except OSError:
        pass  # directory not empty, or already gone


reserved_bytes = 0  # bytes of downloads currently in flight


def stored_media_bytes() -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(media_size), 0) FROM messages WHERE media_path IS NOT NULL"
    ).fetchone()
    return int(row[0])


def ensure_space(size: int) -> None:
    """Evict the oldest media until `size` more bytes fit under the total cap."""
    total = stored_media_bytes() + reserved_bytes
    while total + size > MEDIA_TOTAL_MAX_BYTES:
        row = db.execute(
            "SELECT chat_id, msg_id, media_path, media_size FROM messages "
            "WHERE media_path IS NOT NULL ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            break
        remove_media_file(row["media_path"])
        db.execute(
            "UPDATE messages SET media_path = NULL, media_size = 0, "
            "media_note = 'media evicted (storage cap)' WHERE chat_id = ? AND msg_id = ?",
            (row["chat_id"], row["msg_id"]),
        )
        db.commit()
        total -= row["media_size"]
        log.info("evicted media of %s/%s to stay under the cap", row["chat_id"], row["msg_id"])


def rescan_media() -> None:
    """At startup: make the DB agree with what is really on disk."""
    for row in db.execute(
        "SELECT chat_id, msg_id, media_path FROM messages WHERE media_path IS NOT NULL"
    ).fetchall():
        p = Path(row["media_path"])
        if p.exists():
            db.execute(
                "UPDATE messages SET media_size = ? WHERE chat_id = ? AND msg_id = ?",
                (p.stat().st_size, row["chat_id"], row["msg_id"]),
            )
        else:
            db.execute(
                "UPDATE messages SET media_path = NULL, media_size = 0, "
                "media_note = 'media file missing' WHERE chat_id = ? AND msg_id = ?",
                (row["chat_id"], row["msg_id"]),
            )
    db.commit()
    ensure_space(0)


def cleanup_old() -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
    rows = db.execute(
        "SELECT chat_id, msg_id, media_path FROM messages WHERE created_at < ?", (cutoff,)
    ).fetchall()
    for row in rows:
        remove_media_file(row["media_path"])
    db.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
    db.execute("DELETE FROM edits WHERE ts < ?", (cutoff,))
    db.commit()
    if rows:
        log.info("cleanup: removed %d messages older than %d days", len(rows), RETENTION_DAYS)


# ----------------------------------------------------------------- helpers


def display_name(ent) -> str:
    if ent is None:
        return "unknown"
    if isinstance(ent, User):
        name = " ".join(p for p in (ent.first_name, ent.last_name) if p) or "deleted account"
        return f"{name} (@{ent.username})" if ent.username else name
    return getattr(ent, "title", None) or "unknown"


def media_kind(m) -> str | None:
    if m.photo:
        return "photo"
    if m.voice:
        return "voice"
    if m.video_note:
        return "video_note"
    if m.sticker:
        return "sticker"
    if m.gif:
        return "gif"
    if m.video:
        return "video"
    if m.audio:
        return "audio"
    if m.document:
        return "file"
    if m.media:
        return type(m.media).__name__.replace("MessageMedia", "").lower() or "media"
    return None


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def chunks(text: str, size: int = 4000):
    for i in range(0, len(text), size):
        yield text[i : i + size]


# ----------------------------------------------------------------- app


async def main() -> None:
    user = TelegramClient(str(DATA / "user"), API_ID, API_HASH)
    bot = TelegramClient(str(DATA / "bot"), API_ID, API_HASH)
    bot.parse_mode = "html"  # every piece of user content below goes through esc()

    # --- login (user): interactive the first time only
    await user.connect()
    if not await user.is_user_authorized():
        if not sys.stdin.isatty():
            sys.exit(
                "Not logged in. Run `python tgwatcher.py` once in a terminal to log in, "
                "then start the service."
            )

        def ask_phone() -> str:
            # Telethon's own prompt also accepts a bot token, which logs in as a bot.
            while True:
                value = input("Your phone number with country code (e.g. +15551234567): ").strip()
                if value.startswith("+") and value[1:].replace(" ", "").isdigit():
                    return value
                print("That's not a phone number. This login is for your personal account, not the bot.")

        await user.start(phone=ask_phone)
    me = await user.get_me()
    if me.bot:
        sys.exit(
            f"{DATA / 'user.session'} is logged in as a bot, not as you. "
            "Delete it and run again, then log in with your phone number."
        )
    owner_id = OWNER_ID or me.id

    # --- login (bot)
    await bot.start(bot_token=BOT_TOKEN)
    bot_me = await bot.get_me()

    @bot.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def on_bot_message(event):
        # Any message from the owner also lets the bot cache the owner's access hash.
        if event.sender_id == owner_id and (event.raw_text or "").startswith("/start"):
            await event.respond("tgwatcher is watching your chats.")

    async def owner_reachable() -> bool:
        try:
            await bot.get_input_entity(owner_id)
            return True
        except ValueError:
            return False

    if not await owner_reachable():
        log.info("bot doesn't know the owner yet, sending /start to it from the user account")
        await user.send_message(bot_me.username, "/start")
        for _ in range(20):
            await asyncio.sleep(0.5)
            if await owner_reachable():
                break
        else:
            sys.exit(f"Bot can't reach you. Open @{bot_me.username} in Telegram and press Start.")

    rescan_media()
    cleanup_old()

    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
    pending: dict[tuple[int, int], asyncio.Task] = {}

    # ---- sending reports

    def _post_rich(payload: dict) -> None:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendRichMessage",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None

    async def send_info(rich_html: str, fallback_html: str) -> None:
        """Info card as a rich message (real <h2> headings); classic HTML if that fails."""
        try:
            await asyncio.to_thread(
                _post_rich, {"chat_id": owner_id, "rich_message": {"html": rich_html}}
            )
        except Exception as e:
            log.warning("rich message failed (%s), using classic formatting", e)
            await bot.send_message(owner_id, fallback_html, link_preview=False)

    async def send_plain(text: str) -> None:
        for part in chunks(text):
            await bot.send_message(owner_id, part, parse_mode=None, link_preview=False)

    async def send_card(title: str, row=None, notes: tuple[str, ...] = ()) -> None:
        """`title` and `notes` are trusted markup from this file; the row fields are escaped."""
        rich = [f"<h2>{title}</h2>"]
        classic = [f"<b>{title}</b>"]
        fields = []
        if row is not None:
            fields = [
                ("💬", "Chat", row["chat_title"] or row["chat_id"]),
                ("👤", "From", row["sender_name"] or row["sender_id"]),
                ("🕒", "Sent", fmt_date(row["date"])),
            ]
        for icon, label, value in fields:
            rich.append(f"<p><b>{icon} {label}:</b> {esc(value)}</p>")
            classic.append(f"{icon} <b>{label}:</b> {esc(value)}")
        for note in notes:
            rich.append(f"<p>{note}</p>")
            classic.append(note)
        await send_info("".join(rich), "\n".join(classic))

    async def send_copy(row) -> None:
        """The exact message: media as a normal file, text unformatted."""
        text = row["text"] or ""
        path, kind = row["media_path"], row["media_kind"]
        if path and Path(path).exists():
            try:
                no_caption = kind in ("video_note", "sticker")
                caption = text if text and not no_caption and len(text) <= 1000 else None
                await bot.send_file(
                    owner_id,
                    path,
                    caption=caption,
                    parse_mode=None,
                    voice_note=(kind == "voice"),
                    video_note=(kind == "video_note"),
                )
                if text and caption is None:
                    await send_plain(text)
                return
            except Exception:
                log.exception("sending media of %s/%s failed", row["chat_id"], row["msg_id"])
        if text:
            await send_plain(text)

    async def report_deleted(row, title: str | None = None) -> None:
        if not title:
            title = "⏳ Self-destructing media expired" if row["ttl_seconds"] else "🗑 Deleted message"
        kind = row["media_kind"]
        saved = bool(row["media_path"] and Path(row["media_path"]).exists())
        notes = []
        if kind:
            detail = "copy below" if saved else (row["media_note"] or "not saved")
            notes.append(f"📎 <i>{esc(kind)}: {esc(detail)}</i>")
        await send_card(title, row, notes=tuple(notes))
        await send_copy(row)

    # ---- storing incoming messages

    async def download(msg, chat_id: int, size: int, urgent: bool = False) -> None:
        # Self-destructing media can vanish within seconds, so it skips the queue.
        async with (asyncio.Semaphore(1) if urgent else sem):
            await _download(msg, chat_id, size)

    async def _download(msg, chat_id: int, size: int) -> None:
        global reserved_bytes
        ensure_space(size)
        reserved_bytes += size
        target = MEDIA_DIR / str(chat_id) / str(msg.id)
        result = None
        try:
            target.mkdir(parents=True, exist_ok=True)
            # trailing separator: Telethon keeps the original file name
            result = await msg.download_media(file=str(target) + os.sep)
        except Exception:
            log.exception("download failed for %s/%s", chat_id, msg.id)
            remove_media_file(str(target / "x"))
        finally:
            reserved_bytes -= size
            pending.pop((chat_id, msg.id), None)
        if result:
            db.execute(
                "UPDATE messages SET media_path = ?, media_size = ? "
                "WHERE chat_id = ? AND msg_id = ?",
                (str(result), os.path.getsize(result), chat_id, msg.id),
            )
        else:
            db.execute(
                "UPDATE messages SET media_note = 'download failed' "
                "WHERE chat_id = ? AND msg_id = ?",
                (chat_id, msg.id),
            )
        db.commit()
        if result and getattr(msg.media, "ttl_seconds", None):
            await send_ttl_copy(chat_id, msg.id)

    async def send_ttl_copy(chat_id: int, msg_id: int) -> None:
        """Send self-destructing media to the owner right after it was saved."""
        key = (chat_id, msg_id)
        # Mark it delivered first so the expiry handlers don't send it a second time.
        db.execute("UPDATE messages SET deleted = 1 WHERE chat_id = ? AND msg_id = ?", key)
        db.commit()
        row = db.execute("SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", key).fetchone()
        try:
            await report_deleted(row, "⏳ Self-destructing media")
        except Exception:
            log.exception("sending self-destructing media %s/%s failed", chat_id, msg_id)
            db.execute("UPDATE messages SET deleted = 0 WHERE chat_id = ? AND msg_id = ?", key)
            db.commit()  # the copy will be sent when it expires instead

    async def store(msg, event) -> None:
        chat_id = event.chat_id
        if chat_id == bot_me.id:
            return  # the bot's own chat with you
        try:
            sender = await msg.get_sender()
            chat = await msg.get_chat()
        except Exception:
            sender = chat = None
        kind = media_kind(msg)
        note = None
        want_download = False
        size = 0
        if kind and (msg.photo or msg.document):
            size = (msg.file.size if msg.file and msg.file.size else 0)
            if size > MEDIA_MAX_BYTES:
                note = f"{human_size(size)}, not saved (over {human_size(MEDIA_MAX_BYTES)} limit)"
            else:
                want_download = True
        elif kind:
            note = "not downloadable"
        chat_title = display_name(chat) if chat is not None else None
        ttl = getattr(msg.media, "ttl_seconds", None)  # set on self-destructing media
        db.execute(
            "INSERT OR REPLACE INTO messages (chat_id, msg_id, is_channel, sender_id, "
            "sender_name, chat_title, date, text, media_kind, media_note, created_at, "
            "ttl_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                chat_id,
                msg.id,
                int(isinstance(msg.peer_id, PeerChannel)),
                msg.sender_id,
                display_name(sender) if sender is not None else None,
                chat_title,
                msg.date.astimezone(timezone.utc).isoformat(),
                msg.raw_text or "",
                kind,
                note,
                now_iso(),
                ttl,
            ),
        )
        db.commit()
        if want_download:
            if ttl:
                log.info("self-destructing %s in %s/%s, saving it", kind, chat_id, msg.id)
            task = asyncio.create_task(download(msg, chat_id, size, urgent=bool(ttl)))
            pending[(chat_id, msg.id)] = task

    async def deliver_deleted(row) -> None:
        """Send the saved copy of a deleted/expired message, once."""
        key = (row["chat_id"], row["msg_id"])
        task = pending.get(key)
        if task:  # media still downloading: let it finish first
            try:
                await asyncio.wait_for(asyncio.shield(task), 300)
            except Exception:
                pass
        row = db.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", key
        ).fetchone()
        if row is None or row["deleted"]:
            return
        db.execute("UPDATE messages SET deleted = 1 WHERE chat_id = ? AND msg_id = ?", key)
        db.commit()
        await report_deleted(row)

    @user.on(events.NewMessage())
    async def on_new(event):
        try:
            await store(event.message, event)
        except Exception:
            log.exception("failed to store message")

    @user.on(events.MessageEdited())
    async def on_edit(event):
        try:
            msg = event.message
            chat_id = event.chat_id
            if chat_id == bot_me.id:
                return
            row = db.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", (chat_id, msg.id)
            ).fetchone()
            if row is None:
                await store(msg, event)
                return
            if row["ttl_seconds"] and not row["deleted"] and not msg.media:
                # Opened and expired: Telegram strips the media instead of deleting the message
                await deliver_deleted(row)
                return
            new_text = msg.raw_text or ""
            if new_text == row["text"]:
                return
            await send_card(
                "✏️ Edited message",
                row,
                notes=("<i>The text before the edit is the first message below, the text after it is the second.</i>",),
            )
            await send_plain(row["text"] or "(empty)")
            await send_plain(new_text or "(empty)")
            db.execute(
                "INSERT INTO edits (chat_id, msg_id, old_text, new_text, ts) VALUES (?,?,?,?,?)",
                (chat_id, msg.id, row["text"], new_text, now_iso()),
            )
            db.execute(
                "UPDATE messages SET text = ? WHERE chat_id = ? AND msg_id = ?",
                (new_text, chat_id, msg.id),
            )
            db.commit()
        except Exception:
            log.exception("failed to handle edit")

    @user.on(events.MessageDeleted())
    async def on_delete(event):
        try:
            unknown = 0
            for msg_id in event.deleted_ids:
                if event.chat_id is not None:  # channels / supergroups
                    rows = db.execute(
                        "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ? AND deleted = 0",
                        (event.chat_id, msg_id),
                    ).fetchall()
                else:  # private chats / basic groups: ids are unique per account
                    rows = db.execute(
                        "SELECT * FROM messages WHERE msg_id = ? AND is_channel = 0 AND deleted = 0",
                        (msg_id,),
                    ).fetchall()
                if not rows:
                    unknown += 1
                    continue
                for row in rows:
                    await deliver_deleted(row)
            if unknown and event.chat_id is not None:
                try:
                    title = display_name(await user.get_entity(event.chat_id))
                except Exception:
                    title = str(event.chat_id)
                await send_card(
                    "🗑 Deleted messages",
                    notes=(
                        f"<b>💬 Chat:</b> {esc(title)}",
                        f"<i>{unknown} message(s) deleted that weren't in the store, so there is no copy.</i>",
                    ),
                )
        except Exception:
            log.exception("failed to handle deletion")

    async def cleanup_loop() -> None:
        while True:
            await asyncio.sleep(6 * 3600)
            try:
                cleanup_old()
                ensure_space(0)
            except Exception:
                log.exception("cleanup failed")

    try:
        await user.catch_up()  # pick up deletions/edits that happened while offline
    except Exception:
        log.exception("catch_up failed (continuing)")

    dialogs = len(await user.get_dialogs())
    log.info("watching %d dialogs as %s, reports go to user %d via @%s", dialogs, display_name(me), owner_id, bot_me.username)
    await send_card("✅ tgwatcher started", notes=(f"Watching {dialogs} chats.",))

    await asyncio.gather(
        user.run_until_disconnected(),
        bot.run_until_disconnected(),
        cleanup_loop(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
