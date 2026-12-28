"""Tests for the safe inline formatter and the editorial template behaviours."""

from __future__ import annotations

import json

from renderer.render import inline_fmt, render_html
from schema.blocks import CourseSummaryDocument
from tests.test_renderer import _fixture_payload


def test_inline_fmt_converts_only_bold() -> None:
    assert str(inline_fmt("**TDM** examen de référence")) == "<strong>TDM</strong> examen de référence"
    assert str(inline_fmt("**A** et **B**")) == "<strong>A</strong> et <strong>B</strong>"
    # Single asterisks / unbalanced markers stay literal
    assert str(inline_fmt("*italique* et ** seul")) == "*italique* et ** seul"


def test_inline_fmt_escapes_before_formatting() -> None:
    out = str(inline_fmt("**<script>alert(1)</script>** <img src=x onerror=y>"))
    assert "<script>" not in out and "<img" not in out
    assert out.startswith("<strong>&lt;script&gt;alert(1)&lt;/script&gt;</strong>")
    assert "&lt;img src=x onerror=y&gt;" in out
    # Quotes escaped too (no attribute-breaking)
    assert '"' not in str(inline_fmt('"quoted"'))


def test_inline_fmt_preserves_arrows_and_unicode() -> None:
    text = "↓ retour veineux → ↓ débit ↑ PIC · éàç **OUI**"
    out = str(inline_fmt(text))
    for token in ("↓", "→", "↑", "éàç", "<strong>OUI</strong>"):
        assert token in out
    assert str(inline_fmt(None)) == ""


def _doc_with_bold() -> CourseSummaryDocument:
    payload = _fixture_payload()
    payload["sections"][0]["blocks"][0]["items"][0]["text"] = "**Lead-in** : seuil **90–95%** → ok"
    return CourseSummaryDocument.model_validate(payload)


def test_template_applies_inline_fmt_and_hides_debug_clutter() -> None:
    html = render_html(_doc_with_bold())
    assert "<strong>Lead-in</strong> : seuil <strong>90–95%</strong> → ok" in html

    # Debug clutter is gone from the visible student view
    for gone in ("Basculer vue", "stats-legend", "pill-id", "MSQUIZ #", "src-badge", "qid-chip"):
        assert gone not in html

    # Provenance lives only in data-* attributes
    assert 'data-sources="PDF QCM"' in html
    assert 'data-qids="Q#15507"' in html
    assert 'id="theme-toggle"' in html


def test_final_student_hides_manual_image_placeholder() -> None:
    doc = CourseSummaryDocument.model_validate(_fixture_payload())
    assert "NEEDS_MANUAL_IMAGE" in render_html(doc)
    assert "fig-note" in render_html(doc)
    final = render_html(doc, final_student=True)
    assert 'data-status="NEEDS_MANUAL_IMAGE"' not in final
    assert "Figure à insérer" not in final
    json.dumps(_fixture_payload())  # fixture untouched
