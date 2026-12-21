#!/usr/bin/env python3
"""Print the logged poll changes (votes, revotes, new options, ...), oldest first.

    python3 show_polls.py                 # everything
    python3 show_polls.py --last 20       # only the newest 20 events
    python3 show_polls.py --chat "Name"   # only chats whose title contains Name
"""
import argparse
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

base = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--last", type=int, help="only the newest N events")
ap.add_argument("--chat", help="only chats whose title contains this text")
ap.add_argument("--state", action="store_true", help="also print the poll's state after each change")
args = ap.parse_args()

env_tz = ""
env = base / ".env"
if env.exists():
    for line in env.read_text().splitlines():
        if line.startswith("TIMEZONE="):
            env_tz = line.split("=", 1)[1].strip()
tz = ZoneInfo(env_tz) if env_tz else None

db = sqlite3.connect(Path(os.getenv("DATA_DIR") or base / "data") / "messages.db")
db.row_factory = sqlite3.Row
rows = db.execute(
    "SELECT e.ts, e.chat_id, e.msg_id, e.text, e.state, m.chat_title, m.text AS poll "
    "FROM poll_events e LEFT JOIN messages m ON m.chat_id = e.chat_id AND m.msg_id = e.msg_id "
    "WHERE (? IS NULL OR m.chat_title LIKE '%' || ? || '%') ORDER BY e.ts",
    (args.chat, args.chat),
).fetchall()
if args.last:
    rows = rows[-args.last:]
if not rows:
    print("No poll events logged yet.")
for r in rows:
    when = datetime.fromisoformat(r["ts"]).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
    title = (r["poll"] or "").split("\n")[0].removeprefix("📊 ")
    print(f"{when}  [{r['chat_title'] or r['chat_id']}] {title}\n    {r['text']}")
    if args.state:
        print("    " + (r["state"] or "").replace("\n", "\n    "))
