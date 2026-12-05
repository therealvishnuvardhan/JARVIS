"""Permission gate: decides whether a tool call may run.

The gate is enforced in code, so it holds no matter what the model decides.
Prompts go through callbacks so the same gate works for the terminal now and voice later.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any, Callable

from jarvis.config import DATA_DIR
from jarvis.tools.registry import Tier, Tool

PIN_FILE = DATA_DIR / "pin.hash"

ConfirmFn = Callable[[str], bool]       # shows a question, returns True for "yes"
PinFn = Callable[[], str]               # asks for the PIN, returns what was entered


class PermissionGate:
    def __init__(self, confirm: ConfirmFn, ask_pin: PinFn):
        self._confirm = confirm
        self._ask_pin = ask_pin
        # Who is asking (from voice ID): owner | trusted | guest. Typing at the keyboard counts as owner.
        self.role = "owner"
        self.speaker = ""
        self._approved: set[str] = set()  # scoped approvals ("edit files in X") for this conversation

    def forget_approvals(self) -> None:
        """Call when a conversation ends, so a later one asks again."""
        self._approved.clear()

    def check(self, t: Tool, args: dict[str, Any]) -> tuple[bool, str]:
        """Return (allowed, reason)."""
        tier = t.tier_for(args)
        action = t.describe(args)
        if tier is Tier.SAFE:
            return True, "safe"
        if tier is Tier.BLOCKED:
            return False, "This action is blocked by JARVIS's safety rules."
        who = self.speaker or "This person"
        if self.role == "guest":
            return False, f"{who} is a guest and may only use safe actions. Only the owner can approve this."
        if tier is Tier.VERIFY and self.role != "owner":
            return False, f"Only the owner can approve this action; {who} is a trusted user, not the owner."
        scope = t.approval_scope(args) if tier is Tier.CONFIRM else None
        if scope and scope[0] in self._approved:
            return True, "approved earlier in this conversation"
        if not self._confirm(scope[1] if scope else action):
            owner = getattr(self._confirm, "__self__", None)   # the voice session, when confirming by voice
            reply = getattr(owner, "last_reply", "") if owner is not None else ""
            if reply:
                owner.last_reply = ""
                return False, (f'Not done. Instead of yes or no the user said: "{reply}". If that\'s a correction '
                               f"(a different person, number or detail), do the request again with it; otherwise "
                               f"ask what they'd like.")
            return False, "The user declined this action."
        if scope:
            self._approved.add(scope[0])
        if tier is Tier.VERIFY:
            if not pin_is_set():
                return False, "This action needs a PIN, but none is set. Ask the user to run: python -m jarvis --set-pin"
            if not check_pin(self._ask_pin()):
                return False, "Wrong PIN. Action cancelled."
        return True, tier.value


# ---------------------------------------------------------------- PIN storage (salted PBKDF2)

def _hash(pin: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000)


def set_pin(pin: str) -> None:
    PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    salt = os.urandom(16)
    PIN_FILE.write_text(salt.hex() + ":" + _hash(pin, salt).hex(), encoding="utf-8")


def pin_is_set() -> bool:
    return PIN_FILE.exists()


def check_pin(pin: str) -> bool:
    if not pin_is_set():
        return False
    salt_hex, hash_hex = PIN_FILE.read_text(encoding="utf-8").strip().split(":")
    return hmac.compare_digest(_hash(pin, bytes.fromhex(salt_hex)).hex(), hash_hex)
