"""Send only live-labeled, attachment-free plain text to the mail Observer."""
import base64
import json
import os
import sqlite3
import subprocess
from email.message import Message
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

from daily import BASE, ROOT, SCOPE, STATE


def header(node, name):
    return next((h["value"] for h in node.get("headers", [])
                 if h["name"].lower() == name.lower()), "")


def parts(node):
    """Fail closed on truncated/attached subtrees before asking for any bytes."""
    if (node.get("filename") or node.get("body", {}).get("attachmentId") or
            "attachment" in header(node, "Content-Disposition").lower()):
        raise ValueError("attachment")
    typ = node.get("mimeType", "").lower()
    if typ in {"multipart/alternative", "multipart/mixed", "multipart/related"} and node.get("parts"):
        return [leaf for child in node["parts"] for leaf in parts(child)]
    if typ not in {"text/plain", "text/html"}:
        raise ValueError("unsupported MIME part")
    return [node]


def run():
    os.umask(0o077)
    c = Credentials.from_authorized_user_file(Path.home()/".config/context-infrastructure/gmail/token.json")
    if set(c.scopes or []) != {SCOPE}:
        raise ValueError("unexpected scope")
    s = AuthorizedSession(c)

    def get(endpoint, fields, **kw):
        r = s.get(BASE + endpoint, params=dict(fields=fields, **kw), timeout=30)
        r.raise_for_status()
        return r.json()

    keep = {v["id"] for v in get("labels", "labels(id,name)")["labels"]
            if v["name"] in {"Context保留", "Context/保留"}}
    db = sqlite3.connect(STATE/"gmail-references.sqlite3")
    mask = "mimeType,filename,headers,body(attachmentId,size)"
    tree = mask
    for _ in range(8):
        tree = mask + ",parts(" + tree + ")"
    rows = db.execute("SELECT id FROM mail WHERE priority=1 AND review='pending' ORDER BY received_ms LIMIT 10").fetchall()
    counts = {}
    for (mid,) in rows:
        url = "messages/" + mid
        meta = get(url, "labelIds,payload(" + tree + ")", format="full")
        def allowed(data):
            tags = set(data.get("labelIds", []))
            return bool(keep & tags) and not tags & {"TRASH", "DRAFT", "SPAM"}
        if not allowed(meta):
            continue
        try:
            leaves = parts(meta["payload"])
            if not any(n["mimeType"] == "text/plain" for n in leaves):
                raise ValueError("no plain text")
        except ValueError:
            decision = "hold_mime"
        else:
            data = get(url, "labelIds,payload", format="full")
            if not allowed(data):
                continue
            text = []
            for n in parts(data["payload"]):
                if n["mimeType"] == "text/plain":
                    msg = Message()
                    msg["Content-Type"] = header(n, "Content-Type")
                    text.append(base64.urlsafe_b64decode(n["body"].get("data", "")+"===")
                                .decode(msg.get_content_charset() or "utf-8"))
            body = "\n".join(text).strip()
            subject = header(data["payload"], "Subject")
            if not body or len(body)+len(subject) > 45000:
                decision = "hold_size"
            elif not allowed(get(url, "labelIds", format="metadata")):
                continue
            else:
                r = subprocess.run([ROOT/".venv/bin/python", "-B", "-m", "tools.gmail_context.observe"],
                                   input=json.dumps(dict(id=mid, subject=subject, body=body)),
                                   cwd=ROOT, text=True, capture_output=True, timeout=480)
                if r.returncode or r.stdout.strip() not in {"include", "ignore", "hold"}:
                    raise RuntimeError("mail Observer failed; item remains pending: " +
                                       (r.stderr.strip() if r.stderr.startswith("Gmail Observer failed:") else "worker error"))
                decision = r.stdout.strip()
        with db:
            db.execute("UPDATE mail SET review=? WHERE id=?", (decision, mid))
        counts[decision] = counts.get(decision, 0)+1
    db.close()
    print(json.dumps(counts))


if __name__ == "__main__":
    run()
