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
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telethon import Button, TelegramClient, errors, events, functions, utils
from telethon.extensions import html as tl_html
from telethon.tl import types as T
from telethon.tl.types import MessageMediaPoll, PeerChannel, UpdateMessagePoll, User

import export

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
WIPE_QUIET_SECONDS = 5  # deletions are collected until a chat has been quiet this long
WIPE_MIN_MESSAGES = 5  # fewer than this are always reported one by one
EXPORT_DIR = DATA / "exports"
POLL_REFRESH_SECONDS = int(os.getenv("POLL_REFRESH_SECONDS", "60"))
TZ = ZoneInfo(os.getenv("TIMEZONE", "").strip()) if os.getenv("TIMEZONE", "").strip() else None  # None = server time
POLL_WATCH_DAYS = 7  # keep re-reading a poll for this long after it was posted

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
    CREATE TABLE IF NOT EXISTS poll_events (
        chat_id INTEGER NOT NULL,
        msg_id  INTEGER NOT NULL,
        ts      TEXT NOT NULL,
        kind    TEXT NOT NULL,
        text    TEXT NOT NULL,
        state   TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_poll_events ON poll_events (chat_id, msg_id);
    CREATE TABLE IF NOT EXISTS chat_settings (
        chat_id INTEGER PRIMARY KEY,
        watched INTEGER NOT NULL
    );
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
_cols = {r["name"] for r in db.execute("PRAGMA table_info(messages)")}
for _name, _type in (
    ("poll_id", "INTEGER"), ("poll_json", "TEXT"), ("poll_closed", "INTEGER"),
    ("media_desc", "TEXT"),    # readable description of non-file media (location, contact, ...)
    ("media_native", "TEXT"),  # JSON to resend location/venue/contact as the real thing
    ("media_sig", "TEXT"),     # id of the photo/document, to notice replaced media
    ("context", "TEXT"),       # forwarded-from / reply-to lines
    ("text_html", "TEXT"),     # message text with its formatting ('' = none, NULL = unknown)
):
    if _name not in _cols:
        db.execute(f"ALTER TABLE messages ADD COLUMN {_name} {_type}")
db.execute("CREATE INDEX IF NOT EXISTS idx_poll ON messages (poll_id)")
db.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fmt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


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
    db.execute("DELETE FROM poll_events WHERE ts < ?", (cutoff,))
    db.commit()
    if rows:
        log.info("cleanup: removed %d messages older than %d days", len(rows), RETENTION_DAYS)


# ----------------------------------------------------------------- which chats report to you

# History is saved for every chat. This only controls what gets sent to you.

MENU_PAGE = 8


def is_watched(chat_id: int) -> bool:
    row = db.execute("SELECT watched FROM chat_settings WHERE chat_id = ?", (chat_id,)).fetchone()
    return True if row is None else bool(row["watched"])


def set_watched(chat_id: int, watched: bool) -> None:
    db.execute("INSERT OR REPLACE INTO chat_settings (chat_id, watched) VALUES (?, ?)", (chat_id, int(watched)))
    db.commit()


def muted_ids() -> set[int]:
    return {r["chat_id"] for r in db.execute("SELECT chat_id FROM chat_settings WHERE watched = 0")}


def menu_page(chats: list[tuple[int, str]], muted: set[int], query: str, muted_only: bool, page: int):
    """(filtered count, page actually shown, page count, [(button label, callback data)])."""
    needle = query.casefold()
    found = [
        (cid, title) for cid, title in chats
        if needle in title.casefold() and (not muted_only or cid in muted)
    ]
    pages = max(1, (len(found) + MENU_PAGE - 1) // MENU_PAGE)
    page = min(max(page, 0), pages - 1)
    buttons = [
        (f"{'🔇' if cid in muted else '✅'} {title[:50]}", f"c:{cid}:{int(cid in muted)}")
        for cid, title in found[page * MENU_PAGE : (page + 1) * MENU_PAGE]
    ]
    return len(found), page, pages, buttons


# ----------------------------------------------------------------- helpers


def display_name(ent) -> str:
    if ent is None:
        return "unknown"
    if isinstance(ent, User):
        name = " ".join(p for p in (ent.first_name, ent.last_name) if p) or "deleted account"
        return f"{name} (@{ent.username})" if ent.username else name
    return getattr(ent, "title", None) or "unknown"


def media_kind(m) -> str | None:
    if isinstance(m.media, T.MessageMediaWebPage):
        return "webpage"  # m.photo/m.document would return the preview image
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


# ----------------------------------------------------------------- polls


def _tw(x) -> str:
    return getattr(x, "text", x) or ""  # TextWithEntities or plain string


def build_snapshot(poll, results, old: dict | None) -> dict:
    """Plain-dict state of a poll. Missing parts of an update fall back to `old`."""
    old = old or {}
    if poll is not None:
        answers = [
            {
                "id": a.option.hex(),
                "text": _tw(a.text),
                "by": utils.get_peer_id(a.added_by) if getattr(a, "added_by", None) else None,
            }
            for a in poll.answers
        ]
        question = _tw(poll.question)
        closed, public = bool(poll.closed), bool(poll.public_voters)
        multiple, quiz = bool(poll.multiple_choice), bool(poll.quiz)
    else:
        answers = old.get("answers", [])
        question = old.get("question", "")
        closed, public = old.get("closed", False), old.get("public", False)
        multiple, quiz = old.get("multiple", False), old.get("quiz", False)
    votes, voters, total = old.get("votes", {}), old.get("voters", {}), old.get("total", 0)
    if results is not None and results.results:  # no result rows = hidden, keep what we know
        votes, voters = {}, {}
        for r in results.results:
            votes[r.option.hex()] = r.voters or 0
            voters[r.option.hex()] = [utils.get_peer_id(v) for v in (r.recent_voters or [])]
        total = results.total_voters or 0
    return {
        "question": question, "answers": answers, "votes": votes, "voters": voters,
        "total": total, "closed": closed, "public": public, "multiple": multiple, "quiz": quiz,
    }


def poll_text(snap: dict) -> str:
    kind = "Quiz" if snap["quiz"] else "Poll"
    lines = [f"📊 {kind}: {snap['question']}"]
    for a in snap["answers"]:
        lines.append(f"• {a['text']} — {snap['votes'].get(a['id'], 0)}")
    lines.append(f"Total voters: {snap['total']}" + (" (closed)" if snap["closed"] else ""))
    return "\n".join(lines)


def diff_snapshots(old: dict, new: dict) -> list[dict]:
    """What changed between two snapshots, as events (user ids are resolved later)."""
    ev = []
    if old["question"] != new["question"]:
        ev.append({"t": "question", "old": old["question"], "new": new["question"]})
    if new["closed"] != old["closed"]:
        ev.append({"t": "closed" if new["closed"] else "reopened"})
    o_ans = {a["id"]: a for a in old["answers"]}
    n_ans = {a["id"]: a for a in new["answers"]}
    for i, a in n_ans.items():
        if i not in o_ans:
            ev.append({"t": "added", "text": a["text"], "by": a.get("by")})
        elif o_ans[i]["text"] != a["text"]:
            ev.append({"t": "renamed", "old": o_ans[i]["text"], "new": a["text"]})
    for i, a in o_ans.items():
        if i not in n_ans:
            ev.append({"t": "removed", "text": a["text"]})
    texts = {**{i: a["text"] for i, a in o_ans.items()}, **{i: a["text"] for i, a in n_ans.items()}}

    # who voted for what (public polls list recent voters per option)
    def choices(snap):
        out = {}
        for opt, uids in snap["voters"].items():
            for uid in uids:
                out.setdefault(uid, set()).add(opt)
        return out

    o_ch, n_ch = choices(old), choices(new)
    named = False
    for uid in sorted(set(o_ch) | set(n_ch)):
        before, after = o_ch.get(uid, set()), n_ch.get(uid, set())
        if before == after:
            continue
        named = True
        names = lambda ids: [texts.get(i, "?") for i in sorted(ids)]
        if not before:
            ev.append({"t": "voted", "uid": uid, "opts": names(after)})
        elif not after:
            ev.append({"t": "retracted", "uid": uid, "opts": names(before)})
        else:
            ev.append({"t": "revoted", "uid": uid, "old": names(before), "new": names(after)})
    # anonymous polls (or voters we can't see): work from the counts
    if not named:
        delta = {i: new["votes"].get(i, 0) - old["votes"].get(i, 0) for i in texts}
        up = [i for i, d in delta.items() if d > 0]
        down = [i for i, d in delta.items() if d < 0]
        if up and down and new["total"] == old["total"]:
            ev.append({"t": "anon_revote", "old": [texts[i] for i in down], "new": [texts[i] for i in up]})
        elif new["total"] > old["total"]:
            ev.append({"t": "anon_vote", "n": new["total"] - old["total"], "opts": [texts[i] for i in up]})
        elif new["total"] < old["total"]:
            ev.append({"t": "anon_retract", "n": old["total"] - new["total"], "opts": [texts[i] for i in down]})
    return ev


def media_sig(media) -> str | None:
    if isinstance(media, T.MessageMediaPhoto) and getattr(media.photo, "id", None):
        return f"photo:{media.photo.id}"
    if isinstance(media, T.MessageMediaDocument) and getattr(media.document, "id", None):
        return f"doc:{media.document.id}"
    return None


def describe_media(media) -> tuple[str | None, dict | None, bool]:
    """For media that is not a file: (readable description, data to resend it natively, is_live)."""
    if isinstance(media, (T.MessageMediaGeo, T.MessageMediaGeoLive)):
        live = isinstance(media, T.MessageMediaGeoLive)
        g = media.geo
        if not isinstance(g, T.GeoPoint):
            return "📍 Location (not available)", None, live
        link = f"https://maps.google.com/?q={g.lat},{g.long}"
        label = "Live location" if live else "Location"
        return f"📍 {label}: {g.lat:.6f}, {g.long:.6f}\n{link}", {"t": "geo", "lat": g.lat, "long": g.long}, live
    if isinstance(media, T.MessageMediaVenue):
        g = media.geo
        ok = isinstance(g, T.GeoPoint)
        lat, lng = (g.lat, g.long) if ok else (0, 0)
        desc = f"📍 Venue: {media.title}\n{media.address}" + (f"\nhttps://maps.google.com/?q={lat},{lng}" if ok else "")
        native = {
            "t": "venue", "lat": lat, "long": lng, "title": media.title, "address": media.address,
            "provider": media.provider, "venue_id": media.venue_id, "venue_type": media.venue_type,
        } if ok else None
        return desc, native, False
    if isinstance(media, T.MessageMediaContact):
        name = " ".join(x for x in (media.first_name, media.last_name) if x)
        desc = f"👤 Contact: {name}\n📞 {media.phone_number}" + (f"\nTelegram user id: {media.user_id}" if media.user_id else "")
        native = {"t": "contact", "phone": media.phone_number, "first": media.first_name,
                  "last": media.last_name or "", "vcard": media.vcard or ""}
        return desc, native, False
    if isinstance(media, T.MessageMediaDice):
        return f"🎲 Dice {media.emoticon}: rolled {media.value}", None, False
    if isinstance(media, T.MessageMediaGame):
        return f"🎮 Game: {media.game.title} ({media.game.short_name})", None, False
    if isinstance(media, T.MessageMediaInvoice):
        amount = f"{media.total_amount} ⭐" if media.currency == "XTR" else f"{media.total_amount / 100:.2f} {media.currency}"
        return f"🧾 Invoice: {media.title}\n{media.description}\nTotal: {amount}", None, False
    if isinstance(media, T.MessageMediaGiveaway):
        prize = media.prize_description or (f"{media.months} months of Premium" if media.months else f"{media.stars} ⭐" if media.stars else "prize")
        until = media.until_date.astimezone().strftime("%Y-%m-%d %H:%M") if media.until_date else "?"
        return f"🎁 Giveaway: {media.quantity} × {prize}\nEnds: {until}\nChannels: {', '.join(map(str, media.channels))}", None, False
    if isinstance(media, T.MessageMediaGiveawayResults):
        prize = media.prize_description or (f"{media.months} months of Premium" if media.months else f"{media.stars} ⭐" if media.stars else "prize")
        return f"🎁 Giveaway results: {media.winners_count} winner(s), {prize}", None, False
    if isinstance(media, T.MessageMediaPaidMedia):
        return f"💰 Paid media ({media.stars_amount} ⭐), not downloadable", None, False
    if isinstance(media, T.MessageMediaStory):
        story = media.story
        cap = f"\n{story.caption}" if isinstance(story, T.StoryItem) and story.caption else ""
        return f"📖 Story #{media.id} from {utils.get_peer_id(media.peer)}{cap}", None, False
    if isinstance(media, T.MessageMediaToDo):
        done = {c.id for c in (media.completions or [])}
        lines = [f"☑️ To-do list: {_tw(media.todo.title)}"]
        lines += [f"{'✅' if i.id in done else '⬜'} {_tw(i.title)}" for i in media.todo.list]
        return "\n".join(lines), None, False
    if isinstance(media, T.MessageMediaWebPage):
        wp = media.webpage
        if not isinstance(wp, T.WebPage):
            return None, None, False
        head = " — ".join(x for x in (getattr(wp, "site_name", None), wp.title) if x)
        lines = [f"🔗 {head}" if head else "🔗 Link preview"]
        if wp.description:
            lines.append(wp.description[:300])
        lines.append(wp.url)
        return "\n".join(lines), None, False
    if isinstance(media, T.MessageMediaUnsupported):
        return "❔ Message type not supported by this client", None, False
    if media is not None and not isinstance(
        media, (T.MessageMediaPhoto, T.MessageMediaDocument, T.MessageMediaPoll, T.MessageMediaEmpty)
    ):
        return f"📎 {type(media).__name__.replace('MessageMedia', '')}", None, False
    return None, None, False


def native_media(info: dict):
    """Input media that makes the bot send the location/venue/contact as the real thing."""
    t = info["t"]
    if t == "geo":
        return T.InputMediaGeoPoint(T.InputGeoPoint(info["lat"], info["long"]))
    if t == "venue":
        return T.InputMediaVenue(
            T.InputGeoPoint(info["lat"], info["long"]), info["title"], info["address"],
            info["provider"] or "", info["venue_id"] or "", info["venue_type"] or "",
        )
    return T.InputMediaContact(info["phone"], info["first"], info["last"], info["vcard"])


def html_of(text: str, entities) -> str:
    """Message text as Telegram HTML; empty string when it has no formatting."""
    return tl_html.unparse(text, entities) if entities else ""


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

    def _bot_api(method: str, payload: dict) -> None:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None

    # ---- controlling it from the bot

    chat_cache: list[tuple[int, str]] = []
    chat_cache_at = 0.0
    menus: dict[int, tuple[str, bool, int]] = {}  # menu message id -> (query, muted only, page)

    async def chat_list() -> list[tuple[int, str]]:
        """All your chats, most recent first. Muted chats you have left are listed last."""
        nonlocal chat_cache, chat_cache_at
        now = asyncio.get_running_loop().time()
        if not chat_cache or now - chat_cache_at > 60:
            chat_cache = [
                (d.id, "Saved Messages" if d.id == me.id else display_name(d.entity))
                for d in await user.get_dialogs()
                if d.id != bot_me.id
            ]
            chat_cache_at = now
        known = {cid for cid, _ in chat_cache}
        gone = []
        for cid in muted_ids() - known:
            r = db.execute(
                "SELECT chat_title FROM messages WHERE chat_id = ? AND chat_title IS NOT NULL LIMIT 1", (cid,)
            ).fetchone()
            gone.append((cid, r["chat_title"] if r else str(cid)))
        return chat_cache + gone

    async def build_menu(query: str, muted_only: bool, page: int):
        count, page, pages, items = menu_page(await chat_list(), muted_ids(), query, muted_only, page)
        title = "Muted chats" if muted_only else "Chats"
        if query:
            title += f" matching “{esc(query)}”"
        text = (
            f"<b>{title}</b> ({count})\n"
            "✅ sends you reports, 🔇 is muted. Tap to switch. History is saved either way."
        )
        rows = [[Button.inline(label, data.encode())] for label, data in items]
        if pages > 1:
            rows.append([
                Button.inline("◀", f"p:{page - 1}".encode()),
                Button.inline(f"{page + 1}/{pages}", b"noop"),
                Button.inline("▶", f"p:{page + 1}".encode()),
            ])
        return text, rows or None, page

    @bot.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def on_bot_message(event):
        # Any message from the owner also lets the bot cache the owner's access hash.
        if event.sender_id != owner_id:
            return
        parts = (event.raw_text or "").split(maxsplit=1)
        cmd = parts[0].split("@")[0] if parts else ""
        if cmd == "/start":
            await event.respond(
                "tgwatcher is watching your chats.\n"
                "/chats: choose which chats send you reports (/chats name to search)\n"
                "/muted: the chats you have muted"
            )
        elif cmd in ("/chats", "/muted"):
            query = parts[1].strip()[:50] if len(parts) > 1 else ""
            muted_only = cmd == "/muted"
            text, rows, page = await build_menu(query, muted_only, 0)
            sent = await event.respond(text, buttons=rows)
            menus[sent.id] = (query, muted_only, page)

    @bot.on(events.CallbackQuery())
    async def on_button(event):
        if event.sender_id != owner_id:
            await event.answer()
            return
        try:
            kind, _, rest = event.data.decode().partition(":")
            if kind in ("m", "u"):  # mute / unmute button under a report
                chat_id, watched = int(rest), kind == "u"
                set_watched(chat_id, watched)
                await event.answer("Unmuted" if watched else "Muted. You won't get reports from this chat.")
                await asyncio.to_thread(
                    _bot_api, "editMessageReplyMarkup",
                    {"chat_id": owner_id, "message_id": event.message_id, "reply_markup": mute_markup(chat_id)},
                )
                return
            state = menus.get(event.message_id)
            if state is None:  # menu from before a restart, or the no-op page counter
                await event.answer("Send /chats again" if kind != "noop" else None)
                return
            query, muted_only, page = state
            if kind == "c":
                chat_id, watched = rest.rsplit(":", 1)
                set_watched(int(chat_id), watched == "1")
            elif kind == "p":
                page = int(rest)
            text, rows, page = await build_menu(query, muted_only, page)
            menus[event.message_id] = (query, muted_only, page)
            await event.answer()
            try:
                await event.edit(text, buttons=rows)
            except errors.MessageNotModifiedError:
                pass  # e.g. ▶ on the last page
        except Exception:
            log.exception("failed to handle a button")

    def mute_markup(chat_id: int) -> dict:
        label, kind = ("🔇 Mute this chat", "m") if is_watched(chat_id) else ("🔔 Unmute", "u")
        return {"inline_keyboard": [[{"text": label, "callback_data": f"{kind}:{chat_id}"}]]}

    try:
        await bot(functions.bots.SetBotCommandsRequest(
            scope=T.BotCommandScopeDefault(),
            lang_code="",
            commands=[
                T.BotCommand("chats", "Choose which chats send you reports"),
                T.BotCommand("muted", "Show muted chats"),
            ],
        ))
    except Exception:
        log.exception("could not register bot commands")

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
    for leftover in EXPORT_DIR.glob("*.zip"):  # from a run that was interrupted
        leftover.unlink()

    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
    pending: dict[tuple[int, int], asyncio.Task] = {}  # media downloads in flight
    naming: dict[tuple[int, int], asyncio.Task] = {}  # rows still waiting for names

    async def settle(task: asyncio.Task | None, timeout: float) -> None:
        """Let background work on a message finish before reporting it."""
        if task:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except Exception:
                pass

    # ---- sending reports

    async def send_info(rich_html: str, fallback_html: str, chat_id: int | None = None) -> None:
        """Info card as a rich message (real <h2> headings); classic HTML if that fails."""
        payload = {"chat_id": owner_id, "rich_message": {"html": rich_html}}
        buttons = None
        if chat_id is not None:
            payload["reply_markup"] = mute_markup(chat_id)
            b = payload["reply_markup"]["inline_keyboard"][0][0]
            buttons = [Button.inline(b["text"], b["callback_data"].encode())]
        try:
            await asyncio.to_thread(_bot_api, "sendRichMessage", payload)
        except Exception as e:
            log.warning("rich message failed (%s), using classic formatting", e)
            await bot.send_message(owner_id, fallback_html, link_preview=False, buttons=buttons)

    async def send_plain(text: str) -> None:
        for part in chunks(text):
            await bot.send_message(owner_id, part, parse_mode=None, link_preview=False)

    async def send_card(title: str, row=None, notes: tuple[str, ...] = (), chat_id: int | None = None) -> None:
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
        if row is not None:
            chat_id = row["chat_id"]
        await send_info("".join(rich), "\n".join(classic), chat_id)

    async def send_formatted(text: str, formatted: str | None) -> None:
        """The message text with its original formatting; plain if that can't be sent."""
        if not text:
            return
        if formatted and len(text) <= 3500:
            try:
                await bot.send_message(owner_id, formatted, parse_mode="html", link_preview=False)
                return
            except Exception as e:
                log.warning("formatted copy failed (%s), sending plain text", e)
        await send_plain(text)

    async def send_copy(row) -> None:
        """The exact message: media as a normal file, text with its formatting."""
        text = row["text"] or ""
        formatted = row["text_html"] or None
        path, kind = row["media_path"], row["media_kind"]
        if path and Path(path).exists():
            try:
                no_caption = kind in ("video_note", "sticker")
                fits = bool(text) and not no_caption and len(text) <= 1000
                kw = dict(voice_note=(kind == "voice"), video_note=(kind == "video_note"))
                sent = False
                if fits and formatted:
                    try:
                        await bot.send_file(owner_id, path, caption=formatted, parse_mode="html", **kw)
                        sent = True
                    except Exception as e:
                        log.warning("formatted caption failed (%s), using plain caption", e)
                if not sent:
                    await bot.send_file(owner_id, path, caption=text if fits else None, parse_mode=None, **kw)
                if text and not fits:
                    await send_formatted(text, formatted)
                return
            except Exception:
                log.exception("sending media of %s/%s failed", row["chat_id"], row["msg_id"])
        if row["media_native"]:
            try:
                await bot.send_file(owner_id, native_media(json.loads(row["media_native"])))
            except Exception:
                log.exception("sending %s natively failed, sending its description", kind)
                await send_plain(row["media_desc"] or "")
        elif row["media_desc"] and kind != "webpage":
            await send_plain(row["media_desc"])
        await send_formatted(text, formatted)

    async def report_deleted(row, title: str | None = None) -> None:
        if not title:
            title = "⏳ Self-destructing media expired" if row["ttl_seconds"] else "🗑 Deleted message"
        kind = row["media_kind"]
        saved = bool(row["media_path"] and Path(row["media_path"]).exists())
        notes = [esc(line) for line in (row["context"] or "").split("\n") if line]
        if kind and kind != "poll":
            if row["media_desc"] and kind == "webpage":
                notes += [f"<i>{esc(line)}</i>" for line in row["media_desc"].split("\n")]
            elif row["media_desc"]:
                notes.append(f"📎 <i>{esc(kind)}</i>")
            else:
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
        await settle(naming.get(key), 30)
        if not is_watched(chat_id):
            return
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

    async def build_context(msg, chat_id: int) -> str:
        lines = []
        if msg.fwd_from:
            name = None
            try:
                fwd = msg.forward
                ent = await fwd.get_chat() or await fwd.get_sender()
                name = display_name(ent) if ent else None
            except Exception:
                pass
            lines.append(f"↪️ Forwarded from {name or msg.fwd_from.from_name or 'unknown'}")
        rid = getattr(msg.reply_to, "reply_to_msg_id", None) if msg.reply_to else None
        if rid:
            r = db.execute(
                "SELECT text, media_kind FROM messages WHERE chat_id = ? AND msg_id = ?", (chat_id, rid)
            ).fetchone()
            snippet = (r["text"] or f"[{r['media_kind']}]").replace("\n", " ")[:80] if r else ""
            lines.append(f"💬 In reply to: “{snippet}”" if snippet else f"💬 In reply to message #{rid}")
        return "\n".join(lines)

    async def store(msg, event) -> None:
        chat_id = event.chat_id
        if chat_id == bot_me.id:
            return  # the bot's own chat with you
        # Nothing may be awaited before the row is written: a deletion can arrive
        # within a fraction of a second and has to find it.
        sender, chat = msg.sender, msg.chat  # whatever Telethon already has cached
        kind = media_kind(msg)
        note = None
        want_download = False
        size = 0
        desc, native, _live = describe_media(msg.media)
        if kind and isinstance(msg.media, (T.MessageMediaPhoto, T.MessageMediaDocument)):
            size = (msg.file.size if msg.file and msg.file.size else 0)
            if size > MEDIA_MAX_BYTES:
                note = f"{human_size(size)}, not saved (over {human_size(MEDIA_MAX_BYTES)} limit)"
            else:
                want_download = True
        elif kind == "poll":
            pass
        elif kind and not desc:
            note = "not downloadable"
        poll_media = msg.media if isinstance(msg.media, MessageMediaPoll) else None
        snap = build_snapshot(poll_media.poll, poll_media.results, None) if poll_media else None
        chat_title = display_name(chat) if chat is not None else None
        ttl = getattr(msg.media, "ttl_seconds", None)  # set on self-destructing media
        db.execute(
            "INSERT OR REPLACE INTO messages (chat_id, msg_id, is_channel, sender_id, "
            "sender_name, chat_title, date, text, media_kind, media_note, created_at, "
            "ttl_seconds, poll_id, poll_json, poll_closed, media_desc, media_native, media_sig, "
            "context, text_html) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                chat_id,
                msg.id,
                int(isinstance(msg.peer_id, PeerChannel)),
                msg.sender_id,
                display_name(sender) if sender is not None else None,
                chat_title,
                msg.date.astimezone(timezone.utc).isoformat(),
                poll_text(snap) if snap else (msg.raw_text or ""),
                kind,
                note,
                now_iso(),
                ttl,
                poll_media.poll.id if poll_media else None,
                json.dumps(snap) if snap else None,
                int(snap["closed"]) if snap else None,
                desc,
                json.dumps(native) if native else None,
                media_sig(msg.media),
                "",  # context: filled in by fill_details()
                "" if snap else html_of(msg.raw_text or "", msg.entities),
            ),
        )
        db.commit()
        key = (chat_id, msg.id)
        # Both tasks are registered before anything yields, so other handlers can wait for them.
        details = naming[key] = asyncio.create_task(fill_details(msg, chat_id))
        if want_download:
            if ttl:
                log.info("self-destructing %s in %s/%s, saving it", kind, chat_id, msg.id)
            task = asyncio.create_task(download(msg, chat_id, size, urgent=bool(ttl)))
            pending[key] = task
        await details

    async def fill_details(msg, chat_id: int) -> None:
        """The slower lookups: sender and chat names, forward and reply context."""
        key = (chat_id, msg.id)
        try:
            try:
                sender = await msg.get_sender()
                chat = await msg.get_chat()
            except Exception:
                sender = chat = None
            db.execute(
                "UPDATE messages SET sender_name = COALESCE(?, sender_name), "
                "chat_title = COALESCE(?, chat_title), context = ? WHERE chat_id = ? AND msg_id = ?",
                (
                    display_name(sender) if sender is not None else None,
                    display_name(chat) if chat is not None else None,
                    await build_context(msg, chat_id),
                    *key,
                ),
            )
            db.commit()
        except Exception:
            log.exception("could not fill in details of %s/%s", *key)
        finally:
            naming.pop(key, None)

    async def deliver_deleted(row) -> None:
        """Send the saved copy of a deleted/expired message, once."""
        key = (row["chat_id"], row["msg_id"])
        await settle(naming.get(key), 30)
        await settle(pending.get(key), 300)  # media still downloading: let it finish first
        row = db.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", key
        ).fetchone()
        if row is None or row["deleted"]:
            return
        db.execute("UPDATE messages SET deleted = 1 WHERE chat_id = ? AND msg_id = ?", key)
        db.commit()
        if not is_watched(key[0]):
            return  # muted: recorded as deleted, nothing sent
        for attempt in range(3):
            try:
                await report_deleted(row)
                return
            except Exception:
                log.exception("report for %s/%s failed (attempt %d/3)", key[0], key[1], attempt + 1)
                await asyncio.sleep(2 * (attempt + 1))
        # give up for now, but don't pretend it was delivered
        db.execute("UPDATE messages SET deleted = 0 WHERE chat_id = ? AND msg_id = ?", key)
        db.commit()

    # ---- collecting deletions, so a deleted chat becomes one archive

    doomed: dict[int, set[int]] = {}  # chat id -> deleted message ids not yet reported
    quiet_at: dict[int, float] = {}
    flushers: dict[int, asyncio.Task] = {}

    def queue_deleted(chat_id: int, msg_id: int) -> None:
        doomed.setdefault(chat_id, set()).add(msg_id)
        quiet_at[chat_id] = asyncio.get_running_loop().time() + WIPE_QUIET_SECONDS
        if chat_id not in flushers:
            flushers[chat_id] = asyncio.create_task(flush_deleted(chat_id))

    async def flush_deleted(chat_id: int) -> None:
        loop = asyncio.get_running_loop()
        while (wait := quiet_at[chat_id] - loop.time()) > 0:
            await asyncio.sleep(wait)
        ids = sorted(doomed.pop(chat_id))
        del quiet_at[chat_id], flushers[chat_id]  # later deletions start a new round
        try:
            if len(ids) >= WIPE_MIN_MESSAGES and is_watched(chat_id) and await chat_is_gone(chat_id):
                await report_wipe(chat_id)
                return
        except Exception:
            log.exception("failed to send the copy of chat %s", chat_id)
            return
        for msg_id in ids:
            try:
                row = db.execute(
                    "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id)
                ).fetchone()
                if row:
                    await deliver_deleted(row)
            except Exception:
                log.exception("failed to report deleted message %s", msg_id)

    async def chat_is_gone(chat_id: int) -> bool:
        """True when nothing but service messages is left in the chat."""
        try:
            left = await user.get_messages(chat_id, limit=5)
        except (ValueError, errors.ChannelPrivateError, errors.ChatIdInvalidError, errors.PeerIdInvalidError):
            return True
        except Exception:
            log.exception("could not check whether chat %s still has messages", chat_id)
            return False
        return all(getattr(m, "action", None) is not None for m in left)

    async def report_wipe(chat_id: int) -> None:
        """Send one archive of the whole chat instead of a report per message."""
        for key in [k for k in (*naming, *pending) if k[0] == chat_id]:
            await settle(naming.get(key), 30)
            await settle(pending.get(key), 300)
        wiped = {
            r["msg_id"] for r in
            db.execute("SELECT msg_id FROM messages WHERE chat_id = ? AND deleted = 0", (chat_id,))
        }
        if not wiped:
            return  # already sent

        def mark(deleted: int) -> None:
            db.executemany(
                "UPDATE messages SET deleted = ? WHERE chat_id = ? AND msg_id = ?",
                [(deleted, chat_id, m) for m in wiped],
            )
            db.commit()

        mark(1)  # the chat is empty: later batches of ids must not report anything again
        files: list[Path] = []
        try:
            chat = export.collect(db, chat_id, wiped, me.id, TZ)
            files = await asyncio.to_thread(export.write_zips, chat, EXPORT_DIR)
            todo = list(files)
            card_sent = False
            for attempt in range(3):
                try:
                    if not card_sent:
                        await send_card(
                            "🗑 Chat deleted",
                            notes=(
                                f"<b>💬 Chat:</b> {esc(chat['title'])}",
                                f"<i>{chat['count']} saved messages. Unzip and open index.html or chat.md.</i>",
                            ),
                            chat_id=chat_id,
                        )
                        card_sent = True
                    while todo:
                        await bot.send_file(owner_id, todo[0], force_document=True)
                        todo.pop(0)
                    return
                except Exception:
                    log.exception("sending chat %s failed (attempt %d/3)", chat_id, attempt + 1)
                    await asyncio.sleep(2 * (attempt + 1))
            mark(0)  # not delivered
        except Exception:
            mark(0)
            raise
        finally:
            for f in files:
                f.unlink(missing_ok=True)

    @user.on(events.NewMessage())
    async def on_new(event):
        try:
            if db.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ?", (event.chat_id, event.message.id)
            ).fetchone():
                return  # replayed update (e.g. after catch_up): keep what we already have
            await store(event.message, event)
        except Exception:
            log.exception("failed to store message")

    async def handle_media_edit(row, msg, event) -> None:
        """Report media that was swapped in an edit; quietly track previews and live locations."""
        desc, native, live = describe_media(msg.media)
        sig = media_sig(msg.media)
        kind = media_kind(msg)
        key = (row["chat_id"], row["msg_id"])
        if sig:
            changed = bool(row["media_sig"]) and sig != row["media_sig"]
        else:
            changed = row["media_desc"] is not None and desc is not None and desc != row["media_desc"]
        if kind == "webpage" or live or not changed:
            if desc != row["media_desc"] or kind != row["media_kind"]:
                # link previews load after sending and live locations move: just keep the latest
                if not sig and kind in ("webpage", None, row["media_kind"]):
                    db.execute(
                        "UPDATE messages SET media_desc = ?, media_native = ?, media_kind = ? "
                        "WHERE chat_id = ? AND msg_id = ?",
                        (desc, json.dumps(native) if native else None, kind, *key),
                    )
                    db.commit()
            return
        if is_watched(row["chat_id"]):
            await send_card(
                "🖼 Media changed in an edit",
                row,
                notes=("<i>The old content is the first message below. The new content is saved and will be sent if the message is deleted.</i>",),
            )
            await send_copy(row)
        remove_media_file(row["media_path"])
        await store(msg, event)

    @user.on(events.MessageEdited())
    async def on_edit(event):
        try:
            msg = event.message
            chat_id = event.chat_id
            if chat_id == bot_me.id:
                return
            await settle(naming.get((chat_id, msg.id)), 30)
            row = db.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", (chat_id, msg.id)
            ).fetchone()
            if row is None:
                await store(msg, event)
                return
            if isinstance(msg.media, MessageMediaPoll):
                await apply_poll_update(row, msg.media.poll, msg.media.results)
                return
            if row["ttl_seconds"] and not row["deleted"] and not msg.media:
                # Opened and expired: Telegram strips the media instead of deleting the message
                await deliver_deleted(row)
                return
            new_text = msg.raw_text or ""
            new_html = html_of(new_text, msg.entities)
            old_html = row["text_html"]  # NULL on rows saved before formatting was kept
            if new_text != row["text"] or (old_html is not None and new_html != old_html):
                if is_watched(chat_id):
                    await send_card(
                        "✏️ Edited message",
                        row,
                        notes=("<i>The text before the edit is the first message below, the text after it is the second.</i>",),
                    )
                    await send_formatted(row["text"] or "(empty)", old_html or None)
                    await send_formatted(new_text or "(empty)", new_html or None)
                db.execute(
                    "INSERT INTO edits (chat_id, msg_id, old_text, new_text, ts) VALUES (?,?,?,?,?)",
                    (chat_id, msg.id, row["text"], new_text, now_iso()),
                )
                db.execute(
                    "UPDATE messages SET text = ?, text_html = ? WHERE chat_id = ? AND msg_id = ?",
                    (new_text, new_html, chat_id, msg.id),
                )
                db.commit()
            if not row["deleted"]:
                await handle_media_edit(row, msg, event)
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
                    seen = db.execute(
                        "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ?", (event.chat_id, msg_id)
                    ).fetchone() if event.chat_id is not None else None
                    if not seen:  # reported before (or sent to you already): not "unknown"
                        unknown += 1
                    continue
                for row in rows:
                    queue_deleted(row["chat_id"], row["msg_id"])
            if unknown and event.chat_id is not None and is_watched(event.chat_id):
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
                    chat_id=event.chat_id,
                )
        except Exception:
            log.exception("failed to handle deletion")

    async def uname(uid) -> str:
        if not uid:
            return "someone"
        try:
            return display_name(await user.get_entity(uid))
        except Exception:
            return str(uid)

    async def apply_poll_update(row, poll, results) -> None:
        if not row["poll_json"]:
            return
        old = json.loads(row["poll_json"])
        new = build_snapshot(poll, results, old)
        if new == old:
            return
        # write first (no await in between) so concurrent updates can't report twice
        db.execute(
            "UPDATE messages SET poll_json = ?, text = ?, poll_closed = ? WHERE chat_id = ? AND msg_id = ?",
            (json.dumps(new), poll_text(new), int(new["closed"]), row["chat_id"], row["msg_id"]),
        )
        db.commit()
        events_ = diff_snapshots(old, new)
        if not events_:
            return
        # Poll changes are only logged (table poll_events, see show_polls.py), never sent to you.
        # The only poll notification is the one for a deleted poll.
        q = lambda v: f"“{v}”"
        ts, state = now_iso(), poll_text(new)
        for e in events_:
            t = e["t"]
            if t == "question":
                line = f"Question changed: {q(e['old'])} → {q(e['new'])}"
            elif t == "closed":
                line = "Poll was closed"
            elif t == "reopened":
                line = "Poll was reopened"
            elif t == "added":
                by = f" by {await uname(e['by'])}" if e["by"] else ""
                line = f"Option added{by}: {q(e['text'])}"
            elif t == "removed":
                line = f"Option removed: {q(e['text'])}"
            elif t == "renamed":
                line = f"Option renamed: {q(e['old'])} → {q(e['new'])}"
            elif t == "voted":
                line = f"{await uname(e['uid'])} voted: {', '.join(map(q, e['opts']))}"
            elif t == "retracted":
                line = f"{await uname(e['uid'])} retracted their vote ({', '.join(map(q, e['opts']))})"
            elif t == "revoted":
                line = f"{await uname(e['uid'])} changed their vote: {', '.join(map(q, e['old']))} → {', '.join(map(q, e['new']))}"
            elif t == "anon_revote":
                line = f"Someone changed their vote: {', '.join(map(q, e['old']))} → {', '.join(map(q, e['new']))}"
            elif t == "anon_vote":
                line = f"{e['n']} new vote(s)" + (f": {', '.join(map(q, e['opts']))}" if e["opts"] else "")
            elif t == "anon_retract":
                line = f"{e['n']} vote(s) retracted" + (f" from {', '.join(map(q, e['opts']))}" if e["opts"] else "")
            else:
                line = t
            db.execute(
                "INSERT INTO poll_events (chat_id, msg_id, ts, kind, text, state) VALUES (?,?,?,?,?,?)",
                (row["chat_id"], row["msg_id"], ts, t, line, state),
            )
        db.commit()

    @user.on(events.Raw(UpdateMessagePoll))
    async def on_poll_update(update):
        try:
            row = db.execute(
                "SELECT * FROM messages WHERE poll_id = ? AND deleted = 0", (update.poll_id,)
            ).fetchone()
            if row:
                await apply_poll_update(row, update.poll, update.results)
        except Exception:
            log.exception("failed to handle poll update")

    async def poll_refresh_loop() -> None:
        """Telegram doesn't push every poll change, so re-read open polls regularly."""
        while True:
            await asyncio.sleep(POLL_REFRESH_SECONDS)
            try:
                since = (datetime.now(timezone.utc) - timedelta(days=POLL_WATCH_DAYS)).isoformat()
                rows = db.execute(
                    "SELECT chat_id, msg_id FROM messages WHERE poll_id IS NOT NULL "
                    "AND deleted = 0 AND poll_closed = 0 AND created_at > ?",
                    (since,),
                ).fetchall()
                by_chat: dict[int, list[int]] = {}
                for r in rows:
                    by_chat.setdefault(r["chat_id"], []).append(r["msg_id"])
                for chat_id, ids in by_chat.items():
                    try:
                        msgs = await user.get_messages(chat_id, ids=ids)
                    except Exception as e:
                        log.debug("poll refresh: chat %s: %s", chat_id, e)
                        continue
                    for m in msgs:
                        if m is None or not isinstance(m.media, MessageMediaPoll):
                            continue  # deleted: the deletion handler reports it
                        row = db.execute(
                            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ? AND deleted = 0",
                            (chat_id, m.id),
                        ).fetchone()
                        if row:
                            await apply_poll_update(row, m.media.poll, m.media.results)
            except Exception:
                log.exception("poll refresh failed")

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

    try:
        await asyncio.gather(
            user.run_until_disconnected(),
            bot.run_until_disconnected(),
            cleanup_loop(),
            poll_refresh_loop(),
        )
    except Exception as e:
        log.exception("tgwatcher stopped")
        try:  # best effort: you would otherwise never notice it stopped watching
            await send_card("⚠️ tgwatcher stopped", notes=(f"<i>{esc(type(e).__name__)}: {esc(e)}</i>",))
        except Exception:
            pass
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
