"""Documents: write PDFs and Word files (shown in the HUD workspace), read PDFs, open the workspace.

PDFs are printed by Microsoft Edge from nicely styled HTML (no extra software); Word files use python-docx.
Everything is saved in Documents\\JARVIS.
"""

from __future__ import annotations

import html
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from jarvis.events import bus
from jarvis.tools.registry import tool

DOCS_DIR = Path.home() / "Documents" / "JARVIS"
PDF_CSS = """
body { font-family: 'Segoe UI', Calibri, sans-serif; color: #1b2430; line-height: 1.55; margin: 0; font-size: 11pt; }
.page { padding: 18mm 18mm 14mm; }
h1 { font-size: 24pt; margin: 0 0 4mm; color: #0b3954; border-bottom: 3px solid #45a5d6; padding-bottom: 3mm; }
h2 { font-size: 15pt; color: #0b3954; margin: 7mm 0 2mm; } h3 { font-size: 12.5pt; color: #155e86; margin: 5mm 0 1.5mm; }
p { margin: 0 0 2.5mm; } ul, ol { margin: 0 0 3mm 6mm; } li { margin: 0 0 1mm; }
code { background: #eef3f7; padding: 0 3px; border-radius: 3px; font-family: Consolas, monospace; font-size: 9.5pt; }
pre { background: #0f1b26; color: #e6f2fa; padding: 3mm; border-radius: 4px; font-size: 9pt; white-space: pre-wrap; }
table { border-collapse: collapse; width: 100%; margin: 2mm 0 4mm; font-size: 10pt; }
th { background: #0b3954; color: #fff; text-align: left; padding: 2mm; } td { border-bottom: 1px solid #d5dee6; padding: 2mm; }
blockquote { border-left: 3px solid #45a5d6; margin: 0 0 3mm; padding: 1mm 4mm; color: #47596b; background: #f3f8fb; }
.meta { color: #6a7d90; font-size: 9pt; margin-bottom: 6mm; }
"""


def _slug(title: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60] or "document"


def _unique(path: Path) -> Path:
    n, p = 2, path
    while p.exists():
        p = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return p


def md_to_html(md: str) -> str:
    import markdown
    return markdown.markdown(md, extensions=["tables", "fenced_code", "sane_lists"])


def _edge() -> str | None:
    from jarvis.hud.window import _edge as find_edge
    return find_edge()


def write_pdf(title: str, md: str, out: Path) -> None:
    from datetime import date
    body = md_to_html(md)
    if not md.lstrip().startswith("# "):
        body = f"<h1>{html.escape(title)}</h1>" + body
    page = (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title><style>{PDF_CSS}</style>"
            f"</head><body><div class='page'><div class='meta'>Prepared by J.A.R.V.I.S. · {date.today():%d %B %Y}</div>"
            f"{body}</div></body></html>")
    edge = _edge()
    if not edge:
        raise RuntimeError("Microsoft Edge wasn't found, so I can't print the PDF.")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "doc.html"
        src.write_text(page, encoding="utf-8")
        subprocess.run([edge, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", f"--print-to-pdf={out}",
                        f"--user-data-dir={Path(tmp) / 'profile'}", src.as_uri()], timeout=90,
                       capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not out.exists():
        raise RuntimeError("Edge didn't produce the PDF.")


def write_docx(title: str, md: str, out: Path) -> None:
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    doc.styles["Normal"].font.name, doc.styles["Normal"].font.size = "Calibri", Pt(11)
    if not md.lstrip().startswith("# "):
        doc.add_heading(title, 0)
    in_code, code = False, []
    for line in md.splitlines():
        if line.strip().startswith("```"):
            if in_code:
                p = doc.add_paragraph("\n".join(code))
                p.style = doc.styles["No Spacing"]
                for r in p.runs:
                    r.font.name = "Consolas"
                code = []
            in_code = not in_code
            continue
        if in_code:
            code.append(line)
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            doc.add_heading(m.group(2).strip(), 0 if len(m.group(1)) == 1 else len(m.group(1)) - 1)
        elif re.match(r"^\s*[-*]\s+", line):
            _rich(doc.add_paragraph(style="List Bullet"), re.sub(r"^\s*[-*]\s+", "", line))
        elif re.match(r"^\s*\d+[.)]\s+", line):
            _rich(doc.add_paragraph(style="List Number"), re.sub(r"^\s*\d+[.)]\s+", "", line))
        elif line.strip().startswith("|") and not re.match(r"^\s*\|?\s*:?-{2,}", line.strip().strip("|")):
            doc.add_paragraph(" · ".join(c.strip() for c in line.strip().strip("|").split("|")))
        elif line.strip() and not re.match(r"^\s*\|?\s*:?-{3,}", line):
            _rich(doc.add_paragraph(), line.strip())
    doc.save(out)


def _rich(p, text: str) -> None:
    """**bold** and *italic* inside a paragraph."""
    for part in re.split(r"(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)", text):
        if part.startswith("**") and part.endswith("**"):
            p.add_run(part[2:-2]).bold = True
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            p.add_run(part[1:-1]).italic = True
        elif part.startswith("`") and part.endswith("`"):
            p.add_run(part[1:-1]).font.name = "Consolas"
        elif part:
            p.add_run(part)


@tool()
def create_document(title: str, content_markdown: str, format: Literal["pdf", "docx", "md"] = "pdf") -> str:
    """Write a document (report, notes, letter, resume, study guide, plan...) and save it as a PDF, Word file or
    Markdown. It opens in the HUD workspace with a preview. Write the complete, polished content yourself.

    Args:
        title: Document title (also the file name).
        content_markdown: The full document in Markdown: headings, paragraphs, lists, tables.
        format: pdf, docx (Word) or md.
    """
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = _unique(DOCS_DIR / f"{_slug(title)}.{format}")
    try:
        if format == "pdf":
            write_pdf(title, content_markdown, out)
        elif format == "docx":
            write_docx(title, content_markdown, out)
        else:
            out.write_text(content_markdown, encoding="utf-8")
    except Exception as e:
        return f"Couldn't create the {format.upper()}: {e}"
    bus.emit("document", title=title, path=str(out), format=format, markdown=content_markdown[:60000])
    return f"Saved {out} ({out.stat().st_size // 1024} KB). It's open in the HUD workspace."


@tool()
def open_workspace() -> str:
    """Open the HUD workspace: a big chat + document panel where the user can type to JARVIS and see documents."""
    bus.emit("workspace_open")
    return "The workspace is open on the HUD."


@tool()
def read_pdf(path: str, start_page: int = 1, max_pages: int = 15) -> str:
    """Read the text of a PDF (notes, a textbook chapter, a paper) to answer questions, summarise or make a quiz.

    Args:
        path: Full path to the PDF (use find_files first if you only know the name).
        start_page: First page (1-based).
        max_pages: How many pages.
    """
    from pypdf import PdfReader
    p = Path(path.strip().strip('"')).expanduser()
    if not p.is_file():
        return f"{p} doesn't exist."
    reader = PdfReader(str(p))
    n = len(reader.pages)
    first = max(1, start_page)
    pages = range(first - 1, min(n, first - 1 + max(1, max_pages)))
    text = "\n\n".join(f"[page {i + 1}]\n{(reader.pages[i].extract_text() or '').strip()}" for i in pages)
    more = f"\n\n({n - pages.stop} more pages; ask for start_page={pages.stop + 1})" if pages.stop < n else ""
    return f"{p.name}: {n} pages\n\n{text[:60000]}{more}"
