"""Gmail, Google Calendar (with Meet links) and Google Contacts, through Google's official APIs.

One-time setup (about 5 minutes; JARVIS walks you through it with `python -m jarvis --google-login`):
  1. console.cloud.google.com -> new project -> enable the Gmail, Google Calendar and People APIs.
  2. OAuth consent screen: External, add yourself as a test user.
  3. Credentials -> Create OAuth client ID -> Desktop app -> download JSON to data/google/credentials.json.
  4. python -m jarvis --google-login  (a browser opens; sign in and allow).
The login is saved in data/google/token.json (git-ignored, never uploaded anywhere).
"""

from __future__ import annotations

import base64
import html
import re
import uuid
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from typing import Any

from jarvis.config import DATA_DIR

GOOGLE_DIR = DATA_DIR / "google"
CREDENTIALS = GOOGLE_DIR / "credentials.json"
TOKEN = GOOGLE_DIR / "token.json"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/tasks",
]
NOT_CONNECTED = ("Google isn't connected yet. Run this once in a terminal: "
                 "E:\\JARVIS\\.venv\\Scripts\\python -m jarvis --google-login")


class GoogleNotConnected(Exception):
    pass


_services: dict[str, Any] = {}


def _creds():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not TOKEN.exists():
        raise GoogleNotConnected(NOT_CONNECTED)
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            TOKEN.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise GoogleNotConnected(NOT_CONNECTED)
    return creds


def service(name: str):
    from googleapiclient.discovery import build
    versions = {"gmail": "v1", "calendar": "v3", "people": "v1", "tasks": "v1"}
    if name not in _services:
        _services[name] = build(name, versions[name], credentials=_creds(), cache_discovery=False)
    return _services[name]


