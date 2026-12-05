"""Phase 6 (DevOps guardian) and Phase 7 (communication), plus the voice-UX helpers."""

import time
from datetime import datetime

import pytest

from jarvis.comms import contacts as K
from jarvis.comms import google as G
from jarvis.comms import whatsapp as WA
from jarvis.devops import clients as C
from jarvis.devops.sentinel import Sentinel, SentinelConfig
from jarvis.main import _progress_kind
from jarvis.tools import comms, devops
from jarvis.tools.registry import Tier, get_tool


# ------------------------------------------------------------ Phase 6

def dep(id_, state, target="production", project="shop", age=60):
    return C.Deployment(id_, project, f"{id_}.vercel.app", state, target, time.time() - age, "main", "Add cart")


class FakeVercel:
    def __init__(self):
        self.deps = [dep("d1", "READY")]
        self.rolled = None

    def deployments(self, project="", limit=20):
        return self.deps

    def build_errors(self, id_, n=40):
        return "Error: Cannot find module 'stripe'"

    def rollback(self, project):
        return dep("d0", "READY", age=3600)


def test_sentinel_alerts_once_on_new_failed_deploy():
    alerts, v = [], FakeVercel()
    s = Sentinel(SentinelConfig(), alerts.append, vercel=v)
    v.deps = [dep("d2", "BUILDING"), dep("old", "ERROR", age=5000)]
    s.poll_once(); s._baseline = False          # first poll: baseline, old failures don't alert
    assert alerts == []
    v.deps = [dep("d2", "ERROR"), dep("old", "ERROR", age=5000)]
    s.poll_once()
    assert len(alerts) == 1 and "shop" in alerts[0]["title"] and "stripe" in alerts[0]["text"]
    assert "Shall I look into it" in alerts[0]["speak"]
    s.poll_once()                                # same state again: no repeat
    assert len(alerts) == 1


def test_sentinel_site_down_after_two_failures_and_recovery(monkeypatch):
    alerts, up = [], {"v": True}
    monkeypatch.setattr(C, "check_site", lambda url, timeout=10: C.SiteCheck(url, up["v"], 200 if up["v"] else 0, 50,
                                                                              "" if up["v"] else "timed out"))
    s = Sentinel(SentinelConfig(sites=["https://shop.example"], vercel=False), alerts.append, vercel=None)
    s.vercel = None
    s.poll_once(); s._baseline = False
    up["v"] = False
    s.poll_once(); assert alerts == []           # one failure could be a blip
    s.poll_once(); assert "down" in alerts[0]["title"].lower()
    up["v"] = True
    s.poll_once(); assert "Back online" in alerts[1]["title"]


def test_sentinel_ci_failure(monkeypatch):
    alerts, runs = [], {"v": [C.Run(1, "me/shop", "CI", "fix", "main", "in_progress", "", "u", "")]}
    monkeypatch.setattr(C, "ci_runs", lambda repo, limit=5: runs["v"])
    s = Sentinel(SentinelConfig(github_repos=["me/shop"], vercel=False), alerts.append, vercel=None)
    s.vercel = None
    s.poll_once(); s._baseline = False
    runs["v"] = [C.Run(1, "me/shop", "CI", "fix", "main", "completed", "failure", "u", "")]
    s.poll_once()
    assert len(alerts) == 1 and "CI failed" in alerts[0]["title"]


def test_rollback_needs_confirmation_and_reports(monkeypatch):
    assert get_tool("vercel_rollback").tier_for({"project": "shop"}) is Tier.CONFIRM
    monkeypatch.setattr(devops, "_vercel", lambda: FakeVercel())
    assert "Rolled back shop" in devops.vercel_rollback("shop")


def test_devops_tools_explain_missing_token(monkeypatch):
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    monkeypatch.setattr(devops.S, "SENTINEL", None)
    assert "VERCEL_TOKEN" in devops.vercel_deployments()


# ------------------------------------------------------------ Phase 7

