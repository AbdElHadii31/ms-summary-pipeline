"""Standalone DeepSeek orchestrator (Worker 3 Writer -> Pydantic validation -> Worker 4 Critic -> Render).

CLI usage:
    python -m pipeline.run_course --course-id 692 [--skip-critic] [--final-student]
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ingestion.bundle import BundleInfo, NoSourcesError, build_bundle
from pipeline.config import (
    PROJECT_ROOT,
    MissingConfigError,
    course_dir,
    get_env,
    load_env,
    require_env,
    sources_dir,
)
from pipeline.llm import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DeepSeekClient,
    LLMClient,
    UsageLedger,
)
from pipeline.prompts import (
    CourseContext,
    build_course_context,
    build_system_prompt,
    critic_task,
    patch_task,
    repair_message,
    writer_task,
)
from renderer.render import render_html, render_pdf
from schema.blocks import CourseSummaryDocument, QcmTrapBlock

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


class PipelineError(RuntimeError):
    """Raised when generation, repair, or audit fails unrecoverably."""


# --------------------------------------------------------------------------- Critic schemas
class CriticFinding(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default="AUD-001", min_length=1)
    severity: Literal["BLOCKING", "MAJOR", "MINOR"]
    category: str = Field(..., min_length=1)
    json_path: str = Field(..., min_length=1)
    current_value: str = ""
    expected_value: str = ""
    source_evidence: str = ""
    rationale: str = ""


class CriticReport(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    verdict: Literal["PASS", "REJECT_WITH_DIFF"]
    findings: list[CriticFinding] = Field(default_factory=list)

    @property
    def blocking_findings(self) -> list[CriticFinding]:
        return [f for f in self.findings if f.severity == "BLOCKING"]


class PatchItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    json_path: str = Field(..., min_length=1)
    new_value: Any


class PatchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    patches: list[PatchItem] = Field(default_factory=list)


# --------------------------------------------------------------------------- JSON & pointer helpers
def extract_json_object(raw: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM reply (tolerating accidental Markdown code fences)."""
    text = (raw or "").strip()
    fence_match = _FENCE_RE.match(text)
    if fence_match:
        text = fence_match.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        # Try locating the outermost JSON object if stray prose leaked around it
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                raise ValueError(f"Invalid JSON syntax: {exc}") from exc
        else:
            raise ValueError(f"Invalid JSON syntax: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Expected top-level JSON object, got {type(parsed).__name__}.")
    return parsed


def format_pydantic_errors(exc: ValidationError) -> list[str]:
    """Format Pydantic ValidationError into concise, targeted lines for self-repair."""
    lines: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        msg = err.get("msg", "validation error")
        err_type = err.get("type", "")
        lines.append(f"- {loc}: {msg}" + (f" [{err_type}]" if err_type else ""))
    return lines


def validate_document_with_provenance(
    raw: str,
    context: CourseContext,
) -> tuple[CourseSummaryDocument | None, list[str]]:
    """Validate raw JSON against CourseSummaryDocument + verified MSQUIZ question IDs."""
    try:
        payload = extract_json_object(raw)
    except ValueError as exc:
        return None, [f"- <json>: {exc}"]

    try:
        doc = CourseSummaryDocument.model_validate(payload)
    except ValidationError as exc:
        return None, format_pydantic_errors(exc)

    extra_errors: list[str] = []
    if doc.course_id != context.course_id:
        extra_errors.append(
            f"- course_id: expected {context.course_id} from <course_meta>, got {doc.course_id}"
        )

    if context.allowed_question_ids:
        for s_idx, section in enumerate(doc.sections):
            for b_idx, block in enumerate(section.blocks):
                if isinstance(block, QcmTrapBlock):
                    unknown = [qid for qid in block.source_question_ids if qid not in context.allowed_question_ids]
                    if unknown:
                        extra_errors.append(
                            f"- sections.{s_idx}.blocks.{b_idx}.source_question_ids: "
                            f"unverified question IDs not in MSQUIZ context: {unknown}"
                        )

    if extra_errors:
        return None, extra_errors
    return doc, []


def _parse_json_pointer(pointer: str) -> list[str]:
    if not pointer.startswith("/"):
        raise ValueError(f"Invalid JSON Pointer (must start with '/'): {pointer!r}")
    return [tok.replace("~1", "/").replace("~0", "~") for tok in pointer[1:].split("/")]


