"""Collect Gmail evidence references locally. No mail bodies or attachments."""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials


ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "contexts/memory/mail_context"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
BASE = "https://gmail.googleapis.com/gmail/v1/users/me/"


def collect():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    creds = Credentials.from_authorized_user_file(
        Path.home() / ".config/context-infrastructure/gmail/token.json"
    )
    if set(creds.scopes or ()) != {SCOPE}:
        raise ValueError("unexpected OAuth scope")
    session = AuthorizedSession(creds)

    def get(path, **params):
        response = session.get(BASE + path, params=params, timeout=30)
        response.raise_for_status()
        return response.json()

    def pages(path, **params):
        while True:
            page = get(path, **params)
            yield page
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

    db = sqlite3.connect(STATE / "gmail-references.sqlite3")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mail (
            id TEXT PRIMARY KEY, thread TEXT NOT NULL, received_ms INTEGER NOT NULL,
            priority INTEGER NOT NULL, review TEXT NOT NULL DEFAULT 'pending');
    """)
    profile = get("profile", fields="historyId")
    previous = db.execute("SELECT value FROM cursor WHERE id=1").fetchone()
    labels = get("labels", fields="labels(id,name)")["labels"]
    keep = {x["id"] for x in labels if x["name"] in ("Context保留", "Context/保留")}
    ids = set()
    end = profile["historyId"]
    if previous:
        for page in pages("history", startHistoryId=previous[0],
                          fields="history(messagesAdded/message/id,labelsAdded/message/id,labelsRemoved/message/id),historyId,nextPageToken"):
            end = page["historyId"]
            for event in page.get("history", []):
                for key in ("messagesAdded", "labelsAdded", "labelsRemoved"):
                    ids.update(x["message"]["id"] for x in event.get(key, []))
    else:
        for query in [{"q": "newer_than:1d"}, *({"labelIds": k} for k in keep)]:
            for page in pages("messages", fields="messages/id,nextPageToken", **query):
                ids.update(x["id"] for x in page.get("messages", []))
    before = db.execute("SELECT count(*) FROM mail").fetchone()[0]
    checked = 0
    with db:
        for mid in sorted(ids):
            r = session.get(BASE + "messages/" + mid, params={
                "format": "metadata", "fields": "threadId,internalDate,labelIds"}, timeout=30)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            msg = r.json()
            tags = set(msg.get("labelIds", []))
            if tags & {"SPAM", "TRASH", "DRAFT"}:
                continue
            db.execute("""INSERT INTO mail(id,thread,received_ms,priority) VALUES(?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET priority=excluded.priority""",
                       (mid, msg["threadId"], int(msg["internalDate"]), int(bool(tags & keep))))
            checked += 1
        db.execute("INSERT OR REPLACE INTO cursor VALUES(1,?)", (end,))
    total, priority = db.execute("SELECT count(*),coalesce(sum(priority),0) FROM mail").fetchone()
    db.close()
    return dict(at=datetime.now(timezone.utc).isoformat(), checked=checked, new=total-before,
                total=total, priority=priority, keep_label_found=bool(keep))


if __name__ == "__main__":
    receipt = collect()
    tmp = STATE / "gmail-last-run.tmp"
    tmp.write_text(json.dumps(receipt) + "\n")
    tmp.replace(STATE / "gmail-last-run.json")
    print(json.dumps(receipt))
