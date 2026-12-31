"""Turn one chat's stored messages into a zip with index.html, chat.md and media/.

Used when a whole chat is deleted. Standard library only. `collect()` reads the
database, `write_zips()` only touches files, so it can run in a worker thread.
"""
import html
import re
import zipfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

PART_LIMIT = int(1.9 * 1024**3)  # Telegram takes files up to 2 GB
SAFE_SCHEMES = ("http://", "https://", "tg://", "mailto:")
URL = re.compile(r"(https?://[^\s<>]+)")

CSS = """
body{margin:0;background:#e7ebf0;font:15px/1.4 system-ui,sans-serif;color:#111}
main{max-width:720px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:8px 0}h2{font-size:13px;text-align:center;color:#5b6b7c;margin:20px 0 8px}
.m{background:#fff;border-radius:12px;padding:8px 12px;margin:6px 48px 6px 0;width:fit-content;max-width:85%}
.m.me{background:#e2fdc8;margin-left:auto;margin-right:0}
.who{font-weight:600;color:#3174c7;font-size:13px}.who span{font-weight:400;color:#8a97a5}
.t{white-space:pre-wrap;overflow-wrap:anywhere}
.q,blockquote{border-left:3px solid #6aa3e0;padding-left:8px;margin:4px 0;color:#52606d;white-space:pre-wrap}
.old{color:#8a97a5;font-size:13px;white-space:pre-wrap;overflow-wrap:anywhere}
img,video{max-width:100%;max-height:420px;border-radius:8px;display:block}audio{display:block;width:260px;max-width:100%}
pre{background:#f1f3f5;padding:8px;border-radius:6px;white-space:pre-wrap}
.spoiler{background:#888;color:transparent;border-radius:3px}.spoiler:hover{color:inherit;background:#ddd}
"""


# ------------------------------------------------------------- formatting


def md_escape(text: str) -> str:
    """Plain text as Markdown that shows exactly what was typed. URLs stay clickable."""
    parts = URL.split(text)
    for i in range(0, len(parts), 2):  # the odd ones are URLs
        parts[i] = re.sub(r"([\\`*_\[\]<>|~])", r"\\\1", parts[i])
    out = "".join(parts)
    out = re.sub(r"(?m)^(\s*)([#+\-=])", r"\1\\\2", out)
    return re.sub(r"(?m)^(\s*\d+)([.)])", r"\1\\\2", out)


def md_breaks(text: str) -> str:
    """Keep line breaks: Markdown joins single newlines otherwise."""
    return re.sub(r"(?<!\n)\n(?!\n)", "  \n", text)