def get_json_pointer(data: Any, pointer: str) -> Any:
    cur = data
    for token in _parse_json_pointer(pointer):
        if isinstance(cur, list):
            idx = int(token)
            cur = cur[idx]
        elif isinstance(cur, dict):
            cur = cur[token]
        else:
            raise KeyError(f"Cannot traverse token {token!r} on {type(cur).__name__}")
    return cur


def set_json_pointer(data: Any, pointer: str, value: Any) -> None:
    tokens = _parse_json_pointer(pointer)
    if not tokens:
        raise ValueError("Cannot replace document root via JSON Pointer.")
    cur = data
    for token in tokens[:-1]:
        cur = cur[int(token)] if isinstance(cur, list) else cur[token]
    last = tokens[-1]
    if isinstance(cur, list):
        cur[int(last)] = value
    elif isinstance(cur, dict):
        if last not in cur:
            raise KeyError(f"Key {last!r} not found at {pointer!r}")
        cur[last] = value
    else:
        raise KeyError(f"Cannot assign token {last!r} on {type(cur).__name__}")


def _escape_pointer_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _find_value_pointers(data: Any, target: str, prefix: str = "") -> list[str]:
    """Locate all RFC 6901 JSON Pointers in `data` whose string value matches `target`."""
    needle = target.strip()
    if not needle:
        return []
    matches: list[str] = []
    if isinstance(data, dict):
        for key, val in data.items():
            matches.extend(_find_value_pointers(val, needle, f"{prefix}/{_escape_pointer_token(str(key))}"))
    elif isinstance(data, list):
        for idx, val in enumerate(data):
            matches.extend(_find_value_pointers(val, needle, f"{prefix}/{idx}"))
    elif isinstance(data, str) and data.strip() == needle:
        matches.append(prefix)
    return matches


def resolve_finding_pointer(draft_dict: dict[str, Any], finding: CriticFinding) -> tuple[str | None, Any]:
    """Resolve a critic finding's JSON Pointer, auto-correcting LLM index miscounts via `current_value`."""
    try:
        current = get_json_pointer(draft_dict, finding.json_path)
        if not finding.current_value or (
            isinstance(current, str) and current.strip() == finding.current_value.strip()
        ):
            return finding.json_path, current
    except Exception:
        current = None

    # Fallback: locate the unique matching leaf by `current_value` (fixes off-by-N LLM array counts)
    if finding.current_value:
        candidates = _find_value_pointers(draft_dict, finding.current_value)
        if len(candidates) == 1:
            fixed_ptr = candidates[0]
            return fixed_ptr, get_json_pointer(draft_dict, fixed_ptr)
        if len(candidates) > 1:
            # Prefer a candidate sharing the same leaf key (e.g. '/trap' or '/text')
            leaf_key = finding.json_path.rsplit("/", 1)[-1]
            narrowed = [c for c in candidates if c.rsplit("/", 1)[-1] == leaf_key]
            if len(narrowed) == 1:
                return narrowed[0], get_json_pointer(draft_dict, narrowed[0])

    # If the original pointer did resolve to something (even if current_value was paraphrased), keep it
    if current is not None:
        return finding.json_path, current
    return None, None


# --------------------------------------------------------------------------- Pipeline stages
def run_writer(
    llm: LLMClient,
    system_prompt: str,
    context: CourseContext,
    ledger: UsageLedger,
    *,
    max_repairs: int = 2,
    max_tokens: int = 8192,
) -> tuple[CourseSummaryDocument, int]:
    """Worker 3: generate CourseSummaryDocument JSON with up to `max_repairs` Pydantic repair retries."""
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"{context.text}\n\n{writer_task()}"},
    ]

    repairs_used = 0
    last_errors: list[str] = []

    for attempt in range(max_repairs + 1):
        phase = "writer" if attempt == 0 else "writer_repair"
        resp = llm.chat(messages, max_tokens=max_tokens, temperature=0.2, json_mode=True)
        ledger.record(phase, resp.usage)

        doc, errors = validate_document_with_provenance(resp.content, context)
        if doc is not None:
            return doc, repairs_used

        last_errors = errors
        if attempt == max_repairs:
            break

        repairs_used += 1
        messages.append({"role": "assistant", "content": resp.content})
        messages.append({"role": "user", "content": repair_message(errors)})

    raise PipelineError(
        f"Writer failed schema validation after {repairs_used} repair attempt(s):\n"
        + "\n".join(last_errors)
    )