@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "CONTACTS_FILE", tmp_path / "contacts.yaml")
    monkeypatch.setattr(K, "DEFAULT_COUNTRY_CODE", "91")
    monkeypatch.setattr(G, "search_contacts", lambda name: (_ for _ in ()).throw(G.GoogleNotConnected("no google")))
    return tmp_path


def test_phone_normalisation():
    assert K.normalize_phone("98765 43210", "91") == "919876543210"
    assert K.normalize_phone("098765-43210", "91") == "919876543210"
    assert K.normalize_phone("+1 (415) 555-0100", "91") == "14155550100"
    assert K.normalize_phone("0044 20 7946 0958", "91") == "442079460958"


def test_contacts_save_find_alias(book):
    comms.save_contact("Mom", phone="9876543210", aliases=["amma"])
    comms.save_contact("Ravi Kumar", email="ravi@example.com")
    assert K.find_local("amma")[0].name == "Mom"
    assert K.find_local("ravi")[0].email == "ravi@example.com"
    assert K.find_local("Mom")[0].whatsapp_number == "919876543210"
    assert "No contact" in comms.find_contact("Batman")


def test_whatsapp_message_resolves_contact(book, monkeypatch):
    sent = []
    monkeypatch.setattr(WA, "send_message", lambda num, text: sent.append((num, text)) or "sent")
    monkeypatch.setattr(comms.K, "everyone", lambda refresh=False: [   # no real Google contacts in tests
        {"name": c.name, "phone": c.phone, "email": c.email, "source": "saved"} for c in comms.K.all_contacts()])
    comms.save_contact("Mom", phone="9876543210")
    assert "Message sent to Mom" in comms.whatsapp_message("mom", "Reaching home by 8")
    assert sent == [("919876543210", "Reaching home by 8")]
    assert "don't have a phone number" in comms.whatsapp_message("Batman", "hi")
    comms._resolved.clear()
    assert get_tool("whatsapp_message").tier_for({"contact": "mom"}) is Tier.CONFIRM   # known person: ask first
    assert get_tool("whatsapp_message").tier_for({"contact": "Batman"}) is Tier.SAFE   # unknown: nothing to approve
    assert WA.chat_url("919876543210", "Hi there & bye") == "whatsapp://send?phone=919876543210&text=Hi%20there%20%26%20bye"


def test_email_and_meeting(book, monkeypatch):
    sent, created = [], []
    monkeypatch.setattr(G, "send_email", lambda *a, **k: sent.append(a) or "id1")
    monkeypatch.setattr(G, "create_event", lambda *a: created.append(a) or {"hangoutLink": "https://meet.google.com/abc"})
    comms.save_contact("Ravi", email="ravi@example.com")
    assert "Sent to Ravi" in comms.send_email("ravi", "Hello", "Hi Ravi")
    assert sent[0][:3] == ("ravi@example.com", "Hello", "Hi Ravi")
    out = comms.schedule_meeting("Sync", "2026-11-29T17:00", 30, ["ravi"])
    assert "meet.google.com/abc" in out and "invites sent" in out
    assert created[0][3] == ["ravi@example.com"] and created[0][1] == datetime(2026, 11, 29, 17, 0)
    assert "don't have email" in comms.schedule_meeting("Sync", "2026-11-29T17:00", 30, ["Batman"])
    assert "ISO" in comms.schedule_meeting("Sync", "tomorrow 5pm")


def test_google_not_connected_is_explained(book, monkeypatch):
    monkeypatch.setattr(G, "TOKEN", book / "missing-token.json")
    G._services.clear()
    assert "--google-login" in comms.list_emails()


# ------------------------------------------------------------ voice UX helpers

def test_progress_lines_match_the_task():
    assert _progress_kind("Planning a new project")[0] == "plan"
    assert _progress_kind("debugging a TypeError")[0] == "code"
    assert _progress_kind("write a long email")[0] == "write"
    assert _progress_kind("compare two laptops")[0] == "think"
