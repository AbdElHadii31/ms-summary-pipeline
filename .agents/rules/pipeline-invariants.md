---
trigger: always_on
description: Non-negotiable medical grounding, schema validation, and MSQUIZ provenance invariants for the MS Summary Pipeline.
---

# MS Summary Pipeline — Invariants

All agents working in `ms-summary-pipeline` MUST strictly obey these invariants:

## 1. Zero Medical Fabrication (Strict Grounding)
- **Never fabricate** medical thresholds, laboratory cutoffs, dosages, durations, diagnostic criteria, classifications, or contraindications that are absent from the course's `[PDF]` source text, `[VOCAL]` lecture transcripts, or verified MSQUIZ MCP tool outputs.
- If a value, threshold, or therapeutic step is not explicitly present in the provided sources, **omit it** or mark it for clinician review rather than filling it from general memory.
- Preserve exact units, inequalities (`<`, `≤`, `>`, `≥`), and negation/contraindication polarity from the source.

## 2. Strict Modular Block JSON Only (Zero Raw HTML/CSS)
- All course summaries MUST be emitted strictly as valid `CourseSummaryDocument` JSON conforming to `schema/blocks.py`.
- **Never write raw HTML tags, inline `<style>`, or CSS** inside JSON fields or draft outputs. Visual layout and styling belong exclusively to the deterministic template `renderer/templates/course.html.j2`.
- Respect all structural schema bounds:
  - `overview_mindmap`: maximum **3 levels** (`root` -> branch -> leaf) and maximum **4 words** per node label.
  - `comparison_table`: **2 to 5 columns** and **at least 2 rows** matching header width.
  - `clinical_algorithm`: provide structured `steps` (≥ 2) and/or `mermaid_code`.
  - `curated_image`: use `status: "NEEDS_MANUAL_IMAGE"` whenever a verified local image asset is not yet ready; never invent fake file paths.

## 3. Verified MSQUIZ Provenance for `★ QCM` and `qcm_trap`
- Tag a `KeyPoint` with `is_qcm_high_yield: true` (rendered as `★ QCM`) **only** when that exact concept is corroborated by verified MSQUIZ MCP tool results (`get_course_mcqs` or `get_qcm_traps`), and always include `"QCM"` in its `sources` list.
- Create a `qcm_trap` block **only** from real traps, exclusions, divergences, or justifications returned by MSQUIZ MCP tools, and populate `source_question_ids` exclusively with real `question_id` integers returned by those tools.
- Never invent or guess `question_id` integers.

## 4. Strict Read-Only Database Boundary
- Never modify any file or SQLite database inside `../MSQUIZ`. All database access must flow read-only through `mcp_server/msquiz_mcp.py`.