def run_critic(
    llm: LLMClient,
    system_prompt: str,
    context: CourseContext,
    doc: CourseSummaryDocument,
    ledger: UsageLedger,
    *,
    max_tokens: int = 4096,
) -> CriticReport:
    """Worker 4: audit the validated draft JSON against raw sources and MSQUIZ MCQs."""
    draft_json = doc.model_dump_json(indent=2)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"{context.text}\n\n{critic_task(draft_json)}"},
    ]
    resp = llm.chat(messages, max_tokens=max_tokens, temperature=0.1, json_mode=True)
    ledger.record("critic", resp.usage)

    try:
        payload = extract_json_object(resp.content)
        report = CriticReport.model_validate(payload)
    except (ValueError, ValidationError) as exc:
        raise PipelineError(f"Critic returned malformed report JSON: {exc}") from exc

    # Enforce verdict consistency if any BLOCKING finding was reported
    if report.blocking_findings and report.verdict == "PASS":
        report = report.model_copy(update={"verdict": "REJECT_WITH_DIFF"})
    return report


def _full_document_patch_fallback(
    llm: LLMClient,
    system_prompt: str,
    context: CourseContext,
    doc: CourseSummaryDocument,
    blocking_findings: list[CriticFinding],
    ledger: UsageLedger,
    *,
    max_tokens: int = 8192,
) -> tuple[CourseSummaryDocument, list[dict[str, Any]]]:
    """Fallback when critic findings cannot be applied via JSON Pointer (e.g. structural or unresolvable path)."""
    draft_json = doc.model_dump_json(indent=2)
    findings_json = json.dumps(
        [f.model_dump(mode="json") for f in blocking_findings],
        ensure_ascii=False,
        indent=1,
    )
    prompt = (
        f"<draft_summary_json>\n{draft_json}\n</draft_summary_json>\n"
        f"<blocking_findings>\n{findings_json}\n</blocking_findings>\n"
        '<task name="full_patch">\n'
        "Apply ONLY the fixes required by <blocking_findings> to <draft_summary_json>. "
        "Keep every unaffected section, block, and verified QCM ID intact. "
        "Return the complete corrected CourseSummaryDocument JSON object only.\n</task>"
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"{context.text}\n\n{prompt}"},
    ]
    resp = llm.chat(messages, max_tokens=max_tokens, temperature=0.1, json_mode=True)
    ledger.record("critic_patch", resp.usage)

    validated, errors = validate_document_with_provenance(resp.content, context)
    if validated is None:
        messages.append({"role": "assistant", "content": resp.content})
        messages.append({"role": "user", "content": repair_message(errors)})
        repair_resp = llm.chat(messages, max_tokens=max_tokens, temperature=0.1, json_mode=True)
        ledger.record("patch_repair", repair_resp.usage)
        validated, remaining = validate_document_with_provenance(repair_resp.content, context)
        if validated is None:
            raise PipelineError("Full-document patch pass failed Pydantic validation:\n" + "\n".join(remaining))

    applied = [
        {
            "json_path": f.json_path,
            "mode": "full_document_fallback",
            "finding_id": f.id,
        }
        for f in blocking_findings
    ]
    return validated, applied


