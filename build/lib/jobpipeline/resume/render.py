"""Render a verified resume dict to a one-page PDF (plus a Markdown copy for quick review)."""
import re
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer, Table

_NAME = ParagraphStyle("name", fontName="Helvetica-Bold", fontSize=16, leading=19, alignment=TA_CENTER)
_CONTACT = ParagraphStyle("contact", fontName="Helvetica", fontSize=9, leading=11, alignment=TA_CENTER)
_SECTION = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=11, leading=13, spaceBefore=6)
_HEAD = ParagraphStyle("head", fontName="Helvetica-Bold", fontSize=10, leading=12)
_SUB = ParagraphStyle("sub", fontName="Helvetica-Oblique", fontSize=9.5, leading=11.5)
_DATES = ParagraphStyle("dates", fontName="Helvetica", fontSize=9.5, leading=12, alignment=2)
_BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=11.5)


def slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-") or "x"


def _p(text: str, style) -> Paragraph:
    return Paragraph(escape(text), style)


def pdf(resume: dict, contact: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=LETTER, leftMargin=0.6 * inch, rightMargin=0.6 * inch,
                            topMargin=0.5 * inch, bottomMargin=0.5 * inch,
                            title=f"Resume - {contact.get('Name', '')}".strip(" -"))
    width = doc.width - 12          # Frame pads 6pt on each side
    story = []
    if name := contact.get("Name"):
        story.append(_p(name, _NAME))
    rest = [v for k, v in contact.items() if k != "Name"]
    if rest:
        story.append(_p("  |  ".join(rest), _CONTACT))
    for s in resume["sections"]:
        story += [_p(s["title"].upper(), _SECTION),
                  HRFlowable(width="100%", thickness=0.6, spaceBefore=1, spaceAfter=3)]
        for e in s.get("entries") or []:
            if e.get("heading") or e.get("dates"):
                story.append(Table([[_p(e.get("heading", ""), _HEAD), _p(e.get("dates", ""), _DATES)]],
                                   colWidths=[width * 0.72, width * 0.28],
                                   style=[("LEFTPADDING", (0, 0), (-1, -1), 0),
                                          ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                          ("TOPPADDING", (0, 0), (-1, -1), 2),
                                          ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
            if e.get("subheading"):
                story.append(_p(e["subheading"], _SUB))
            bullets = [ListItem(_p(b["text"], _BODY), leftIndent=10) for b in e.get("bullets") or []]
            if bullets:
                story.append(ListFlowable(bullets, bulletType="bullet", start="•", leftIndent=10,
                                          bulletFontSize=8))
            story.append(Spacer(1, 3))
    doc.build(story)


def markdown(resume: dict, contact: dict) -> str:
    """Same content as the PDF, with each bullet's sources, for checking claims by eye."""
    out = [f"# {contact.get('Name', 'Resume')}", "  |  ".join(v for k, v in contact.items() if k != "Name"), ""]
    for s in resume["sections"]:
        out.append(f"## {s['title']}")
        for e in s.get("entries") or []:
            head = " — ".join(x for x in (e.get("heading"), e.get("subheading"), e.get("dates")) if x)
            if head:
                out.append(f"### {head}")
            out += [f"- {b['text']}  <!-- {', '.join(b.get('sources') or [])} -->" for b in e.get("bullets") or []]
        out.append("")
    return "\n".join(out)
