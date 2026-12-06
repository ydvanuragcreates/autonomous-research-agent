"""Report export: Markdown → standalone HTML or PDF (architecture §3, report download).

The report text is built from web content, so the export treats it as untrusted:
- raw HTML in the Markdown is escaped, never passed through (`html=False`);
- images are not rendered at all: an `![](https://...)` an injected page smuggled into a finding would
  otherwise be fetched by the PDF renderer, or by the reader's browser (a tracking beacon);
- links keep markdown-it's scheme check (no `javascript:`, `data:`, `file:`), and get
  `rel="noopener noreferrer nofollow"`;
- the HTML document carries a Content-Security-Policy that forbids scripts, remote styles and images.

PDF needs a Unicode TrueType font. `REPORT_PDF_FONT_DIR`, then DejaVu (Linux, the Docker image) and
Arial (Windows) are tried; without one, the PDF uses a core font and characters outside Latin-1 are
replaced, which the document says on its first page.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from fpdf import FPDF
from fpdf.fonts import TextStyle
from markdown_it import MarkdownIt

from app.core.logging import get_logger

log = get_logger(__name__)
logging.getLogger("fontTools").setLevel(logging.ERROR)  # font subsetting notes, not problems

HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; base-uri 'none'; form-action 'none'"
)

HTML_STYLE = """
body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; line-height: 1.6;
       max-width: 52rem; margin: 2rem auto; padding: 0 1.25rem; color: #1f2937; }
