"""Deterministic Jinja2 HTML and Playwright A4 PDF renderer for CourseSummaryDocument."""

__all__ = [
    "build_pdf_footer_template",
    "build_pdf_header_template",
    "inline_fmt",
    "load_and_validate_document",
    "load_logo_data_uri",
    "mindmap_to_markdown",
    "render_html",
    "render_pdf",
]


def __getattr__(name: str):
    if name in __all__:
        from renderer import render

        return getattr(render, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
