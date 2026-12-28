"""Strictly READ-ONLY FastMCP server for the local MSQUIZ SQLite database.

Safety guarantees:
- Opens SQLite using ``?mode=ro`` URI mode (never creates or mutates the DB file).
- Executes ``PRAGMA query_only = ON`` immediately on every connection.
- Contains zero write SQL statements.

Transports:
- ``--transport stdio`` (default): local stdio MCP server for Antigravity workspace config.
- ``--transport http``: Streamable HTTP server with optional Bearer token auth via
  the ``MSQUIZ_MCP_BEARER_TOKEN`` environment variable.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = (PROJECT_ROOT.parent / "MSQUIZ" / "MSQUIZ" / "db.sqlite3").resolve()
DEFAULT_BEARER_TOKEN_ENV = "MSQUIZ_MCP_BEARER_TOKEN"

_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_NEGATIVE_STEM_RE = re.compile(
    r"\b(sauf|fausse|fausses|inexacte|inexactes|erron[eé]e?s?|contre[- ]indiqu[eé]e?s?|"
    r"exception|ne\s+fait\s+pas\s+partie|ne\s+sont\s+pas|jamais|aucune)\b",
    re.IGNORECASE,
)

_TRAP_JUSTIFICATION_RE = re.compile(
    r"\b(pi[eè]ge|attention|confondre|confusion|contre[- ]indication|contre[- ]indiqu[eé]|"
    r"faux\s*[:.]|à\s+ne\s+pas|ne\s+pas\s+confondre|attention\s+au)\b",
    re.IGNORECASE,
)

_ELISION_PREFIX_RE = re.compile(r"^(?:l|d|n|s|c|j|m|t|qu)['’]", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ0-9'’-]{3,}")

_FRENCH_STOPWORDS = frozenset(
    {
        "dans", "avec", "pour", "sans", "sous", "entre", "chez", "plus", "moins",
        "tout", "tous", "toute", "toutes", "cette", "cest", "sont", "etre", "être",
        "avoir", "fait", "faire", "peut", "peuvent", "doit", "doivent", "mais",
        "donc", "alors", "ainsi", "comme", "aussi", "apres", "après", "avant",
        "contre", "selon", "parmi", "quels", "quelles", "quel", "quelle", "dont",
        "leur", "leurs", "notre", "votre", "elles", "elle", "nous", "vous",
        "propositions", "proposition", "suivantes", "suivants", "suivante", "suivant",
        "question", "reponses", "réponses", "reponse", "réponse", "vrai", "vraie",
        "vraies", "faux", "fausse", "fausses", "juste", "justes", "exacte", "exactes",
        "inexacte", "inexactes", "item", "items", "cochez", "choisissez", "indiquez",
        "concernant", "propos", "sujet", "patient", "patiente", "patients", "homme",
        "femme", "jeune", "presente", "présente", "consulte", "clinique", "signe",
        "signes", "diagnostic", "traitement", "examen", "examens", "maladie", "syndrome",
        "forme", "formes", "niveau", "cause", "causes", "type", "types", "phase",
        "stade", "bilan", "prise", "charge", "toujours", "souvent", "parfois", "jamais",
        "classique", "classiques", "seulement", "uniquement", "generalement", "généralement", "classiquement",
        "surtout", "notamment", "cependant", "toutefois", "car", "parce", "lors",
        "lorsque", "quand", "très", "tres", "bien", "encore", "deja", "déjà", "autre",
        "autres", "meme", "même", "chaque", "plusieurs", "certains", "certaines",
        "absence", "presence", "présence", "associe", "associé", "associee", "associée",
        "associes", "associés", "permet", "permettent", "entraine", "entraîne",
        "provoque", "caractérise", "caracterise", "caractérisé", "caracterisee",
        "donne", "donnent", "existe", "existent", "retrouve", "retrouvé", "observe",
        "observé", "observer", "mettre", "mise", "evidence", "évidence", "premiere",
        "première", "premier", "intention", "cas", "sauf", "non", "pas", "est", "une",
        "les", "des", "aux", "par", "sur", "que", "qui", "quoi", "son", "ses",
    }
)


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve the MSQUIZ SQLite database path from argument, env var, or default."""
    raw = db_path or os.environ.get("MSQUIZ_DB_PATH")
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = (PROJECT_ROOT / candidate).resolve()
        return candidate
    return DEFAULT_DB_PATH


