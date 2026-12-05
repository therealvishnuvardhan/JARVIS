"""AI phone calls: JARVIS calls someone on WhatsApp for the user and asks for what they need."""

from __future__ import annotations

from jarvis.tools.registry import Tier, tool

CFG = None


def _tier(a):
    from jarvis.tools.comms import contact_tier
    return contact_tier(a)


def _confirm(a):
    from jarvis.tools.comms import contact_label
    goal = a.get("goal") or ""
    return f"Call {contact_label(a)} on WhatsApp as your AI assistant and {goal[:1].lower()}{goal[1:]}"


@tool(tier=_tier, confirm=_confirm)
def ai_call(contact: str, goal: str, context: str = "") -> str:
    """Phone someone on WhatsApp FOR the user and talk to them yourself: you introduce yourself as JARVIS, the
    user's AI assistant, ask for what the user wants, chat briefly, hang up, and report what they said.
    E.g. "call Chinmay and ask him to send the notes PDF", "call Mom and tell her I'll be late, ask if she
    needs anything". Use whatsapp_call instead when the user wants to talk to the person themselves.
    The call can take a few minutes; say you're calling first.

    Args:
        contact: Who to call (a saved contact name or a phone number).
        goal: What to ask or tell them, as an instruction, e.g. "ask him to send the DBMS notes PDF on WhatsApp".
        context: Optional extra details that help (deadline, which notes, why).
    """
    from jarvis import phonecall
    from jarvis.events import bus
    from jarvis.tools.comms import _resolved, resolve_once
    c, problem = resolve_once(contact)
    if problem:
        return problem
    _resolved.pop(contact.lower(), None)
    bus.emit("contacts_close")
    owner = (CFG.user_name if CFG else "") or "the user"
    res = phonecall.run_call(c.name, c.whatsapp_number, goal, context, owner=owner)
    if res["outcome"] == "setup":
        return res["summary"]
    convo = "\n".join(f"{who}: {t}" for who, t in res["transcript"][-16:])
    return (f"Call with {c.name}: {res['outcome']}.\nSummary: {res['summary'] or '(nothing was said)'}\n"
            f"Transcript:\n{convo}" if convo else f"Call with {c.name}: {res['outcome']}. {res['summary']}")


@tool()
def ai_call_setup_check() -> str:
    """Check whether AI phone calls are ready (the VB-CABLE audio driver and WhatsApp Desktop)."""
    from jarvis import phonecall
    play, mic = phonecall.find_cable()
    if play is None or mic is None:
        return (f"Not ready: the free VB-CABLE driver isn't installed. Download it from {phonecall.CABLE_URL}, run "
                f"VBCABLE_Setup_x64.exe as administrator, restart the laptop, then ask again.")
    return "Ready: VB-CABLE is installed, so I can speak into WhatsApp calls and listen to the other person."
