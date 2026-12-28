"""Tests for deterministic Jinja2 HTML and Playwright A4 PDF rendering."""

from __future__ import annotations

import json
from pathlib import Path

from renderer.render import (
    DEFAULT_LOGO_PATH,
    build_pdf_footer_template,
    build_pdf_header_template,
    load_and_validate_document,
    load_logo_data_uri,
    main as render_cli_main,
    mindmap_to_markdown,
    render_html,
    render_pdf,
)


def _fixture_payload() -> dict:
    return {
        "course_id": 692,
        "module": "Unité Gastrologie",
        "title": "L'occlusion intestinale",
        "year": "3ème Année",
        "overview_mindmap": {
            "root": {
                "label": "Occlusion intestinale aiguë",
                "children": [
                    {
                        "label": "Mécanismes",
                        "children": [
                            {"label": "Obstruction simple"},
                            {"label": "Strangulation vasculaire"},
                            {"label": "Iléus fonctionnel"},
                        ],
                    },
                    {
                        "label": "Diagnostic & PEC",
                        "children": [
                            {"label": "TDM de référence"},
                            {"label": "Aspiration + remplissage"},
                            {"label": "Chirurgie si strangulation"},
                        ],
                    },
                ],
            }
        },
        "sections": [
            {
                "heading": "Physiopathologie et Classification",
                "blocks": [
                    {
                        "type": "key_points",
                        "title": "Points essentiels",
                        "items": [
                            {
                                "text": "L'occlusion mécanique représente 90 à 95% des cas ; l'occlusion fonctionnelle 5 à 10%.",
                                "is_qcm_high_yield": True,
                                "sources": ["PDF", "QCM"],
                            },
                            {
                                "text": "Test échappement HTML strict <script>alert(1)</script>.",
                                "is_qcm_high_yield": False,
                                "sources": ["PDF"],
                            },
                        ],
                    },
                    {
                        "type": "comparison_table",
                        "title": "Grêle vs Côlon",
                        "headers": ["Paramètre", "Intestin grêle", "Côlon"],
                        "rows": [
                            ["Niveaux hydro-aériques", "Centraux, plus larges que hauts", "Périphériques, plus hauts que larges"],
                            ["Fréquence", "3 à 4 fois plus fréquente", "Moins fréquente"],
                        ],
                    },
                ],
            },
            {
                "heading": "Conduite à Tenir & Pièges QCM",
                "blocks": [
                    {
                        "type": "clinical_algorithm",
                        "title": "Prise en charge d'une OIA",
                        "steps": [
                            {
                                "step_id": "E1",
                                "label": "Rechercher les signes de gravité",
                                "condition": "Défense, choc, hyperlactatémie ou strangulation ?",
                                "action": "Appel chirurgical immédiat sans retarder l'intervention.",
                                "yes_next": "Chirurgie urgente après courte réanimation",
                                "no_next": "E2",
                                "is_urgent": True,
                            },
                            {
                                "step_id": "E2",
                                "label": "Mesures médicales initiales",
                                "action": "Aspiration gastrique, remplissage hydro-électrolytique, TDM abdomino-pelvienne.",
                            },
                        ],
                    },
                    {
                        "type": "vocal_callout",
                        "speaker_note": "Ne jamais retarder une chirurgie de strangulation pour un bilan prolongé.",
                        "emphasis": "Rappel oral clé",
                    },
                    {
                        "type": "qcm_trap",
                        "trap": "Classer l'insuffisance respiratoire de l'OIA comme un trouble ventilatoire obstructif.",
                        "reflex": "Le météorisme refoule le diaphragme : c'est une insuffisance respiratoire RESTRICTIVE.",
                        "source_question_ids": [15507],
                    },
                    {
                        "type": "curated_image",
                        "file_path": None,
                        "caption": "ASP debout montrant des niveaux hydro-aériques centraux en arceau.",
                        "source": "Cours 4-occlusion intestinale aigue.pdf",
                        "status": "NEEDS_MANUAL_IMAGE",
                    },
                ],
            },
        ],
    }


