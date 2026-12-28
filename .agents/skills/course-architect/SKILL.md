---
name: course-architect
description: >-
  Worker 3 skill for synthesizing a grounded medical course summary into a
  validated CourseSummaryDocument JSON file. Use when asked to draft, generate,
  or update a structured medical course summary from MSQUIZ MCP data and tagged
  [PDF]/[VOCAL] source Markdown. Enforces scannable editorial writing rules.
---

# Course Architect (Worker 3)

Synthesize verified faculty course material and MSQUIZ exam intelligence into a
strictly validated `CourseSummaryDocument` JSON matching `schema/blocks.py`.
The output is rendered like a premium revision sheet (Osmosis / AMBOSS style):
students scan it, so **every sentence must be scannable**.

## Inputs
- Target `course_id` (or course title / module query to resolve via `list_courses`).
- Optional local tagged source Markdown containing `[PDF]` and/or `[VOCAL]` excerpts.

## Procedure

### 1. Resolve Course & Gather Verified Evidence
1. If `course_id` is not given, call `list_courses(year_slug=..., module_query=...)`
   on the `msquiz-readonly` MCP server to identify the exact `course_id`, `year_name`,
   `module_name`, and `course_name`.
2. Call all three read-only MSQUIZ MCP tools for that `course_id`:
   - `get_course_source_text(course_id)` — pre-extracted `[PDF]` faculty text if available.
   - `get_course_mcqs(course_id, limit=40)` — stems, options, `official_key`, `ai_key`, justifications.
   - `get_qcm_traps(course_id)` — `high_frequency_concepts`, `flagged_or_tricky_questions`, `justifications`.
3. Read any additional `[PDF]` / `[VOCAL]` tagged Markdown files supplied in the task.
4. Note questions where `official_key != ai_key` (divergent keys) and treat them with care.

### 2. Architect the Modular Block JSON
Build one JSON object conforming strictly to `CourseSummaryDocument`:
- **Metadata**: exact `course_id`, `module`, `title`, `year` from MSQUIZ.
- **`overview_mindmap`**: `root` (L1) → branches (L2) → leaves (L3). Hard limits:
  **≤ 3 levels** and **≤ 4 words per node label**. Plain text only (no `**`).
- **`sections`**, ordered clinically (e.g. Définition → Physiopathologie → Diagnostic →
  Prise en charge → Pièges QCM), using the blocks below.

### 3. Editorial Writing Rules (MANDATORY)

Text fields support **only** inline `**bold**` (rendered as `<strong>`). Never write
HTML, CSS, Markdown headings, lists, or links in any field.

**`key_points` items**
- Every item MUST start with a bold concept lead-in followed by ` : ` —
  e.g. `**Occlusion mécanique** : 90–95% des cas …`.
- Bold the critical payload inside the sentence: thresholds, percentages, gold-standard
  exams, exclusions and decisive qualifiers — e.g. `**90–95%**`, `**TDM**`, `**RESTRICTIF**`,
  `**jamais**`, `**sauf**`.
- Keep each bullet to **1–2 lines**. Split dense paragraphs into several bullets, or move
  multi-attribute content into a `comparison_table`.
- `is_qcm_high_yield: true` only when supported by MSQUIZ MCP output, and `"QCM"` must be in `sources`.

**`comparison_table`**
- Use only for **≥ 2 items × ≥ 2 attributes** (differentials, classifications, clinical scores).
  Max **5 columns**, **≥ 2 rows**. Never force a filler table for linear content.
- First column = the item being compared (rendered bold automatically). Bold decisive cells with `**…**`.

**`clinical_algorithm`**
- Prefer structured `steps` (≥ 2). Keep `label` short and bold-led; mark emergencies `is_urgent: true`.
- Use `yes_next` / `no_next` for decision branches (rendered as side-by-side OUI / NON cards);
  write them as short imperative outcomes, not raw arrows.

**`vocal_callout`**: only if `[VOCAL]` source exists; never invent a professor's words.

**`qcm_trap`**
- `trap` = the tempting wrong belief; `reflex` = the one-line correct rule. Bold the decisive term in each.
- `source_question_ids` = real `question_id` integers returned by MSQUIZ tools. Never guess.

**`curated_image`**: use `status: "NEEDS_MANUAL_IMAGE"` with `file_path: null` unless a verified asset exists.

### 4. Clinical Grounding (non-negotiable)
Every number, dose, threshold, classification, contraindication and every `qcm_trap` must come from
`[PDF]`, `[VOCAL]`, or verified MSQUIZ MCP tool output. **Never invent facts.** If a value is absent
from the sources, omit it. Preserve units, inequalities and negations exactly.

### 5. Validate Deterministically
Write the draft to `output/course_<id>_draft.json` and validate:

```bash
.venv/bin/python -m renderer.render output/course_<id>_draft.json --validate-only
```

Fix every Pydantic error and re-run until exit code `0`.

### 6. Hand Off & Render
- Hand the validated draft to the `clinical-critic` skill (Worker 4) for adversarial audit.
- After `VERDICT: PASS` (or after applying its audit diff and re-validating), render:

```bash
.venv/bin/python -m renderer.render output/course_<id>.json \
  --html output/course_<id>.html \
  --pdf output/course_<id>.pdf \
  --final-student
```

`--final-student` hides unresolved `NEEDS_MANUAL_IMAGE` notes; omit it for working drafts.
Append `?debug=1` to the HTML URL to reveal provenance (`sources`, `source_question_ids`) on screen only.