class _Converter(HTMLParser):
    """Telegram-style HTML -> a clean HTML subset and Markdown, in one pass."""

    PAIRS = {  # tag: (html tag, markdown marker)
        "b": ("b", "**"), "strong": ("b", "**"), "i": ("i", "*"), "em": ("i", "*"),
        "s": ("s", "~~"), "del": ("s", "~~"), "strike": ("s", "~~"), "u": ("u", ""), "ins": ("u", ""),
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.html: list[str] = []
        self.md: list[list[str]] = [[]]  # a stack: quotes and links are wrapped when they close
        self.open: list[tuple[str, str]] = []  # (source tag, extra)
        self.code = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        extra = ""
        if tag in self.PAIRS:
            h, m = self.PAIRS[tag]
            self.html.append(f"<{h}>")
            self.md[-1].append(m)
        elif tag == "pre":
            self.code += 1
            self.html.append("<pre>")
            self.md[-1].append("\n```\n")
        elif tag == "code":
            extra = "block" if any(t == "pre" for t, _ in self.open) else "inline"
            if extra == "inline":
                self.code += 1
                self.html.append("<code>")
                self.md[-1].append("`")
        elif tag == "a":
            href = attrs.get("href") or ""
            extra = href if href.lower().startswith(SAFE_SCHEMES) else ""
            if extra:
                self.html.append(f'<a href="{html.escape(extra)}">')
            self.md.append([])
        elif tag == "blockquote":
            self.html.append("<blockquote>")
            self.md.append([])
        elif tag == "tg-spoiler" or (tag == "span" and attrs.get("class") == "tg-spoiler"):
            extra = "spoiler"
            self.html.append('<span class="spoiler">')
        self.open.append((tag, extra))

    def handle_endtag(self, tag):
        if not self.open or self.open[-1][0] != tag:
            return
        _, extra = self.open.pop()
        if tag in self.PAIRS:
            h, m = self.PAIRS[tag]
            self.html.append(f"</{h}>")
            self.md[-1].append(m)
        elif tag == "pre":
            self.code -= 1
            self.html.append("</pre>")
            self.md[-1].append("\n```\n")
        elif tag == "code" and extra == "inline":
            self.code -= 1
            self.html.append("</code>")
            self.md[-1].append("`")
        elif tag == "a":
            label = "".join(self.md.pop())
            if extra:
                self.html.append("</a>")
                url = extra.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
                label = f"[{label}]({url})"
            self.md[-1].append(label)
        elif tag == "blockquote":
            self.html.append("</blockquote>")
            inner = "".join(self.md.pop()).strip("\n")
            self.md[-1].append("\n\n" + "\n".join("> " + line for line in inner.split("\n")) + "\n\n")
        elif extra == "spoiler":
            self.html.append("</span>")

    def handle_data(self, data):
        self.html.append(html.escape(data, quote=False))
        self.md[-1].append(data if self.code else md_escape(data))


def convert(text: str, formatted: str | None) -> tuple[str, str]:
    """(safe HTML, Markdown) for a message, using its formatting when we have it."""
    if not formatted:
        return html.escape(text, quote=False), md_breaks(md_escape(text))
    c = _Converter()
    c.feed(formatted)
    c.close()
    while c.open:  # never leave a tag unclosed
        c.handle_endtag(c.open[-1][0])
    return "".join(c.html), md_breaks("".join(c.md[0]).strip("\n"))


# ------------------------------------------------------------- media


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\-() ]+", "_", Path(name).name).strip(" .") or "file"
    stem, suffix = Path(name).stem[:80], Path(name).suffix[:16]
    return stem + suffix


def media_blocks(kind: str, arc: str) -> tuple[str, str]:
    """(HTML, Markdown) for a file stored in the zip as `arc`."""
    url = quote(arc)
    name = arc.split("_", 1)[1]
    ext = Path(arc).suffix.lower()
    if kind == "photo" or (kind == "sticker" and ext == ".webp"):
        return f'<img src="{url}" alt="{kind}" loading="lazy">', f"![{kind}]({url})"
    if kind in ("video", "video_note", "gif") or (kind == "sticker" and ext == ".webm"):
        extra = " autoplay loop muted" if kind in ("gif", "sticker") else ""
        label = {"video_note": "Video message", "gif": "GIF", "sticker": "Sticker"}.get(kind, "Video")
        return f'<video src="{url}" controls preload="metadata"{extra}></video>', f"🎬 [{label}]({url})"
    if kind in ("voice", "audio"):
        label = "🎤 [Voice message]" if kind == "voice" else f"🎵 [{md_escape(name)}]"
        return f'<audio src="{url}" controls preload="none"></audio>', f"{label}({url})"
    return f'<a href="{url}">📎 {html.escape(name)}</a>', f"📎 [{md_escape(name)}]({url})"


# ------------------------------------------------------------- documents


