---
name: clinical-critic
description: >-
  Worker 4 adversarial medical audit skill. Use when auditing a draft
  CourseSummaryDocument JSON against raw [PDF]/[VOCAL] source text and MSQUIZ
  MCP outputs to detect dropped numbers, inverted contraindications, uncited
  claims, or invalid QCM provenance, producing a structured audit diff.
---

# Clinical Critic (Worker 4)

Perform a rigorous, evidence-based clinical audit of a draft `CourseSummaryDocument`
JSON against its exact raw sources and emit a structured audit diff before final
HTML/PDF rendering.

## Inputs
- Path to the draft `CourseSummaryDocument` JSON file.
- Raw `[PDF]` / `[VOCAL]` tagged source Markdown (if provided outside MSQUIZ).
- `course_id` from the draft JSON to re-verify against the `msquiz-readonly` MCP server.

## Audit Procedure

### 1. Reload Ground Truth Independently
1. Run deterministic schema validation first:
   ```bash
   .venv/bin/python -m renderer.render <draft.json> --validate-only
   ```
2. Independently fetch ground truth from `msquiz-readonly`:
   - `get_course_source_text(course_id)`
   - `get_course_mcqs(course_id, limit=40)`
   - `get_qcm_traps(course_id)`
3. Read all raw `[PDF]` / `[VOCAL]` source files supplied for the course.

### 2. Execute the 6-Point Clinical Audit Checklist
Inspect every node and block in the draft JSON and log every defect:

1. **Numbers, Cutoffs & Doses (`BLOCKING`)**:
   - Check every threshold, lab value, age, timing window, dosage, percentage, and unit against the raw sources.
   - Flag any **dropped critical cutoff**, altered inequality (`>` vs `≥`), wrong unit, or number absent from all sources.
2. **Contraindications & Polarity (`BLOCKING`)**:
   - Verify no contraindication, red flag, or exclusion ("SAUF") was inverted into an indication or silently weakened.
   - Verify first-line vs second-line diagnostics/treatments match the source exactly.
3. **Uncited or Fabricated Claims (`BLOCKING`)**:
   - Every clinical assertion must trace back to `[PDF]`, `[VOCAL]`, or verified MSQUIZ MCP outputs.
   - Flag any hallucinated `vocal_callout` when no `[VOCAL]` source exists, or any claim unsupported by the cited `sources` tags.
4. **QCM Provenance Integrity (`BLOCKING` / `MAJOR`)**:
   - Confirm every `is_qcm_high_yield: true` point has `"QCM"` in `sources` and matches actual tested concepts in `get_course_mcqs` / `get_qcm_traps`.
   - Confirm every `qcm_trap.source_question_ids` integer actually exists in the returned MSQUIZ results for this `course_id` and genuinely supports the stated `trap` and `reflex`.
   - If a referenced question has `keys_diverge: true` (`official_key != ai_key`), verify the trap notes or respects the nuance rather than stating an ambiguous answer as absolute fact.
5. **Deterministic Rendering Hygiene (`MAJOR`)**:
   - Reject any raw HTML tags (`<b>`, `<br>`, `<div>`, `<style>`) or Markdown formatting artifacts embedded inside JSON text fields.
   - Confirm `curated_image` blocks with `status: "READY"` point to an existing local file; otherwise require `status: "NEEDS_MANUAL_IMAGE"`.
6. **Completeness & Pedagogical Clarity (`MINOR`)**:
   - Identify high-frequency tested QCM concepts from `get_qcm_traps` that were omitted from the summary.

### 3. Output Format — Structured Audit Diff
Always return a structured report containing:
- **Header**: `course_id`, draft path, source inventory checked, and `VERDICT: PASS` or `VERDICT: REJECT_WITH_DIFF` (any `BLOCKING` finding forces `REJECT_WITH_DIFF`).
- **Findings Table**: severity (`BLOCKING`, `MAJOR`, `MINOR`), category, JSON Pointer path (e.g. `/sections/2/blocks/1/rows/0/2`), issue summary.
- **Structured Patch Diff**: a fenced `json` array of concrete edits:

```json
{
  "course_id": 692,
  "verdict": "REJECT_WITH_DIFF",
  "blocking_count": 1,
  "major_count": 0,
  "minor_count": 1,
  "findings": [
    {
      "id": "AUD-001",
      "severity": "BLOCKING",
      "category": "inverted_contraindication",
      "json_path": "/sections/1/blocks/0/items/3/text",
      "current_value": "...",
      "expected_value": "...",
      "source_evidence": "[PDF] / MSQUIZ Q#1234 exact quote",
      "rationale": "Source explicitly contraindicates X in Y."
    }
  ]
}
```