@contextmanager
def open_readonly_connection(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open the MSQUIZ SQLite database strictly read-only (?mode=ro + PRAGMA query_only)."""
    resolved = resolve_db_path(db_path)
    if not resolved.is_file():
        raise FileNotFoundError(f"MSQUIZ SQLite database not found: {resolved}")

    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")
        yield conn
    finally:
        conn.close()


def _normalize_key(key: str | None) -> str:
    if not key:
        return ""
    cleaned = key.strip().upper()
    if cleaned in {"NON FOURNIE", "N/A", "NONE", "-", ""}:
        return ""
    letters = "".join(sorted(ch for ch in cleaned if ch.isalpha()))
    return letters or cleaned


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    )


def _fetch_course_metadata(conn: sqlite3.Connection, course_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT
            c.id AS course_id,
            c.name AS course_name,
            c.summary AS existing_summary,
            ch.id AS chapter_id,
            ch.name AS chapter_name,
            m.id AS module_id,
            m.name AS module_name,
            y.id AS year_id,
            y.slug AS year_slug,
            y.name AS year_name,
            y.short_label AS year_short_label
        FROM Bot_course c
        JOIN Bot_chapter ch ON ch.id = c.chapter_id
        JOIN Bot_module m ON m.id = ch.module_id
        JOIN Bot_studyyear y ON y.id = m.year_id
        WHERE c.id = ?
        """,
        (course_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def query_course_metadata(
    course_id: int,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return year/module/chapter/course names for a course_id (read-only), or None if unknown."""
    with open_readonly_connection(db_path) as conn:
        return _fetch_course_metadata(conn, course_id)


def query_list_courses(
    db_path: str | Path | None = None,
    year_slug: str | None = None,
    module_query: str | None = None,
) -> dict[str, Any]:
    """List courses from MSQUIZ with optional StudyYear slug and Module substring filters."""
    where_clauses: list[str] = []
    params: list[Any] = []

    if year_slug and year_slug.strip():
        where_clauses.append("LOWER(y.slug) = LOWER(?)")
        params.append(year_slug.strip())

    if module_query and module_query.strip():
        where_clauses.append("LOWER(m.name) LIKE LOWER(?)")
        params.append(f"%{module_query.strip()}%")

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    sql = f"""
        SELECT
            c.id AS course_id,
            c.name AS course_name,
            ch.id AS chapter_id,
            ch.name AS chapter_name,
            m.id AS module_id,
            m.name AS module_name,
            y.slug AS year_slug,
            y.name AS year_name,
            (SELECT COUNT(*) FROM Bot_question q WHERE q.course_id = c.id) AS question_count,
            (
                SELECT COUNT(*)
                FROM Bot_coursesourcedocument d
                WHERE d.course_id = c.id
                  AND d.extraction_status = 'EXTRACTED'
                  AND d.is_active_source = 1
            ) AS extracted_source_count
        FROM Bot_course c
        JOIN Bot_chapter ch ON ch.id = c.chapter_id
        JOIN Bot_module m ON m.id = ch.module_id
        JOIN Bot_studyyear y ON y.id = m.year_id
        {where_sql}
        ORDER BY y."order" ASC, m."order" ASC, ch."order" ASC, c."order" ASC, c.id ASC
    """

    with open_readonly_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    courses = [
        {
            "course_id": row["course_id"],
            "course_name": row["course_name"],
            "chapter_id": row["chapter_id"],
            "chapter_name": row["chapter_name"],
            "module_id": row["module_id"],
            "module_name": row["module_name"],
            "year_slug": row["year_slug"],
            "year_name": row["year_name"],
            "question_count": row["question_count"],
            "extracted_source_count": row["extracted_source_count"],
            "has_extracted_source": row["extracted_source_count"] > 0,
        }
        for row in rows
    ]

    return {
        "total": len(courses),
        "filters": {
            "year_slug": year_slug,
            "module_query": module_query,
        },
        "courses": courses,
    }


def query_course_mcqs(
    course_id: int,
    limit: int = 40,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return stems, options, official/AI keys, and justifications for a course."""
    safe_limit = max(1, min(int(limit), 200))

    with open_readonly_connection(db_path) as conn:
        course = _fetch_course_metadata(conn, course_id)
        if course is None:
            return {
                "error": f"Course {course_id} not found.",
                "course_id": course_id,
                "questions": [],
            }

        total_questions = conn.execute(
            "SELECT COUNT(*) FROM Bot_question WHERE course_id = ?",
            (course_id,),
        ).fetchone()[0]

        q_rows = conn.execute(
            """
            SELECT
                id,
                external_id,
                text,
                exam_year,
                official_key,
                logical_key,
                justification,
                source_type,
                image
            FROM Bot_question
            WHERE course_id = ?
            ORDER BY
                CASE WHEN TRIM(COALESCE(justification, '')) != '' THEN 0 ELSE 1 END ASC,
                id ASC
            LIMIT ?
            """,
            (course_id, safe_limit),
        ).fetchall()

        question_ids = [row["id"] for row in q_rows]
        options_by_qid: dict[int, list[dict[str, Any]]] = defaultdict(list)

        if question_ids:
            placeholders = ",".join("?" for _ in question_ids)
            opt_rows = conn.execute(
                f"""
                SELECT question_id, identifier, text, is_correct
                FROM Bot_option
                WHERE question_id IN ({placeholders})
                ORDER BY question_id ASC, identifier ASC
                """,
                question_ids,
            ).fetchall()
            for opt in opt_rows:
                options_by_qid[opt["question_id"]].append(
                    {
                        "identifier": opt["identifier"],
                        "text": opt["text"],
                        "is_correct": bool(opt["is_correct"]),
                    }
                )

    questions = []
    for row in q_rows:
        norm_official = _normalize_key(row["official_key"])
        norm_ai = _normalize_key(row["logical_key"])
        questions.append(
            {
                "question_id": row["id"],
                "external_id": row["external_id"] or f"Q#{row['id']}",
                "exam_year": row["exam_year"] or "",
                "source_type": row["source_type"] or "OFFICIAL",
                "stem": row["text"],
                "options": options_by_qid.get(row["id"], []),
                "official_key": row["official_key"] or "",
                "ai_key": row["logical_key"] or "",
                "keys_diverge": bool(norm_official and norm_ai and norm_official != norm_ai),
                "justification": row["justification"] or "",
                "has_image": bool(row["image"]),
                "image_path": row["image"] or None,
            }
        )

    return {
        "course_id": course["course_id"],
        "course_name": course["course_name"],
        "chapter_name": course["chapter_name"],
        "module_name": course["module_name"],
        "year_slug": course["year_slug"],
        "year_name": course["year_name"],
        "total_questions": total_questions,
        "returned_count": len(questions),
        "questions": questions,
    }


def query_qcm_traps(
    course_id: int,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Extract high-frequency concepts, justifications, and flagged/tricky QCMs for a course."""
    with open_readonly_connection(db_path) as conn:
        course = _fetch_course_metadata(conn, course_id)
        if course is None:
            return {
                "error": f"Course {course_id} not found.",
                "course_id": course_id,
                "high_frequency_concepts": [],
                "flagged_or_tricky_questions": [],
                "justifications": [],
            }

        q_rows = conn.execute(
            """
            SELECT
                id,
                external_id,
                text,
                exam_year,
                official_key,
                logical_key,
                justification,
                source_type
            FROM Bot_question
            WHERE course_id = ?
            ORDER BY id ASC
            """,
            (course_id,),
        ).fetchall()

        question_ids = [row["id"] for row in q_rows]
        options_by_qid: dict[int, list[dict[str, Any]]] = defaultdict(list)
        reports_by_qid: dict[int, list[dict[str, Any]]] = defaultdict(list)

        if question_ids:
            placeholders = ",".join("?" for _ in question_ids)
            for opt in conn.execute(
                f"""
                SELECT question_id, identifier, text, is_correct
                FROM Bot_option
                WHERE question_id IN ({placeholders})
                ORDER BY question_id ASC, identifier ASC
                """,
                question_ids,
            ).fetchall():
                options_by_qid[opt["question_id"]].append(
                    {
                        "identifier": opt["identifier"],
                        "text": opt["text"],
                        "is_correct": bool(opt["is_correct"]),
                    }
                )

            for rep in conn.execute(
                f"""
                SELECT question_id, reason, note, status
                FROM Bot_questionreport
                WHERE question_id IN ({placeholders})
                ORDER BY created_at DESC
                """,
                question_ids,
            ).fetchall():
                reports_by_qid[rep["question_id"]].append(
                    {
                        "reason": rep["reason"],
                        "note": rep["note"] or "",
                        "status": rep["status"],
                    }
                )

    concept_counts: Counter[str] = Counter()
    concept_display: dict[str, Counter[str]] = defaultdict(Counter)
    concept_qids: dict[str, list[int]] = defaultdict(list)

    flagged_or_tricky: list[dict[str, Any]] = []
    justifications: list[dict[str, Any]] = []

    for row in q_rows:
        qid = row["id"]
        stem = row["text"] or ""
        justification = (row["justification"] or "").strip()
        opts = options_by_qid.get(qid, [])

        # Accumulate concept frequencies per question (deduplicated per question)
        correct_opt_text = " ".join(o["text"] for o in opts if o["is_correct"])
        corpus = f"{stem} {correct_opt_text} {justification}"
        seen_in_q: set[str] = set()
        for raw_token in _TOKEN_RE.findall(corpus):
            cleaned = _ELISION_PREFIX_RE.sub("", raw_token).strip("'’-")
            if len(cleaned) < 4:
                continue
            folded = _strip_accents(cleaned.lower())
            if folded in _FRENCH_STOPWORDS or cleaned.lower() in _FRENCH_STOPWORDS:
                continue
            if folded not in seen_in_q:
                seen_in_q.add(folded)
                concept_counts[folded] += 1
                concept_qids[folded].append(qid)
            concept_display[folded][cleaned.lower()] += 1

        if justification:
            justifications.append(
                {
                    "question_id": qid,
                    "external_id": row["external_id"] or f"Q#{qid}",
                    "exam_year": row["exam_year"] or "",
                    "official_key": row["official_key"] or "",
                    "ai_key": row["logical_key"] or "",
                    "justification": justification,
                }
            )

        # Detect concrete trap / tricky question signals
        signals: list[str] = []
        norm_official = _normalize_key(row["official_key"])
        norm_ai = _normalize_key(row["logical_key"])
        if norm_official and norm_ai and norm_official != norm_ai:
            signals.append(f"key_divergence:{norm_official}_vs_{norm_ai}")

        reports = reports_by_qid.get(qid, [])
        if reports:
            signals.append(f"student_reported:{len(reports)}")

        if _NEGATIVE_STEM_RE.search(stem):
            signals.append("negative_or_exclusion_stem")

        if justification and _TRAP_JUSTIFICATION_RE.search(justification):
            signals.append("trap_or_contraindication_cue")

        if signals:
            flagged_or_tricky.append(
                {
                    "question_id": qid,
                    "external_id": row["external_id"] or f"Q#{qid}",
                    "exam_year": row["exam_year"] or "",
                    "stem": stem,
                    "official_key": row["official_key"] or "",
                    "ai_key": row["logical_key"] or "",
                    "trap_signals": signals,
                    "reports": reports,
                    "justification": justification,
                }
            )

    high_frequency_concepts = [
        {
            "concept": concept_display[folded].most_common(1)[0][0],
            "question_frequency": count,
            "question_ids": concept_qids[folded][:12],
        }
        for folded, count in concept_counts.most_common(15)
        if count >= 2
    ]

    # Sort tricky questions so reported / divergent keys appear first
    def _tricky_priority(item: dict[str, Any]) -> tuple[int, int, int]:
        has_report = 0 if item["reports"] else 1
        has_diverge = 0 if any(s.startswith("key_divergence:") for s in item["trap_signals"]) else 1
        return (has_report, has_diverge, -len(item["trap_signals"]))

    flagged_or_tricky.sort(key=_tricky_priority)

    return {
        "course_id": course["course_id"],
        "course_name": course["course_name"],
        "module_name": course["module_name"],
        "year_name": course["year_name"],
        "total_questions": len(q_rows),
        "high_frequency_concepts": high_frequency_concepts,
        "flagged_or_tricky_questions": flagged_or_tricky[:25],
        "justifications": justifications[:40],
    }


def query_course_source_text(
    course_id: int,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read already-extracted CourseSourceDocument text for a course if present."""
    with open_readonly_connection(db_path) as conn:
        course = _fetch_course_metadata(conn, course_id)
        if course is None:
            return {
                "error": f"Course {course_id} not found.",
                "course_id": course_id,
                "has_extracted_text": False,
                "documents": [],
                "combined_text": "",
            }

        doc_rows = conn.execute(
            """
            SELECT
                id,
                drive_file_id,
                file_name,
                folder_path,
                mime_type,
                extracted_text,
                char_count,
                page_count,
                match_score,
                extraction_status,
                is_active_source,
                error_message,
                extracted_at
            FROM Bot_coursesourcedocument
            WHERE course_id = ?
            ORDER BY
                is_active_source DESC,
                CASE WHEN extraction_status = 'EXTRACTED' THEN 0 ELSE 1 END ASC,
                extracted_at DESC,
                id ASC
            """,
            (course_id,),
        ).fetchall()

    documents = [
        {
            "document_id": row["id"],
            "drive_file_id": row["drive_file_id"],
            "file_name": row["file_name"],
            "folder_path": row["folder_path"] or "",
            "mime_type": row["mime_type"] or "",
            "extraction_status": row["extraction_status"],
            "is_active_source": bool(row["is_active_source"]),
            "page_count": row["page_count"],
            "char_count": row["char_count"],
            "match_score": row["match_score"],
            "error_message": row["error_message"] or "",
            "extracted_at": str(row["extracted_at"]) if row["extracted_at"] else "",
            "extracted_text": row["extracted_text"] or "",
        }
        for row in doc_rows
    ]

    extracted_parts = [
        f"[PDF SOURCE: {doc['file_name']}]\n{doc['extracted_text'].strip()}"
        for doc in documents
        if doc["is_active_source"]
        and doc["extraction_status"] == "EXTRACTED"
        and doc["extracted_text"].strip()
    ]
    combined_text = "\n\n---\n\n".join(extracted_parts)

    return {
        "course_id": course["course_id"],
        "course_name": course["course_name"],
        "chapter_name": course["chapter_name"],
        "module_name": course["module_name"],
        "year_slug": course["year_slug"],
        "year_name": course["year_name"],
        "has_extracted_text": bool(combined_text),
        "document_count": len(documents),
        "documents": documents,
        "combined_text": combined_text,
        "has_existing_course_summary": bool((course["existing_summary"] or "").strip()),
    }


def create_mcp_server(
    db_path: str | Path | None = None,
    bearer_token: str | None = None,
) -> FastMCP:
    """Create and configure the read-only MSQUIZ FastMCP server."""
    resolved_db = resolve_db_path(db_path)

    auth_provider = None
    if bearer_token and bearer_token.strip():
        auth_provider = StaticTokenVerifier(
            tokens={
                bearer_token.strip(): {
                    "client_id": "ms-summary-pipeline",
                    "scopes": ["msquiz:read"],
                }
            }
        )

    mcp = FastMCP(
        name="msquiz-readonly",
        instructions=(
            "Read-only bridge to the local MSQUIZ medical exam database. "
            "Use these tools to inspect courses, retrieve verified QCMs and trap patterns, "
            "and read pre-extracted faculty course source documents."
        ),
        auth=auth_provider,
    )

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def list_courses(
        year_slug: str | None = None,
        module_query: str | None = None,
    ) -> dict[str, Any]:
        """List medical courses from MSQUIZ, optionally filtered by study year slug and module substring."""
        return query_list_courses(
            db_path=resolved_db,
            year_slug=year_slug,
            module_query=module_query,
        )

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_course_mcqs(
        course_id: int,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Return QCM stems, options, official/AI keys, and justifications for a given MSQUIZ course_id."""
        return query_course_mcqs(
            course_id=course_id,
            limit=limit,
            db_path=resolved_db,
        )

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_qcm_traps(course_id: int) -> dict[str, Any]:
        """Return high-frequency tested concepts, justifications, and flagged/tricky QCMs for a course_id."""
        return query_qcm_traps(course_id=course_id, db_path=resolved_db)

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_course_source_text(course_id: int) -> dict[str, Any]:
        """Read pre-extracted CourseSourceDocument text for a course_id if available in MSQUIZ."""
        return query_course_source_text(course_id=course_id, db_path=resolved_db)

    return mcp


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mcp_server.msquiz_mcp",
        description="Run the strictly read-only MSQUIZ FastMCP server.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="MCP transport mode (default: stdio).",
    )
    parser.add_argument(
        "--db",
        dest="db_path",
        type=Path,
        default=None,
        help="Path to MSQUIZ db.sqlite3 (defaults to MSQUIZ_DB_PATH or ../MSQUIZ/MSQUIZ/db.sqlite3).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for --transport http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port for --transport http (default: 8765).",
    )
    parser.add_argument(
        "--path",
        default="/mcp",
        help="Streamable HTTP endpoint path (default: /mcp).",
    )
    parser.add_argument(
        "--bearer-token-env",
        default=DEFAULT_BEARER_TOKEN_ENV,
        help=f"Environment variable holding optional HTTP Bearer token (default: {DEFAULT_BEARER_TOKEN_ENV}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    bearer_token = (
        os.environ.get(args.bearer_token_env, "").strip()
        if args.transport == "http"
        else None
    )
    server = create_mcp_server(db_path=args.db_path, bearer_token=bearer_token or None)

    if args.transport == "stdio":
        server.run(transport="stdio", show_banner=False)
    else:
        server.run(
            transport="http",
            host=args.host,
            port=args.port,
            path=args.path,
            show_banner=False,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