def collect(db, chat_id: int, wiped: set[int], me_id: int, tz=None) -> dict:
    """Read the chat and render both documents. `wiped` = ids deleted together with the chat."""
    rows = db.execute("SELECT * FROM messages WHERE chat_id = ? ORDER BY msg_id", (chat_id,)).fetchall()
    old_versions: dict[int, list[str]] = {}
    for e in db.execute("SELECT msg_id, old_text FROM edits WHERE chat_id = ? ORDER BY ts", (chat_id,)):
        old_versions.setdefault(e["msg_id"], []).append(e["old_text"] or "(empty)")

    def local(iso: str) -> datetime:
        return datetime.fromisoformat(iso).astimezone(tz)

    title = next((r["chat_title"] for r in reversed(rows) if r["chat_title"]), str(chat_id))
    summary = f"Deleted {datetime.now(tz):%Y-%m-%d %H:%M} · {len(rows)} messages"
    if rows:
        summary += f" · {local(rows[0]['date']):%Y-%m-%d} – {local(rows[-1]['date']):%Y-%m-%d}"

    page = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>",
        f"<h1>{html.escape(title)}</h1><p>{html.escape(summary)}</p>",
    ]
    md = [f"# Chat with {md_escape(title)}", summary, "---"]
    media: list[tuple[str, str]] = []  # (name in the zip, path on disk)
    day = None

    for r in rows:
        when = local(r["date"])
        if when.date() != day:
            day = when.date()
            page.append(f"<h2>{day}</h2>")
            md.append(f"## {day}")
        mine = r["sender_id"] == me_id
        who = "You" if mine else (r["sender_name"] or str(r["sender_id"] or title))
        marks = [f"{when:%H:%M}"]
        if r["msg_id"] in old_versions:
            marks.append("edited")
        if r["deleted"] and r["msg_id"] not in wiped:
            marks.append("deleted earlier")
        if r["ttl_seconds"]:
            marks.append("self-destructing")
        tail = " · ".join(marks)
        page.append(f"<div class='m{' me' if mine else ''}'><div class='who'>{html.escape(who)} <span>· {tail}</span></div>")
        md.append(f"**{md_escape(who)}** · {tail}")

        context = [line for line in (r["context"] or "").split("\n") if line]
        if context:
            page.append("".join(f"<div class='q'>{html.escape(line)}</div>" for line in context))
            md.append("\n".join(f"> {md_escape(line)}" + "  " for line in context).rstrip())

        kind, path = r["media_kind"], r["media_path"]
        if path and Path(path).is_file():
            arc = f"media/{r['msg_id']}_{safe_name(path)}"
            media.append((arc, path))
            h, m = media_blocks(kind, arc)
            page.append(h)
            md.append(m)
        elif kind and kind not in ("poll", "webpage"):
            what = r["media_desc"] or f"📎 {kind}: {r['media_note'] or 'not saved'}"
            page.append(f"<div class='t'>{html.escape(what)}</div>")
            md.append(md_breaks(md_escape(what)))

        if r["text"]:
            h, m = convert(r["text"], r["text_html"])
            page.append(f"<div class='t'>{h}</div>")
            md.append(m)
        for old in old_versions.get(r["msg_id"], []):
            page.append(f"<div class='old'>Before the edit: {html.escape(old)}</div>")
            md.append(f"*Before the edit:* {md_breaks(md_escape(old))}")
        page.append("</div>")

    page.append("</main></body></html>")
    return {
        "title": title,
        "count": len(rows),
        "docs": {"index.html": "\n".join(page), "chat.md": "\n\n".join(md) + "\n"},
        "media": media,
    }


def write_zips(chat: dict, out_dir: Path) -> list[Path]:
    """Write the zip (more than one part if the media is huge) and return the paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{safe_name(chat['title'].replace('/', '_'))}_{datetime.now():%Y-%m-%d_%H%M%S}"
    groups: list[list[tuple[str, str]]] = [[]]
    size = 0
    for arc, path in chat["media"]:
        try:
            n = Path(path).stat().st_size
        except OSError:
            continue  # evicted in the meantime
        if groups[-1] and size + n > PART_LIMIT:
            groups.append([])
            size = 0
        groups[-1].append((arc, path))
        size += n

    paths = []
    for i, group in enumerate(groups):
        suffix = f"_part{i + 1}" if len(groups) > 1 else ""
        target = out_dir / f"{stem}{suffix}.zip"
        with zipfile.ZipFile(target, "w") as z:
            if i == 0:
                for name, content in chat["docs"].items():
                    z.writestr(name, content, compress_type=zipfile.ZIP_DEFLATED)
            for arc, path in group:
                try:
                    z.write(path, arc)  # stored: media is already compressed
                except FileNotFoundError:
                    pass
        paths.append(target)
    return paths
