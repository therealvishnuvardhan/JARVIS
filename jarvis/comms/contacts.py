"""Your contacts for messages, calls and emails: a small YAML file (data/contacts.yaml), plus Google
Contacts when Google is connected.

    Mom:
      phone: "+91 98xxxxxx10"
      aliases: [mother, amma]
    Ravi Kumar:
      phone: "9876543210"       # numbers without a country code get comms.default_country_code
      email: ravi@example.com
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

import yaml

from jarvis.config import DATA_DIR

CONTACTS_FILE = DATA_DIR / "contacts.yaml"
DEFAULT_COUNTRY_CODE = "91"


@dataclass
class Contact:
    name: str
    phone: str = ""
    email: str = ""
    source: str = "local"

    @property
    def whatsapp_number(self) -> str:
        return normalize_phone(self.phone)


def normalize_phone(phone: str, country: str | None = None) -> str:
    """Digits only, with a country code: '+91 98765-43210' -> '919876543210', '09876543210' -> '919876543210'."""
    country = country or DEFAULT_COUNTRY_CODE
    has_plus = phone.strip().startswith("+") or phone.strip().startswith("00")
    digits = re.sub(r"\D", "", phone)
    if phone.strip().startswith("00"):
        digits = digits[2:]
    if not digits:
        return ""
    if has_plus:
        return digits
    digits = digits.lstrip("0")
    return digits if len(digits) > 10 else country + digits


def _load() -> dict[str, dict]:
    if not CONTACTS_FILE.exists():
        return {}
    data = yaml.safe_load(CONTACTS_FILE.read_text(encoding="utf-8")) or {}
    return {str(k): (v or {}) for k, v in data.items()}


def all_contacts() -> list[Contact]:
    return [Contact(n, str(v.get("phone", "")), str(v.get("email", ""))) for n, v in _load().items()]


def find_local(name: str) -> list[Contact]:
    """Exact name or alias first, then close matches."""
    q = name.strip().lower()
    data = _load()
    exact, keys = [], {}
    for n, v in data.items():
        names = [n.lower()] + [str(a).lower() for a in v.get("aliases", []) or []]
        for k in names:
            keys[k] = n
        if q in names or q == n.lower().split()[0]:
            exact.append(n)
    if not exact:
        exact = list(dict.fromkeys(keys[k] for k in difflib.get_close_matches(q, keys, n=3, cutoff=0.75)))
    return [Contact(n, str(data[n].get("phone", "")), str(data[n].get("email", ""))) for n in exact]


CACHE_FILE = DATA_DIR / "contacts_cache.json"


def everyone(refresh: bool = False) -> list[dict[str, str]]:
    """Saved contacts + Google Contacts (Google's list cached for 6 hours). [{name, phone, email, source}]"""
    import json
    import time
    people = [{"name": c.name, "phone": c.phone, "email": c.email, "source": "saved"} for c in all_contacts()]
    google: list[dict] = []
    try:
        if not refresh and CACHE_FILE.exists() and time.time() - CACHE_FILE.stat().st_mtime < 6 * 3600:
            google = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        else:
            from jarvis.comms import google as G
            google = [{**g, "source": "google"} for g in G.list_all_contacts()]
            CACHE_FILE.write_text(json.dumps(google, ensure_ascii=False), encoding="utf-8")
    except Exception:
        if CACHE_FILE.exists():
            google = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    seen = {p["name"].lower() for p in people}
    return people + [g for g in google if g["name"].lower() not in seen]


def sound_key(s: str) -> str:
    """A rough 'sounds like' key, so a misheard name still matches: Popeye ~ Papai, Chinmoy ~ Chinmay."""
    s = re.sub(r"[^a-z]", "", s.lower())
    for a, b in (("ph", "f"), ("ck", "k"), ("ch", "c"), ("sh", "s"), ("th", "t"), ("q", "k"), ("c", "k"), ("z", "s"),
                 ("v", "w"), ("x", "ks"), ("y", "i"), ("b", "p"), ("d", "t"), ("g", "k")):   # P/B, T/D, K/G blur
        s = s.replace(a, b)
    if not s:
        return ""
    body = re.sub(r"[aeiouh]", "", s[1:])
    return s[0] + re.sub(r"(.)\1+", r"\1", body)


def fuzzy(name: str, n: int = 8, need: str = "") -> list[tuple[float, dict]]:
    """Contacts ranked by how well they match a (possibly misheard) name."""
    q = name.strip().lower()
    qk = sound_key(q)
    scored = []
    for p in everyone():
        if need and not p.get(need):
            continue
        best = 0.0
        full = p["name"].lower()
        for part in [full] + full.split():
            r = difflib.SequenceMatcher(None, q, part).ratio()
            k = difflib.SequenceMatcher(None, qk, sound_key(part)).ratio() * 0.92 if qk else 0
            best = max(best, r, k, 1.0 if part == q else 0)
        scored.append((round(best, 3), p))
    scored.sort(key=lambda x: -x[0])
    return [s for s in scored[:n] if s[0] >= 0.45]


def save(name: str, phone: str = "", email: str = "", aliases: list[str] | None = None) -> Contact:
    data = _load()
    entry = data.get(name, {})
    if phone:
        entry["phone"] = phone
    if email:
        entry["email"] = email
    if aliases:
        entry["aliases"] = sorted(set((entry.get("aliases") or []) + aliases))
    data[name] = entry
    CONTACTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONTACTS_FILE.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=True), encoding="utf-8")
    return Contact(name, str(entry.get("phone", "")), str(entry.get("email", "")))