h1, h2, h3 { line-height: 1.25; color: #111827; } h1 { font-size: 1.9rem; }
h2 { margin-top: 2rem; border-bottom: 1px solid #e5e7eb; padding-bottom: .25rem; }
a { color: #1d4ed8; word-break: break-word; }
table { border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: .95rem; }
th, td { border: 1px solid #d1d5db; padding: .4rem .6rem; text-align: left; vertical-align: top; }
th { background: #f3f4f6; } code { background: #f3f4f6; padding: .1rem .3rem; border-radius: 3px; }
pre { background: #f3f4f6; padding: .75rem; overflow-x: auto; }
blockquote { border-left: 4px solid #d1d5db; margin: 1rem 0; padding: .1rem 1rem; color: #4b5563; }
.meta { color: #6b7280; font-size: .85rem; border-top: 1px solid #e5e7eb; margin-top: 3rem; padding-top: 1rem; }
.warning { background: #fffbeb; border: 1px solid #fcd34d; padding: .6rem .9rem; border-radius: 4px; }
"""


@dataclass(frozen=True)
class ExportMeta:
    run_id: str
    generated_at: datetime
    is_partial: bool = False
    warnings: tuple[str, ...] = ()


def _markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
    md.enable("table")
    md.disable("image")  # see module docstring: never fetch or show remote images

    def link_open(self: Any, tokens: Any, idx: int, options: Any, env: Any) -> str:
        tokens[idx].attrSet("rel", "noopener noreferrer nofollow")
        return str(self.renderToken(tokens, idx, options, env))

    md.add_render_rule("link_open", link_open)
    return md


def markdown_to_html_fragment(markdown: str) -> str:
    return str(_markdown().render(markdown))


def report_title(markdown: str) -> str:
    match = re.search(r"^#\s+(.+)$", markdown, flags=re.MULTILINE)
    return match.group(1).strip()[:200] if match else "Research report"


def _notes(meta: ExportMeta) -> list[str]:
    notes = []
    if meta.is_partial:
        notes.append("This report is partial: the run stopped before its research was complete.")
    notes.extend(meta.warnings)
    return notes


def to_html(markdown: str, meta: ExportMeta) -> str:
    title = html.escape(report_title(markdown))
    notes = "".join(f'<p class="warning">{html.escape(n)}</p>' for n in _notes(meta))
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{HTML_CSP}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta name="referrer" content="no-referrer"><title>{title}</title>'
        f"<style>{HTML_STYLE}</style></head><body>"
        f"{notes}{markdown_to_html_fragment(markdown)}"
        f'<p class="meta">Run {html.escape(meta.run_id)} · generated '
        f"{html.escape(meta.generated_at.strftime('%Y-%m-%d %H:%M UTC'))} by the Autonomous Research &amp; "
        "Execution Agent. Findings cite their sources; check them before relying on this report.</p>"
        "</body></html>\n"
    )


# ---- PDF -----------------------------------------------------------------------------------------

FONT_CANDIDATES: tuple[tuple[str, str, str, str, str], ...] = (
    # directory, regular, bold, italic, bold italic
    (
        "/usr/share/fonts/truetype/dejavu",
        "DejaVuSans.ttf",
        "DejaVuSans-Bold.ttf",
        "DejaVuSans-Oblique.ttf",
        "DejaVuSans-BoldOblique.ttf",
    ),
    ("C:/Windows/Fonts", "arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
)
MONO_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("/usr/share/fonts/truetype/dejavu", "DejaVuSansMono.ttf"),
    ("C:/Windows/Fonts", "consola.ttf"),
)


@dataclass(frozen=True)
class PdfFonts:
    regular: Path
    bold: Path
    italic: Path
    bold_italic: Path
    mono: Path | None


def find_fonts(font_dir: Path | None = None) -> PdfFonts | None:
    candidates = list(FONT_CANDIDATES)
    if font_dir is not None:  # a configured directory with DejaVu file names comes first
        candidates.insert(0, (str(font_dir), *FONT_CANDIDATES[0][1:]))
    for directory, *names in candidates:
        paths = [Path(directory) / n for n in names]
        if all(p.is_file() for p in paths):
            mono_dirs = ([(str(font_dir), "DejaVuSansMono.ttf")] if font_dir else []) + list(MONO_CANDIDATES)
            mono = next((Path(d) / n for d, n in mono_dirs if (Path(d) / n).is_file()), None)
            regular, bold, italic, bold_italic = paths
            return PdfFonts(regular, bold, italic, bold_italic, mono)
    return None


INK = (17, 24, 39)


class _ReportPDF(FPDF):
    footer_text = ""
    footer_font = "helvetica"

    def footer(self) -> None:
        self.set_y(-12)
        self.set_font(self.footer_font, size=8)
        self.set_text_color(120, 120, 120)
        self.cell(0, 8, f"{self.footer_text}  ·  page {self.page_no()}/{{nb}}", align="C")


def _latin1(text: str) -> str:
    return text.encode("latin-1", "replace").decode("latin-1")


def to_pdf(markdown: str, meta: ExportMeta, *, fonts: PdfFonts | None = None) -> bytes:
    notes = _notes(meta)
    pdf = _ReportPDF(format="A4")
    pdf.set_title(report_title(markdown) if fonts else _latin1(report_title(markdown)))
    pdf.set_creator("Autonomous Research & Execution Agent")
    pdf.set_margins(18, 16, 18)
    pdf.set_auto_page_break(auto=True, margin=18)
    family, mono = "helvetica", "courier"
    if fonts is not None:
        family = "body"
        pdf.add_font(family, "", str(fonts.regular))
        pdf.add_font(family, "B", str(fonts.bold))
        pdf.add_font(family, "I", str(fonts.italic))
        pdf.add_font(family, "BI", str(fonts.bold_italic))
        mono = family
        if fonts.mono is not None:
            mono = "mono"
            pdf.add_font(mono, "", str(fonts.mono))
    else:
        notes.insert(0, "No Unicode font was available: characters outside Latin-1 are shown as '?'.")
        markdown = _latin1(markdown)
        notes = [_latin1(n) for n in notes]
    pdf.footer_font = family
    pdf.footer_text = f"Run {meta.run_id[:12]} · {meta.generated_at.strftime('%Y-%m-%d %H:%M UTC')}"
    pdf.add_page()
    body = "".join(f"<p><i>{html.escape(n)}</i></p>" for n in notes) + markdown_to_html_fragment(markdown)
    pdf.write_html(
        body,
        font_family=family,
        tag_styles={
            "h1": TextStyle(
                font_family=family, font_style="B", font_size_pt=20, color=INK, t_margin=0.4, b_margin=0.5
            ),
            "h2": TextStyle(
                font_family=family, font_style="B", font_size_pt=15, color=INK, t_margin=1.0, b_margin=0.35
            ),
            "h3": TextStyle(
                font_family=family, font_style="B", font_size_pt=12.5, color=INK, t_margin=0.8, b_margin=0.3
            ),
            "blockquote": TextStyle(font_family=family, font_style="I", color=(75, 85, 99), l_margin=8),
            "code": TextStyle(font_family=mono, color=(55, 65, 81)),
            "pre": TextStyle(font_family=mono, color=(55, 65, 81)),
        },
        li_prefix_color=(75, 85, 99),
        warn_on_tags_not_matching=False,
    )
    return bytes(pdf.output())