def test_render_html_and_pdf_from_fixture(tmp_path: Path) -> None:
    input_json = tmp_path / "fixture.json"
    input_json.write_text(json.dumps(_fixture_payload(), ensure_ascii=False), encoding="utf-8")

    doc = load_and_validate_document(input_json)
    md = mindmap_to_markdown(doc.overview_mindmap)
    assert "# Occlusion intestinale aiguë" in md
    assert "## Mécanismes" in md
    assert "### Strangulation vasculaire" in md

    html = render_html(doc)

    # Interactive screen Markmap + Print CSS Flexbox tree in single template
    assert "markmap-autoloader" in html
    assert "mindmap-screen-panel" in html
    assert "mindmap-print-panel" in html
    assert "@media print" in html
    assert "mm-tree" in html

    # All UI block elements present
    assert "★ QCM" in html
    assert "NEEDS_MANUAL_IMAGE" in html
    assert "Q#15507" in html
    assert "Rappel oral clé" in html
    assert "Obstruction" not in html or "Grêle vs Côlon" in html

    # Strict auto-escaping of untrusted HTML tags inside JSON text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    # Non-empty valid A4 PDF via headless Chromium
    pdf_path = tmp_path / "fixture.pdf"
    written = render_pdf(html, pdf_path)
    assert written.is_file()
    pdf_bytes = written.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 10_000


def test_renderer_cli_end_to_end_and_validation_failure(tmp_path: Path) -> None:
    valid_json = tmp_path / "valid.json"
    valid_json.write_text(json.dumps(_fixture_payload(), ensure_ascii=False), encoding="utf-8")

    html_out = tmp_path / "out.html"
    pdf_out = tmp_path / "out.pdf"

    exit_code = render_cli_main([str(valid_json), "--html", str(html_out), "--pdf", str(pdf_out)])
    assert exit_code == 0
    assert html_out.is_file() and html_out.stat().st_size > 5_000
    assert pdf_out.is_file() and pdf_out.read_bytes().startswith(b"%PDF-")

    # Invalid JSON (4-level mindmap) must fail cleanly before rendering
    bad_payload = _fixture_payload()
    bad_payload["overview_mindmap"]["root"]["children"][0]["children"][0]["children"] = [
        {"label": "Trop profond"}
    ]
    bad_json = tmp_path / "bad.json"
    bad_json.write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")

    bad_html = tmp_path / "bad.html"
    bad_exit = render_cli_main([str(bad_json), "--html", str(bad_html)])
    assert bad_exit == 1
    assert not bad_html.exists()


def test_logo_emblem_is_valid_rgba_png_and_embedded_in_html(tmp_path: Path) -> None:
    from PIL import Image

    assert DEFAULT_LOGO_PATH.is_file()
    with Image.open(DEFAULT_LOGO_PATH) as im:
        assert im.mode == "RGBA"
        assert 150 <= im.height <= 170
        alpha_band = im.getchannel("A")
        alpha_pixels = list(
            alpha_band.get_flattened_data()
            if hasattr(alpha_band, "get_flattened_data")
            else alpha_band.getdata()
        )
        assert any(a == 0 for a in alpha_pixels), "Emblem PNG should have transparent background pixels"
        assert any(a == 255 for a in alpha_pixels), "Emblem PNG should have opaque foreground pixels"

    data_uri = load_logo_data_uri(DEFAULT_LOGO_PATH)
    assert data_uri is not None and data_uri.startswith("data:image/png;base64,")

    # Missing logo path is handled gracefully
    assert load_logo_data_uri(tmp_path / "does_not_exist.png") is None

    payload = _fixture_payload()
    input_json = tmp_path / "doc.json"
    input_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    doc = load_and_validate_document(input_json)

    html_with_logo = render_html(doc)
    assert data_uri in html_with_logo
    assert 'class="brand-mark"' in html_with_logo
    assert "MS SUMMARIES" in html_with_logo
    assert "screen-footer" in html_with_logo

    html_without_logo = render_html(doc, logo_path=tmp_path / "missing.png")
    assert 'class="brand-mark"' not in html_without_logo


def test_pdf_header_and_footer_templates_escape_apostrophes_and_include_page_counters(
    tmp_path: Path,
) -> None:
    payload = _fixture_payload()
    payload["title"] = "L'occlusion & l'ischémie <aiguë>"
    payload["module"] = "Hépato-Gastro 'Unité'"
    input_json = tmp_path / "doc.json"
    input_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    doc = load_and_validate_document(input_json)

    header = build_pdf_header_template(doc)
    footer = build_pdf_footer_template(doc)

    # Apostrophes and HTML characters safely escaped
    assert "L&#x27;occlusion" in header
    assert "&lt;aiguë&gt;" in header
    assert "<aiguë>" not in header
    assert "MS SUMMARIES" in header

    assert "&#x27;Unité&#x27;" in footer
    assert "MS SUMMARIES" in footer
    assert 'class="pageNumber"' in footer
    assert 'class="totalPages"' in footer

    # Full PDF export with running header/footer succeeds
    html = render_html(doc)
    pdf_path = render_pdf(html, tmp_path / "branded.pdf", doc=doc)
    assert pdf_path.is_file()
    pdf_bytes = pdf_path.read_bytes()
    assert pdf_bytes.startswith(b"%PDF-") and len(pdf_bytes) > 10_000
