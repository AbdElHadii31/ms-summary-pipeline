"""Deterministic Jinja2 HTML and Playwright A4 PDF renderer.

CLI usage:
    python -m renderer.render <input.json> --html out.html --pdf out.pdf [--final-student]
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from pydantic import ValidationError

from schema.blocks import (
    CourseSummaryDocument,
    KeyPointsBlock,
    MindmapNode,
    OverviewMindmap,
    QcmTrapBlock,
)

RENDERER_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = RENDERER_DIR / "templates"
ASSETS_DIR = RENDERER_DIR / "assets"
DEFAULT_TEMPLATE_NAME = "course.html.j2"
DEFAULT_LOGO_PATH = ASSETS_DIR / "ms_summaries_mark.png"

PDF_MARGINS: dict[str, str] = {
    "top": "18mm",
    "bottom": "20mm",
    "left": "13mm",
    "right": "13mm",
}

_SCRIPT_CLOSE_RE = re.compile(r"</script", re.IGNORECASE)

# Matches **bold** on the *already HTML-escaped* string. The (?=\S)/(?<=\S)
# guards avoid touching stray "**" or "2 ** 3"-style fragments with padding spaces.
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)

# Only web-font hosts may be reached during PDF export; every other remote
# request (e.g. the Markmap CDN, only useful for the interactive screen view)
# is aborted so print output stays fast and reproducible.
_PDF_ALLOWED_HOSTS = frozenset({"fonts.googleapis.com", "fonts.gstatic.com"})


def inline_fmt(value: Any) -> Markup:
    """Safe inline formatting filter: escape everything first, then allow ONLY ``**bold**``.

    1. The raw input is HTML-escaped (``<``, ``>``, ``&``, quotes) => zero XSS surface.
    2. Only ``**text**`` is then converted to ``<strong>text</strong>``.
    Arrows (→ ↓ ↑), accents and other Unicode pass through untouched.
    """
    if value is None:
        return Markup("")
    escaped = str(escape(str(value)))
    return Markup(_BOLD_RE.sub(r"<strong>\1</strong>", escaped))


def load_logo_data_uri(logo_path: str | Path = DEFAULT_LOGO_PATH) -> str | None:
    """Read the transparent PNG emblem and encode it as a self-contained base64 data URI.

    Returns ``None`` gracefully if the asset file is missing.
    """
    path = Path(logo_path)
    if not path.is_file():
        return None
    raw = path.read_bytes()
    if not raw:
        return None
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _truncate(text: str, max_len: int) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def build_pdf_header_template(doc: CourseSummaryDocument | None = None) -> str:
    """Build the inline-styled Playwright running header HTML (escaped for safety)."""
    year_upper = html_lib.escape(doc.year.upper(), quote=True) if doc else ""
    module_safe = html_lib.escape(_truncate(doc.module, 36), quote=True) if doc else ""
    title_safe = html_lib.escape(_truncate(doc.title, 56), quote=True) if doc else ""

    left_meta = f"&nbsp;·&nbsp;{year_upper}" if year_upper else ""
    right_parts = [part for part in (module_safe, title_safe) if part]
    right_text = " — ".join(right_parts)

    return (
        "<div style=\""
        "width:100%;box-sizing:border-box;padding:0 13mm;"
        "font-family:'Plus Jakarta Sans',Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "-webkit-print-color-adjust:exact;print-color-adjust:exact;"
        "\">"
        "<div style=\""
        "display:flex;justify-content:space-between;align-items:center;gap:12px;"
        "font-size:7.5px;line-height:1.2;color:#64748b;"
        "border-bottom:0.75px solid #dbe4f0;padding-bottom:4px;"
        "\">"
        "<div style=\"display:flex;align-items:center;white-space:nowrap;\">"
        "<span style=\""
        "display:inline-block;width:18px;height:1.5px;background:#164ea6;"
        "border-radius:1px;margin-right:6px;"
        "\"></span>"
        "<strong style=\"color:#0d2f6b;font-weight:800;letter-spacing:0.08em;\">MS SUMMARIES</strong>"
        f"<span style=\"letter-spacing:0.05em;\">{left_meta}</span>"
        "</div>"
        f"<div style=\"overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right;\">{right_text}</div>"
        "</div>"
        "</div>"
    )


def build_pdf_footer_template(doc: CourseSummaryDocument | None = None) -> str:
    """Build the inline-styled Playwright architectural lined footer with Page X / Y pill."""
    module_safe = html_lib.escape(_truncate(doc.module, 42), quote=True) if doc else "Synthèse médicale"

    return (
        "<div style=\""
        "width:100%;box-sizing:border-box;padding:0 13mm;"
        "font-family:'Plus Jakarta Sans',Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "-webkit-print-color-adjust:exact;print-color-adjust:exact;"
        "\">"
        # Architectural two-line framed rule along top of footer
        "<div style=\"position:relative;width:100%;\">"
        "<div style=\"height:1px;background:#cbd5e1;width:100%;\"></div>"
        "<div style=\"height:2px;width:68px;background:#164ea6;margin-top:-1.5px;border-radius:1px;\"></div>"
        "<div style=\"height:0.75px;background:#dbe4f0;width:100%;margin-top:2px;\"></div>"
        "</div>"
        # Footer metadata row
        "<div style=\""
        "display:flex;justify-content:space-between;align-items:center;gap:10px;"
        "padding-top:5px;font-size:8px;line-height:1.2;color:#475569;"
        "\">"
        "<div style=\"display:flex;align-items:center;white-space:nowrap;\">"
        "<span style=\""
        "display:inline-block;width:5px;height:5px;border-radius:50%;"
        "background:#164ea6;margin-right:5px;"
        "\"></span>"
        "<strong style=\"color:#0d2f6b;font-weight:800;letter-spacing:0.06em;\">MS SUMMARIES</strong>"
        "<span style=\"color:#64748b;\">&nbsp;·&nbsp;Fiche de synthèse</span>"
        "</div>"
        f"<div style=\"color:#64748b;font-size:7.5px;letter-spacing:0.02em;text-align:center;\">{module_safe}</div>"
        "<div style=\""
        "background:#edf3fc;color:#0d2f6b;border:1px solid #bfdbfe;"
        "padding:1.5px 8px;border-radius:999px;font-weight:700;font-size:7.5px;white-space:nowrap;"
        "\">"
        "Page <span class=\"pageNumber\"></span> / <span class=\"totalPages\"></span>"
        "</div>"
        "</div>"
        "</div>"
    )


def _node_to_markdown_lines(node: MindmapNode, depth: int) -> list[str]:
    prefix = "#" * depth
    lines = [f"{prefix} {node.label}"]
    for child in node.children:
        lines.extend(_node_to_markdown_lines(child, depth + 1))
    return lines


def mindmap_to_markdown(mindmap: OverviewMindmap) -> str:
    """Serialize an OverviewMindmap into heading-level Markdown for Markmap."""
    return "\n".join(_node_to_markdown_lines(mindmap.root, depth=1))


def _compute_document_stats(doc: CourseSummaryDocument) -> dict[str, int]:
    high_yield_count = 0
    trap_count = 0
    for section in doc.sections:
        for block in section.blocks:
            if isinstance(block, KeyPointsBlock):
                high_yield_count += sum(1 for item in block.items if item.is_qcm_high_yield)
            elif isinstance(block, QcmTrapBlock):
                trap_count += 1
    return {
        "high_yield_count": high_yield_count,
        "trap_count": trap_count,
    }


def _build_jinja_env(templates_dir: Path = TEMPLATES_DIR) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(enabled_extensions=("html", "j2", "xml")),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["inline_fmt"] = inline_fmt
    return env


def load_and_validate_document(json_path: str | Path) -> CourseSummaryDocument:
    """Read a JSON file and strictly validate it against CourseSummaryDocument."""
    path = Path(json_path)
    raw_text = path.read_text(encoding="utf-8")
    return CourseSummaryDocument.model_validate_json(raw_text)


def render_html(
    doc: CourseSummaryDocument,
    template_name: str = DEFAULT_TEMPLATE_NAME,
    templates_dir: Path = TEMPLATES_DIR,
    final_student: bool = False,
    logo_path: str | Path = DEFAULT_LOGO_PATH,
) -> str:
    """Render a validated CourseSummaryDocument into deterministic HTML.

    ``final_student=True`` hides editorial placeholders (``NEEDS_MANUAL_IMAGE``).
    """
    env = _build_jinja_env(templates_dir)
    template = env.get_template(template_name)

    mindmap_md = mindmap_to_markdown(doc.overview_mindmap)
    # Prevent closing the enclosing <script type="text/template"> tag while
    # keeping literal French apostrophes and accents intact for Markmap.
    mindmap_md_safe = _SCRIPT_CLOSE_RE.sub(r"<\/script", mindmap_md)

    return template.render(
        doc=doc,
        stats=_compute_document_stats(doc),
        mindmap_markdown=mindmap_md,
        mindmap_markdown_safe=mindmap_md_safe,
        final_student=final_student,
        logo_data_uri=load_logo_data_uri(logo_path),
    )


def _find_system_chromium() -> str | None:
    """Return path to a locally installed Chromium/Chrome binary if present."""
    for candidate in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
    ):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _launch_chromium(playwright_instance: Any) -> Any:
    """Launch Playwright Chromium, falling back to system Chrome if bundled binary is absent."""
    try:
        return playwright_instance.chromium.launch(headless=True)
    except Exception as bundled_err:
        system_chrome = _find_system_chromium()
        if system_chrome:
            return playwright_instance.chromium.launch(
                headless=True,
                executable_path=system_chrome,
            )
        raise RuntimeError(
            "Unable to launch Chromium via Playwright. Run 'playwright install chromium' "
            "or install Google Chrome / Chromium on this system."
        ) from bundled_err


def _route_pdf_requests(route: Any) -> None:
    """Allow web-font hosts only; abort every other remote request."""
    host = (urlparse(route.request.url).hostname or "").lower()
    if host in _PDF_ALLOWED_HOSTS:
        route.continue_()
    else:
        route.abort()


def _export_pdf(
    page: Any,
    output_path: Path,
    doc: CourseSummaryDocument | None = None,
) -> None:
    page.emulate_media(media="print")
    # Give web fonts a short, bounded window to load; silently fall back to the
    # system sans stack when offline.
    try:
        page.evaluate(
            "Promise.race([document.fonts.ready, new Promise(r => setTimeout(r, 4000))])"
        )
    except Exception:
        pass
    page.pdf(
        path=str(output_path),
        format="A4",
        print_background=True,
        display_header_footer=True,
        header_template=build_pdf_header_template(doc),
        footer_template=build_pdf_footer_template(doc),
        margin=PDF_MARGINS,
    )


def render_pdf(
    html_content: str,
    pdf_path: str | Path,
    base_dir: Path | None = None,
    doc: CourseSummaryDocument | None = None,
) -> Path:
    """Export rendered HTML to a print-ready A4 PDF via headless Chromium.

    Remote requests other than web fonts are aborted during PDF generation so
    print rendering never stalls on the interactive-only Markmap CDN script.
    """
    from playwright.sync_api import sync_playwright

    output_path = Path(pdf_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = _launch_chromium(p)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.route(re.compile(r"^https?://"), _route_pdf_requests)

            if base_dir is not None:
                # file:// loading resolves relative curated_image paths cleanly.
                temp_html = output_path.parent / f".{output_path.stem}.render_tmp.html"
                temp_html.write_text(html_content, encoding="utf-8")
                try:
                    page.goto(temp_html.as_uri(), wait_until="load")
                    _export_pdf(page, output_path, doc=doc)
                finally:
                    temp_html.unlink(missing_ok=True)
            else:
                page.set_content(html_content, wait_until="load")
                _export_pdf(page, output_path, doc=doc)
        finally:
            browser.close()

    return output_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m renderer.render",
        description="Validate a CourseSummaryDocument JSON and render interactive HTML and/or A4 PDF.",
    )
    parser.add_argument(
        "input_json",
        type=Path,
        help="Path to the CourseSummaryDocument JSON file.",
    )
    parser.add_argument(
        "--html",
        dest="html_out",
        type=Path,
        default=None,
        help="Output path for the interactive HTML file.",
    )
    parser.add_argument(
        "--pdf",
        dest="pdf_out",
        type=Path,
        default=None,
        help="Output path for the print-ready A4 PDF file.",
    )
    parser.add_argument(
        "--final-student",
        action="store_true",
        help="Student-ready output: hide editorial placeholders such as NEEDS_MANUAL_IMAGE notes.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate the input JSON against schema/blocks.py without rendering files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not args.validate_only and args.html_out is None and args.pdf_out is None:
        parser.error("Specify at least one of --html, --pdf, or --validate-only.")

    if not args.input_json.exists():
        print(f"Error: Input file not found: {args.input_json}", file=sys.stderr)
        return 1

    try:
        doc = load_and_validate_document(args.input_json)
    except ValidationError as exc:
        print(f"Schema validation failed for {args.input_json}:\n{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Failed to read or parse {args.input_json}: {exc}", file=sys.stderr)
        return 1

    if args.validate_only:
        print(f"OK: {args.input_json} is a valid CourseSummaryDocument (course_id={doc.course_id}).")
        return 0

    html_content = render_html(doc, final_student=args.final_student)

    if args.html_out is not None:
        args.html_out.parent.mkdir(parents=True, exist_ok=True)
        args.html_out.write_text(html_content, encoding="utf-8")
        print(f"HTML written: {args.html_out.resolve()}")

    if args.pdf_out is not None:
        base_dir = args.html_out.parent if args.html_out is not None else args.input_json.parent
        written_pdf = render_pdf(html_content, args.pdf_out, base_dir=base_dir, doc=doc)
        print(f"PDF written:  {written_pdf}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
