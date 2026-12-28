"""Unified source bundle: merge local `pdf.md` + `vocals.md`, falling back to MSQUIZ source text."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from mcp_server.msquiz_mcp import query_course_source_text
from pipeline.config import sources_dir


class NoSourcesError(RuntimeError):
    pass


@dataclass
class BundleInfo:
    path: Path
    pdf_chars: int
    vocal_chars: int
    pdf_origin: str  # "local" | "msquiz" | "none"
    vocal_origin: str  # "local" | "none"


def _msquiz_pdf_markdown(course_id: int, db_path: str | Path | None) -> str:
    source = query_course_source_text(course_id, db_path=db_path)
    if source.get("error"):
        raise NoSourcesError(source["error"])
    parts = []
    for doc in source["documents"]:
        if doc["is_active_source"] and doc["extraction_status"] == "EXTRACTED" and doc["extracted_text"].strip():
            parts.append(
                f'[PDF] source="{doc["file_name"]}" origin=MSQUIZ CourseSourceDocument pages={doc["page_count"]}\n\n'
                f'{doc["extracted_text"].strip()}'
            )
    return "\n\n---\n\n".join(parts)


def build_bundle(
    course_id: int,
    *,
    workspace_root: str | Path | None = None,
    db_path: str | Path | None = None,
    msquiz_fallback: bool = True,
) -> BundleInfo:
    """Write ``workspace/<id>/sources/bundle.md`` and return what went into it."""
    src_dir = sources_dir(course_id, workspace_root)
    src_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = src_dir / "pdf.md"
    vocal_path = src_dir / "vocals.md"

    pdf_text, pdf_origin = "", "none"
    if pdf_path.is_file() and pdf_path.read_text(encoding="utf-8").strip():
        pdf_text, pdf_origin = pdf_path.read_text(encoding="utf-8").strip(), "local"
    elif msquiz_fallback:
        pdf_text = _msquiz_pdf_markdown(course_id, db_path)
        if pdf_text:
            pdf_origin = "msquiz"

    vocal_text, vocal_origin = "", "none"
    if vocal_path.is_file() and vocal_path.read_text(encoding="utf-8").strip():
        vocal_text, vocal_origin = vocal_path.read_text(encoding="utf-8").strip(), "local"

    if not pdf_text and not vocal_text:
        raise NoSourcesError(
            f"No sources for course {course_id}: provide --pdf / --vocal, or extract a CourseSourceDocument in MSQUIZ."
        )

    sections = [
        f"# SOURCE BUNDLE — course {course_id}",
        "Provenance legend: `[PDF]` = faculty course document, `[VOCAL]` = professor voice-note transcript.",
    ]
    if pdf_text:
        sections.append(f"## [PDF] SOURCES\n\n{pdf_text}")
    if vocal_text:
        sections.append(f"## [VOCAL] SOURCES\n\n{vocal_text}")

    bundle_path = src_dir / "bundle.md"
    bundle_path.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return BundleInfo(bundle_path, len(pdf_text), len(vocal_text), pdf_origin, vocal_origin)
