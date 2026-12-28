"""Prompt assembly. Layout is prefix-cache friendly:

    system  = static (preamble + invariants + both skills + JSON schemas)      -> identical for EVERY call/course
    user #1 = course context block (meta + bundle + MSQUIZ data) + task block  -> context identical across
                                                                                 writer / critic / patch calls
Repair turns are appended after the same prefix, so DeepSeek's automatic prefix caching can reuse
everything up to the (short, varying) task / error text.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_server.msquiz_mcp import query_course_mcqs, query_course_metadata, query_qcm_traps
from pipeline.config import PROJECT_ROOT
from schema.blocks import CourseSummaryDocument

SKILL_ARCHITECT = Path(".agents/skills/course-architect/SKILL.md")
SKILL_CRITIC = Path(".agents/skills/clinical-critic/SKILL.md")
RULES_INVARIANTS = Path(".agents/rules/pipeline-invariants.md")

CRITIC_CATEGORIES = (
    "dropped_number",
    "inverted_contraindication",
    "inverted_mechanism",
    "hallucinated_claim",
    "qcm_provenance",
    "formatting",
    "omission",
)

_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)

PREAMBLE = """\
You are a worker of `ms-summary-pipeline` running in STANDALONE API MODE (no tools, no file system, no MCP).
Everything you may use is inside the user message: <course_meta>, <source_bundle> ([PDF]/[VOCAL] text),
<msquiz_mcqs> and <msquiz_traps> (verified read-only exports of the MSQUIZ database).
Wherever the skills below say "call an MCP tool" or "write a file", instead read the provided blocks and
answer with exactly ONE JSON object — no prose, no Markdown fences. Write in French (clinical register).
The rules and skills below are binding."""


def _read_text(project_root: Path, relative: Path) -> str:
    text = (project_root / relative).read_text(encoding="utf-8")
    return _FRONTMATTER_RE.sub("", text, count=1).strip()


def critic_report_schema_hint() -> str:
    return json.dumps(
        {
            "verdict": "PASS | REJECT_WITH_DIFF",
            "findings": [
                {
                    "id": "AUD-001",
                    "severity": "BLOCKING | MAJOR | MINOR",
                    "category": " | ".join(CRITIC_CATEGORIES),
                    "json_path": "/sections/1/blocks/0/items/3/text  (RFC 6901 JSON Pointer into the draft)",
                    "current_value": "exact current string",
                    "expected_value": "corrected string, keeping the **bold** lead-in style",
                    "source_evidence": "verbatim quote from [PDF]/[VOCAL] or MSQUIZ Q#id",
                    "rationale": "one sentence",
                }
            ],
        },
        ensure_ascii=False,
        indent=1,
    )


def build_system_prompt(project_root: Path = PROJECT_ROOT) -> str:
    schema = json.dumps(CourseSummaryDocument.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    return "\n\n".join(
        [
            PREAMBLE,
            "=== PIPELINE INVARIANTS (always on) ===\n" + _read_text(project_root, RULES_INVARIANTS),
            "=== SKILL: course-architect (Worker 3 — Writer) ===\n" + _read_text(project_root, SKILL_ARCHITECT),
            "=== SKILL: clinical-critic (Worker 4 — Critic) ===\n" + _read_text(project_root, SKILL_CRITIC),
            "=== JSON SCHEMA of the Writer output (CourseSummaryDocument) ===\n" + schema,
            "=== JSON shape of the Critic output ===\n" + critic_report_schema_hint(),
        ]
    )


# --------------------------------------------------------------------------- course context
@dataclass
class CourseContext:
    meta: dict[str, Any]
    text: str  # the shared context block (identical for writer / critic / patch)
    allowed_question_ids: set[int] = field(default_factory=set)
    mcq_count: int = 0

    @property
    def course_id(self) -> int:
        return int(self.meta["course_id"])


def _format_mcqs(mcqs: dict[str, Any]) -> str:
    lines: list[str] = []
    for q in mcqs["questions"]:
        keys_flag = " KEYS_DIVERGE" if q["keys_diverge"] else ""
        lines.append(
            f"Q#{q['question_id']} [{q['external_id']}, {q['exam_year'] or 'n/a'}] "
            f"official={q['official_key'] or '-'} ai={q['ai_key'] or '-'}{keys_flag}"
        )
        lines.append(f"STEM: {q['stem'].strip()}")
        for o in q["options"]:
            lines.append(f"  {o['identifier']}{'*' if o['is_correct'] else ' '} {o['text'].strip()}")
        if q["justification"].strip():
            lines.append(f"JUST: {q['justification'].strip()}")
        lines.append("")
    return "\n".join(lines).strip()


def _format_traps(traps: dict[str, Any]) -> str:
    lines = ["High-frequency concepts (concept: #questions): " + ", ".join(
        f"{c['concept']}: {c['question_frequency']}" for c in traps["high_frequency_concepts"]
    )]
    lines.append("")
    for q in traps["flagged_or_tricky_questions"]:
        lines.append(f"Q#{q['question_id']} signals={','.join(q['trap_signals'])} official={q['official_key'] or '-'} ai={q['ai_key'] or '-'}")
        lines.append(f"STEM: {q['stem'].strip()}")
        just = q["justification"].strip()
        if just:
            lines.append(f"JUST: {just[:600]}{'…' if len(just) > 600 else ''}")
        lines.append("")
    return "\n".join(lines).strip()


def build_course_context(
    course_id: int,
    bundle_text: str,
    *,
    db_path: str | Path | None = None,
    mcq_limit: int = 40,
) -> CourseContext:
    meta = query_course_metadata(course_id, db_path=db_path)
    if meta is None:
        raise LookupError(f"Course {course_id} not found in the MSQUIZ database.")
    mcqs = query_course_mcqs(course_id, limit=mcq_limit, db_path=db_path)
    traps = query_qcm_traps(course_id, db_path=db_path)

    allowed: set[int] = {q["question_id"] for q in mcqs["questions"]}
    allowed |= {q["question_id"] for q in traps["flagged_or_tricky_questions"]}
    allowed |= {j["question_id"] for j in traps["justifications"]}

    meta_block = json.dumps(
        {
            "course_id": meta["course_id"],
            "module": meta["module_name"],
            "title": meta["course_name"],
            "year": meta["year_name"],
            "chapter": meta["chapter_name"],
        },
        ensure_ascii=False,
    )
    text = "\n".join(
        [
            f"<course_meta>\n{meta_block}\n</course_meta>",
            f"<source_bundle>\n{bundle_text.strip()}\n</source_bundle>",
            f"<msquiz_mcqs count=\"{mcqs['returned_count']}\" total=\"{mcqs['total_questions']}\">\n{_format_mcqs(mcqs)}\n</msquiz_mcqs>",
            f"<msquiz_traps>\n{_format_traps(traps)}\n</msquiz_traps>",
        ]
    )
    return CourseContext(meta=meta, text=text, allowed_question_ids=allowed, mcq_count=mcqs["returned_count"])


# --------------------------------------------------------------------------- task blocks
def writer_task() -> str:
    return (
        '<task name="writer">\n'
        "Write the complete CourseSummaryDocument JSON for this course, following the course-architect skill "
        "(editorial rules included). Copy course_id, module, title, year EXACTLY from <course_meta>. "
        "Use ONLY facts from <source_bundle>, <msquiz_mcqs> and <msquiz_traps>. "
        "`source_question_ids` must be Q# numbers that appear in those MSQUIZ blocks. "
        "Return the JSON object only.\n</task>"
    )


def critic_task(draft_json: str) -> str:
    return (
        f"<draft_summary_json>\n{draft_json}\n</draft_summary_json>\n"
        '<task name="critic">\n'
        "Act as the clinical-critic. Audit <draft_summary_json> against <source_bundle>, <msquiz_mcqs> and "
        "<msquiz_traps> for: (a) dropped numbers/thresholds/units, (b) inverted contraindications, indications "
        "or mechanisms, (c) claims absent from the sources (hallucinations), (d) qcm_trap / ★QCM claims not "
        "supported by the MSQUIZ blocks. Mark a finding BLOCKING only for a clinically wrong or unsupported "
        "statement. Every finding needs a valid RFC 6901 `json_path` into the draft and a verbatim "
        "`source_evidence` quote. Use `category` from: " + ", ".join(CRITIC_CATEGORIES) + ". "
        'Return {"verdict": ..., "findings": [...]} only; findings may be empty.\n</task>'
    )


def patch_task(items: list[dict[str, Any]]) -> str:
    return (
        "<patch_requests>\n"
        + json.dumps(items, ensure_ascii=False, indent=1)
        + "\n</patch_requests>\n"
        '<task name="patch">\n'
        "For EACH request, return the corrected full string for that json_path (keep the **bold** lead-in "
        "style, same language, change only what the finding requires, ground it in the source evidence). "
        'Return {"patches": [{"json_path": ..., "new_value": ...}]} only, one entry per request.\n</task>'
    )


def repair_message(errors: list[str]) -> str:
    return (
        "VALIDATION ERRORS — fix exactly these and return the COMPLETE corrected JSON object only:\n"
        + "\n".join(errors)
    )