def run_patch_pass(
    llm: LLMClient,
    system_prompt: str,
    context: CourseContext,
    doc: CourseSummaryDocument,
    blocking_findings: list[CriticFinding],
    ledger: UsageLedger,
    *,
    max_tokens: int = 4096,
) -> tuple[CourseSummaryDocument, list[dict[str, Any]]]:
    """Run 1 targeted patch pass for BLOCKING critic findings and re-validate with Pydantic."""
    draft_dict = doc.model_dump(mode="python")

    patch_requests: list[dict[str, Any]] = []
    unresolved_count = 0

    for finding in blocking_findings:
        resolved_ptr, actual_current = resolve_finding_pointer(draft_dict, finding)
        if resolved_ptr is None:
            unresolved_count += 1
            continue
        patch_requests.append(
            {
                "id": finding.id,
                "category": finding.category,
                "json_path": resolved_ptr,
                "current_value": actual_current,
                "expected_value": finding.expected_value,
                "source_evidence": finding.source_evidence,
                "rationale": finding.rationale,
            }
        )

    # If any BLOCKING finding cannot be addressed by a single field pointer (e.g. structural
    # edit or unresolvable index), run the clean full-document targeted patch fallback instead.
    if unresolved_count > 0 or not patch_requests:
        return _full_document_patch_fallback(
            llm,
            system_prompt,
            context,
            doc,
            blocking_findings,
            ledger,
        )

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"{context.text}\n\n{patch_task(patch_requests)}"},
    ]
    resp = llm.chat(messages, max_tokens=max_tokens, temperature=0.1, json_mode=True)
    ledger.record("critic_patch", resp.usage)

    try:
        parsed_patch = PatchResponse.model_validate(extract_json_object(resp.content))
    except (ValueError, ValidationError) as exc:
        raise PipelineError(f"Patch pass returned malformed JSON: {exc}") from exc

    patched_dict = copy.deepcopy(draft_dict)
    applied: list[dict[str, Any]] = []
    pointer_errors: list[str] = []

    for item in parsed_patch.patches:
        try:
            before = get_json_pointer(patched_dict, item.json_path)
            set_json_pointer(patched_dict, item.json_path, item.new_value)
            applied.append({"json_path": item.json_path, "before": before, "after": item.new_value})
        except Exception as exc:
            pointer_errors.append(f"- {item.json_path}: could not apply patch ({exc})")

    if pointer_errors and not applied:
        return _full_document_patch_fallback(
            llm,
            system_prompt,
            context,
            doc,
            blocking_findings,
            ledger,
        )

    try:
        validated = CourseSummaryDocument.model_validate(patched_dict)
    except ValidationError as exc:
        # One concise repair retry if the patched value tripped a schema constraint (e.g. >4 mindmap words)
        errors = format_pydantic_errors(exc)
        repair_msgs = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"{context.text}\n\n{writer_task()}"},
            {"role": "assistant", "content": json.dumps(patched_dict, ensure_ascii=False)},
            {"role": "user", "content": repair_message(errors)},
        ]
        repair_resp = llm.chat(repair_msgs, max_tokens=8192, temperature=0.1, json_mode=True)
        ledger.record("patch_repair", repair_resp.usage)
        validated, remaining = validate_document_with_provenance(repair_resp.content, context)
        if validated is None:
            raise PipelineError("Patched document failed Pydantic validation:\n" + "\n".join(remaining))

    return validated, applied


# --------------------------------------------------------------------------- End-to-end runner
@dataclass
class RunResult:
    course_id: int
    summary_json: Path
    summary_html: Path
    summary_pdf: Path | None
    critic_report_path: Path | None
    cost_log_path: Path
    repairs_used: int
    critic_verdict: str | None
    patches_applied: int
    ledger: UsageLedger


def ensure_bundle(
    course_id: int,
    *,
    workspace_root: str | Path | None = None,
    db_path: str | Path | None = None,
) -> Path:
    bundle_path = sources_dir(course_id, workspace_root) / "bundle.md"
    if bundle_path.is_file() and bundle_path.read_text(encoding="utf-8").strip():
        return bundle_path
    info: BundleInfo = build_bundle(
        course_id,
        workspace_root=workspace_root,
        db_path=db_path,
        msquiz_fallback=True,
    )
    return info.path