def login() -> str:
    """Interactive one-time sign-in (opens the browser)."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not CREDENTIALS.exists():
        GOOGLE_DIR.mkdir(parents=True, exist_ok=True)
        raise GoogleNotConnected(f"First download your OAuth client file to {CREDENTIALS} (see the steps in README).")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    TOKEN.write_text(creds.to_json(), encoding="utf-8")
    _services.clear()
    me = service("gmail").users().getProfile(userId="me").execute()
    return me.get("emailAddress", "your account")


# ---------------------------------------------------------------- Gmail

def _headers(msg: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}


def list_emails(query: str, limit: int) -> list[dict[str, str]]:
    g = service("gmail").users().messages()
    ids = g.list(userId="me", q=query, maxResults=limit).execute().get("messages", [])
    out = []
    for m in ids:
        msg = g.get(userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject", "Date"]).execute()
        h = _headers(msg)
        out.append({"id": m["id"], "from": h.get("from", ""), "subject": h.get("subject", "(no subject)"),
                    "date": h.get("date", ""), "snippet": html.unescape(msg.get("snippet", "")),
                    "unread": "UNREAD" in msg.get("labelIds", [])})
    return out


def _body(payload: dict) -> str:
    def walk(p: dict, want: str) -> str:
        if p.get("mimeType") == want and p.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", "replace")
        for part in p.get("parts", []) or []:
            found = walk(part, want)
            if found:
                return found
        return ""
    text = walk(payload, "text/plain")
    if not text:
        text = re.sub(r"<[^>]+>", " ", walk(payload, "text/html"))
        text = html.unescape(re.sub(r"\s+", " ", text))
    return text.strip()


def read_email(message_id: str, mark_read: bool = True) -> dict[str, str]:
    g = service("gmail").users().messages()
    msg = g.get(userId="me", id=message_id, format="full").execute()
    if mark_read and "UNREAD" in msg.get("labelIds", []):
        g.modify(userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}).execute()
    h = _headers(msg)
    return {"from": h.get("from", ""), "to": h.get("to", ""), "subject": h.get("subject", ""), "date": h.get("date", ""),
            "body": _body(msg.get("payload", {}))[:6000], "thread": msg.get("threadId", ""),
            "message_id_header": h.get("message-id", "")}


def send_email(to: str, subject: str, body: str, cc: str = "", thread_id: str = "", in_reply_to: str = "") -> str:
    m = MIMEText(body, "plain", "utf-8")
    m["to"], m["subject"] = to, subject
    if cc:
        m["cc"] = cc
    if in_reply_to:
        m["In-Reply-To"] = m["References"] = in_reply_to
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    body_: dict[str, str] = {"raw": raw}
    if thread_id:
        body_["threadId"] = thread_id
    sent = service("gmail").users().messages().send(userId="me", body=body_).execute()
    return sent.get("id", "")


# ---------------------------------------------------------------- Calendar + Meet

def _local(dt: datetime) -> datetime:
    return dt.astimezone() if dt.tzinfo is None else dt


def list_events(days: int) -> list[dict[str, str]]:
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    items = service("calendar").events().list(
        calendarId="primary", timeMin=start.isoformat(), timeMax=(start + timedelta(days=days)).isoformat(),
        singleEvents=True, orderBy="startTime", maxResults=50).execute().get("items", [])
    out = []
    for e in items:
        s = e.get("start", {})
        out.append({"title": e.get("summary", "(no title)"), "start": s.get("dateTime") or s.get("date", ""),
                    "meet": e.get("hangoutLink", ""), "attendees": ", ".join(a.get("email", "") for a in e.get("attendees", []))})
    return out


def create_event(title: str, start: datetime, minutes: int, attendees: list[str], meet: bool, description: str) -> dict:
    start = _local(start)
    body: dict[str, Any] = {
        "summary": title, "description": description,
        "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + timedelta(minutes=minutes)).isoformat()},
        "attendees": [{"email": a} for a in attendees],
    }
    if meet:
        body["conferenceData"] = {"createRequest": {"requestId": uuid.uuid4().hex,
                                                    "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    return service("calendar").events().insert(calendarId="primary", body=body, conferenceDataVersion=1 if meet else 0,
                                               sendUpdates="all" if attendees else "none").execute()


# ---------------------------------------------------------------- Tasks

def list_tasks(limit: int = 20) -> list[dict[str, str]]:
    """Open tasks from the default list, soonest due first."""
    items = service("tasks").tasks().list(tasklist="@default", showCompleted=False, maxResults=limit).execute().get("items", [])
    out = [{"id": t["id"], "title": t.get("title", ""), "due": (t.get("due") or "")[:10], "notes": t.get("notes", "")}
           for t in items if t.get("title")]
    return sorted(out, key=lambda t: t["due"] or "9999")


def add_task(title: str, due: str = "", notes: str = "") -> dict:
    body: dict[str, Any] = {"title": title, "notes": notes}
    if due:
        body["due"] = f"{due[:10]}T00:00:00.000Z"
    return service("tasks").tasks().insert(tasklist="@default", body=body).execute()


def complete_task(task_id: str) -> dict:
    return service("tasks").tasks().patch(tasklist="@default", task=task_id, body={"status": "completed"}).execute()


def unread_count() -> int:
    lbl = service("gmail").users().labels().get(userId="me", id="INBOX").execute()
    return int(lbl.get("messagesUnread", 0))


def connected() -> bool:
    return TOKEN.exists()


# ---------------------------------------------------------------- Contacts

_warmed = False


def list_all_contacts(limit: int = 3000) -> list[dict[str, str]]:
    """Every Google contact that has a name (with its first phone and email)."""
    people = service("people").people()
    out, token = [], None
    while len(out) < limit:
        res = people.connections().list(resourceName="people/me", personFields="names,phoneNumbers,emailAddresses",
                                        pageSize=1000, pageToken=token).execute()
        for p in res.get("connections", []):
            name = (p.get("names") or [{}])[0].get("displayName", "")
            if name:
                out.append({"name": name, "email": (p.get("emailAddresses") or [{}])[0].get("value", ""),
                            "phone": (p.get("phoneNumbers") or [{}])[0].get("value", "")})
        token = res.get("nextPageToken")
        if not token:
            break
    return out


def search_contacts(name: str) -> list[dict[str, str]]:
    global _warmed
    people = service("people").people()
    if not _warmed:  # the API wants one empty search first to warm its cache
        people.searchContacts(query="", readMask="names").execute()
        _warmed = True
    res = people.searchContacts(query=name, readMask="names,emailAddresses,phoneNumbers", pageSize=5).execute()
    out = []
    for r in res.get("results", []):
        p = r.get("person", {})
        out.append({"name": (p.get("names") or [{}])[0].get("displayName", ""),
                    "email": (p.get("emailAddresses") or [{}])[0].get("value", ""),
                    "phone": (p.get("phoneNumbers") or [{}])[0].get("value", "")})
    return out
