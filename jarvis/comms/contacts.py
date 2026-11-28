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