def run_course_pipeline(
    course_id: int,
    *,
    llm: LLMClient,
    workspace_root: str | Path | None = None,
    db_path: str | Path | None = None,
    skip_critic: bool = False,
    final_student: bool = False,
    render_pdf_output: bool = True,
    max_repairs: int = 2,
    mcq_limit: int = 40,
    project_root: Path = PROJECT_ROOT,
) -> RunResult:
    """Execute the full standalone pipeline for one course."""
    out_dir = course_dir(course_id, workspace_root)
    out_dir.mkdir(parents=True, exist_ok=True)

    bundle_path = ensure_bundle(course_id, workspace_root=workspace_root, db_path=db_path)
    bundle_text = bundle_path.read_text(encoding="utf-8")

    system_prompt = build_system_prompt(project_root)
    context = build_course_context(course_id, bundle_text, db_path=db_path, mcq_limit=mcq_limit)
    ledger = UsageLedger(model=llm.model)

    # Worker 3: Writer + Pydantic auto-repair loop
    doc, repairs_used = run_writer(
        llm,
        system_prompt,
        context,
        ledger,
        max_repairs=max_repairs,
    )

    # Worker 4: Clinical Critic + 1 targeted patch pass on BLOCKING findings
    critic_report_path: Path | None = None
    critic_verdict: str | None = None
    patches_applied = 0

    if not skip_critic:
        report = run_critic(llm, system_prompt, context, doc, ledger)
        critic_verdict = report.verdict
        applied_patch_records: list[dict[str, Any]] = []

        if report.blocking_findings:
            doc, applied_patch_records = run_patch_pass(
                llm,
                system_prompt,
                context,
                doc,
                report.blocking_findings,
                ledger,
            )
            patches_applied = len(applied_patch_records)

        critic_report_path = out_dir / "critic_report.json"
        report_payload = report.model_dump(mode="json")
        report_payload["course_id"] = course_id
        report_payload["blocking_count"] = len(report.blocking_findings)
        report_payload["patched"] = patches_applied > 0
        report_payload["applied_patches"] = applied_patch_records
        critic_report_path.write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # Persist validated JSON + deterministic HTML/PDF render
    summary_json = out_dir / "summary.json"
    summary_json.write_text(doc.model_dump_json(indent=2) + "\n", encoding="utf-8")

    html_content = render_html(doc, final_student=final_student)
    summary_html = out_dir / "summary.html"
    summary_html.write_text(html_content, encoding="utf-8")

    summary_pdf: Path | None = None
    if render_pdf_output:
        summary_pdf = render_pdf(html_content, out_dir / "summary.pdf", base_dir=out_dir, doc=doc)

    cost_log_path = out_dir / "run_cost.json"
    cost_payload = ledger.summary()
    cost_payload.update(
        {
            "course_id": course_id,
            "repairs_used": repairs_used,
            "critic_verdict": critic_verdict,
            "patches_applied": patches_applied,
        }
    )
    cost_log_path.write_text(json.dumps(cost_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return RunResult(
        course_id=course_id,
        summary_json=summary_json,
        summary_html=summary_html,
        summary_pdf=summary_pdf,
        critic_report_path=critic_report_path,
        cost_log_path=cost_log_path,
        repairs_used=repairs_used,
        critic_verdict=critic_verdict,
        patches_applied=patches_applied,
        ledger=ledger,
    )


# --------------------------------------------------------------------------- CLI
def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m pipeline.run_course",
        description="Run the standalone DeepSeek medical course summary pipeline end-to-end.",
    )
    p.add_argument("--course-id", type=int, required=True, help="MSQUIZ course primary key.")
    p.add_argument("--skip-critic", action="store_true", help="Skip Worker 4 Clinical Critic audit.")
    p.add_argument(
        "--final-student",
        action="store_true",
        help="Hide unresolved NEEDS_MANUAL_IMAGE notes in HTML/PDF output.",
    )
    p.add_argument("--no-pdf", action="store_true", help="Skip Playwright PDF export (HTML + JSON only).")
    p.add_argument("--model", default=None, help=f"DeepSeek model name (default: DEEPSEEK_MODEL or {DEFAULT_MODEL}).")
    p.add_argument("--thinking", action="store_true", help="Enable DeepSeek thinking mode (disabled by default).")
    p.add_argument("--max-repairs", type=int, default=2, help="Max Pydantic self-repair retries (default: 2).")
    p.add_argument("--mcq-limit", type=int, default=40, help="Max MSQUIZ QCMs included in context (default: 40).")
    p.add_argument("--db", type=Path, default=None, help="Path to MSQUIZ db.sqlite3.")
    p.add_argument("--workspace", type=Path, default=None, help="Workspace root (default: ./workspace).")
    p.add_argument("--env-file", type=Path, default=None, help="Alternative .env file.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    load_env(args.env_file)

    try:
        api_key = require_env("DEEPSEEK_API_KEY")
        model = args.model or get_env("DEEPSEEK_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
        base_url = get_env("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL
        llm = DeepSeekClient(api_key=api_key, model=model, base_url=base_url, thinking=args.thinking)

        result = run_course_pipeline(
            args.course_id,
            llm=llm,
            workspace_root=args.workspace,
            db_path=args.db,
            skip_critic=args.skip_critic,
            final_student=args.final_student,
            render_pdf_output=not args.no_pdf,
            max_repairs=max(0, args.max_repairs),
            mcq_limit=args.mcq_limit,
        )
    except (MissingConfigError, NoSourcesError, LookupError, PipelineError, FileNotFoundError) as exc:
        print(f"Pipeline failed: {exc}", file=sys.stderr)
        return 1

    print(f"Course #{result.course_id} completed:")
    print(f"  JSON:   {result.summary_json}")
    print(f"  HTML:   {result.summary_html}")
    if result.summary_pdf:
        print(f"  PDF:    {result.summary_pdf}")
    if result.critic_report_path:
        print(
            f"  Critic: {result.critic_report_path} "
            f"(verdict={result.critic_verdict}, patches_applied={result.patches_applied})"
        )
    print(f"  Repairs used: {result.repairs_used}")
    print(result.ledger.format_report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
