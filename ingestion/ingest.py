"""Worker 1 CLI: ingest PDF (Datalab) and/or vocal notes, then build `sources/bundle.md`.

Examples:
    python -m ingestion.ingest --course-id 692                         # MSQUIZ fallback only
    python -m ingestion.ingest --course-id 692 --pdf cours.pdf --mode fast
    python -m ingestion.ingest --course-id 692 --vocal note1.ogg note2.m4a
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

from ingestion.bundle import BundleInfo, NoSourcesError, build_bundle
from ingestion.datalab_client import ConvertResult, DatalabClient, DatalabError
from ingestion.vocal_transcribe import (
    Transcriber,
    TranscriptionError,
    pick_transcriber,
    transcribe_files,
    write_vocals_md,
)
from pipeline.config import (
    MissingConfigError,
    cache_dir,
    get_env,
    load_env,
    raw_images_dir,
    sources_dir,
)

# Datalab paginate_output separators look like "{0}------------------------------------------------"
# (page index is 0-based).
_PAGE_MARKER_RE = re.compile(r"^\{(\d+)\}-{10,}\s*$", re.MULTILINE)


def format_pdf_markdown(result: ConvertResult, pdf_path: Path) -> str:
    """Prefix the OCR Markdown with a `[PDF]` provenance header and `[PDF p.N]` page markers."""
    header = (
        f'[PDF] source="{pdf_path.name}" sha256={result.sha256[:12]} datalab_mode={result.mode} '
        f"pages={result.page_count if result.page_count is not None else '?'} cached={str(result.cached).lower()}"
    )
    body = _PAGE_MARKER_RE.sub(lambda m: f"[PDF p.{int(m.group(1)) + 1}]", result.markdown.strip())
    if "[PDF p." in body and not body.lstrip().startswith("[PDF p."):
        body = "[PDF p.1]\n\n" + body
    return f"{header}\n\n{body}\n"


def ingest_pdf(
    course_id: int,
    pdf_path: str | Path,
    *,
    client: DatalabClient,
    mode: str = "fast",
    workspace_root: str | Path | None = None,
    force: bool = False,
) -> ConvertResult:
    pdf = Path(pdf_path)
    result = client.convert(pdf, mode=mode, force=force)

    out_dir = sources_dir(course_id, workspace_root)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "pdf.md").write_text(format_pdf_markdown(result, pdf), encoding="utf-8")

    img_dir = raw_images_dir(course_id, workspace_root)
    if img_dir.exists():
        shutil.rmtree(img_dir)
    img_dir.mkdir(parents=True)
    for name, data in result.images.items():
        (img_dir / name).write_bytes(data)
    return result


def ingest_vocals(
    course_id: int,
    audio_paths: list[str | Path],
    *,
    transcriber: Transcriber,
    workspace_root: str | Path | None = None,
):
    transcripts = transcribe_files(audio_paths, transcriber, cache_dir("vocal", workspace_root))
    write_vocals_md(sources_dir(course_id, workspace_root) / "vocals.md", transcripts)
    return transcripts


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m ingestion.ingest", description="Worker 1: source ingestion.")
    p.add_argument("--course-id", type=int, required=True)
    p.add_argument("--pdf", type=Path, help="Local course PDF to OCR via Datalab (cached by SHA-256).")
    p.add_argument("--vocal", type=Path, nargs="+", help="One or more .ogg/.mp3/.m4a voice notes.")
    p.add_argument("--mode", choices=("fast", "balanced"), default="fast", help="Datalab mode (default: fast).")
    p.add_argument("--force", action="store_true", help="Ignore the Datalab cache (will be billed again).")
    p.add_argument("--no-msquiz-fallback", action="store_true", help="Do not use MSQUIZ CourseSourceDocument text.")
    p.add_argument("--db", type=Path, default=None, help="MSQUIZ db.sqlite3 (default: ../MSQUIZ/MSQUIZ/db.sqlite3).")
    p.add_argument("--workspace", type=Path, default=None, help="Workspace root (default: ./workspace).")
    p.add_argument("--env-file", type=Path, default=None, help="Alternative .env file.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    load_env(args.env_file)

    try:
        if args.pdf:
            client = DatalabClient(
                api_key=get_env("DATALAB_API_KEY"),
                cache_dir=cache_dir("datalab", args.workspace),
                base_url=get_env("DATALAB_BASE_URL", "https://www.datalab.to"),
            )
            result = ingest_pdf(
                args.course_id, args.pdf, client=client, mode=args.mode, workspace_root=args.workspace, force=args.force
            )
            state = "CACHE HIT (no Datalab charge)" if result.cached else "converted via Datalab"
            print(f"[PDF] {args.pdf.name}: {state}; {len(result.images)} figure(s) -> images/raw/")

        if args.vocal:
            transcripts = ingest_vocals(
                args.course_id, args.vocal, transcriber=pick_transcriber(), workspace_root=args.workspace
            )
            for t in transcripts:
                print(f"[VOCAL] {t.source}: {'cached' if t.cached else 'transcribed'} via {t.transcriber} ({len(t.text)} chars)")

        info: BundleInfo = build_bundle(
            args.course_id,
            workspace_root=args.workspace,
            db_path=args.db,
            msquiz_fallback=not args.no_msquiz_fallback,
        )
    except (DatalabError, TranscriptionError, MissingConfigError, NoSourcesError, FileNotFoundError, ValueError) as exc:
        print(f"Ingestion failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Bundle written: {info.path}\n"
        f"  [PDF]   {info.pdf_chars:>8,} chars (origin: {info.pdf_origin})\n"
        f"  [VOCAL] {info.vocal_chars:>8,} chars (origin: {info.vocal_origin})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
