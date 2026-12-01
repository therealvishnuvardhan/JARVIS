"""The HUD whiteboard: JARVIS teaches on it like a tutor at a board. It writes notes, code and tables, draws
diagrams (SVG), and talks through each part out loud. The board can be saved as PDF/Word notes."""

from __future__ import annotations

import re
import threading
import xml.etree.ElementTree as ET
from typing import Any, Literal

from jarvis.events import bus
from jarvis.tools.registry import tool

BOARD: dict[str, Any] = {"open": False, "title": "", "subtitle": "", "items": []}
_lock = threading.Lock()

SVG_NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NS)
ALLOWED = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan",
           "defs", "marker", "lineargradient", "radialgradient", "stop", "title", "desc", "use", "clippath",
           "pattern", "symbol"}


def clean_svg(svg: str) -> str:
    """Keep only drawing elements: no scripts, event handlers, external links or embedded HTML."""
    svg = re.sub(r"<\?xml.*?\?>|<!DOCTYPE.*?>", "", svg, flags=re.S | re.I).strip()
    if "xmlns" not in svg[:200]:
        svg = svg.replace("<svg", f'<svg xmlns="{SVG_NS}"', 1)
    root = ET.fromstring(svg)

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    def walk(el: ET.Element) -> None:
        for child in list(el):
            if not isinstance(child.tag, str) or local(child.tag) not in ALLOWED:
                el.remove(child)
                continue
            walk(child)
        for k in list(el.attrib):
            name, v = local(k), el.attrib[k].strip().lower()
            if name.startswith("on") or (name == "href" and not v.startswith("#")) or "javascript:" in v \
                    or ("url(" in v and "url(#" not in v):
                del el.attrib[k]
    if local(root.tag) != "svg":
        raise ValueError("not an <svg> drawing")
    walk(root)
    root.attrib.pop("width", None); root.attrib.pop("height", None)   # the board sizes it
    return ET.tostring(root, encoding="unicode")


def _emit(op: str, **extra: Any) -> None:
    bus.emit("board", op=op, open=BOARD["open"], title=BOARD["title"], subtitle=BOARD["subtitle"],
             items=list(BOARD["items"]), **extra)


@tool()
def whiteboard_open(title: str, subtitle: str = "") -> str:
    """Open a fresh whiteboard on the HUD to teach or explain something visually (a programming concept, maths,
    a system design, a plan). Then build it up step by step with whiteboard_write and whiteboard_draw,
    saying a sentence or two out loud between steps, the way a tutor talks while writing on a board.

    Args:
        title: Topic, e.g. "C++ Pointers".
        subtitle: Optional line under it, e.g. "From zero, with memory diagrams".
    """
    with _lock:
        BOARD.update(open=True, title=title, subtitle=subtitle, items=[])
        _emit("open")
    return "The whiteboard is open and empty. Add the first section."


@tool()
def whiteboard_write(content_markdown: str, heading: str = "",
                     style: Literal["note", "code", "key_point", "example", "summary", "exercise"] = "note") -> str:
    """Write the next section on the whiteboard. Keep each section short (like board notes, not an essay):
    a few bullets, a small table, or a short code example with comments. Use ``` fenced code blocks with a
    language (```cpp) for code.

    Args:
        content_markdown: The section in Markdown.
        heading: Optional section heading, e.g. "1. What is a pointer?".
        style: note, code, key_point (highlighted), example, summary or exercise.
    """
    with _lock:
        if not BOARD["open"]:
            BOARD.update(open=True, title=BOARD["title"] or heading or "Whiteboard", items=[])
        BOARD["items"].append({"kind": "md", "heading": heading, "md": content_markdown, "style": style})
        _emit("add")
        n = len(BOARD["items"])
    return f"Section {n} is on the board."


@tool()
def whiteboard_draw(svg: str, caption: str = "") -> str:
    """Draw a diagram on the whiteboard as SVG: boxes and arrows, memory layouts (variables as boxes with
    addresses, a pointer arrow to what it points at), flowcharts, trees, linked lists, timelines, graphs.
    Use a viewBox (e.g. viewBox="0 0 800 300"), strokes in #1d3557/#e63946/#2a9d8f, text font-size 16-20,
    and markers for arrowheads. No scripts or images.

    Args:
        svg: A complete <svg>...</svg> drawing.
        caption: Optional caption under it.
    """
    try:
        safe = clean_svg(svg)
    except Exception as e:
        return f"That SVG couldn't be drawn ({e}). Send one complete, valid <svg> element."
    with _lock:
        if not BOARD["open"]:
            BOARD.update(open=True, title=BOARD["title"] or "Whiteboard", items=[])
        BOARD["items"].append({"kind": "svg", "svg": safe, "caption": caption})
        _emit("add")
    return "The diagram is on the board."


@tool()
def whiteboard_clear() -> str:
    """Wipe the whiteboard (keeps it open, same title), e.g. to start the next part of a lesson."""
    with _lock:
        BOARD["items"] = []
        _emit("clear")
    return "Board wiped."


@tool()
def whiteboard_close() -> str:
    """Close the whiteboard."""
    with _lock:
        BOARD["open"] = False
        _emit("close")
    return "Whiteboard closed."


def board_markdown() -> str:
    parts = [f"*{BOARD['subtitle']}*\n"] if BOARD["subtitle"] else []
    for it in BOARD["items"]:
        if it["kind"] == "md":
            parts.append((f"## {it['heading']}\n\n" if it["heading"] else "") + it["md"])
        else:
            parts.append(f'<div style="text-align:center">{it["svg"]}</div>'
                         + (f"\n\n*{it['caption']}*" if it.get("caption") else ""))
    return "\n\n".join(parts)


@tool()
def whiteboard_save(format: Literal["pdf", "docx", "md"] = "pdf") -> str:
    """Save everything on the whiteboard as study notes (PDF by default) in Documents/JARVIS.

    Args:
        format: pdf, docx or md. (Diagrams are kept in PDF and Markdown.)
    """
    from jarvis.tools.docs import create_document
    if not BOARD["items"]:
        return "The board is empty; nothing to save."
    return create_document(BOARD["title"] or "Whiteboard notes", board_markdown(), format)
