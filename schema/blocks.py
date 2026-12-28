"""Strict Pydantic v2 models for the Modular Block Library.

Every medical course summary produced by the pipeline must validate against
``CourseSummaryDocument`` before reaching the deterministic Jinja2 renderer.
No raw HTML, CSS, or unvalidated structural extensions are permitted.
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SourceTag = Literal["PDF", "VOCAL", "QCM"]
ImageStatus = Literal["READY", "NEEDS_MANUAL_IMAGE"]

MAX_MINDMAP_DEPTH = 3
MAX_MINDMAP_WORDS_PER_NODE = 4
MIN_TABLE_COLUMNS = 2
MAX_TABLE_COLUMNS = 5
MIN_TABLE_ROWS = 2


class _StrictModel(BaseModel):
    """Base model forbidding undeclared fields and trimming outer whitespace."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )


class MindmapNode(_StrictModel):
    """Recursive node for the course overview mindmap."""

    label: str = Field(
        ...,
        min_length=1,
        description="Concise medical concept label (1 to 4 words maximum).",
    )
    children: list[MindmapNode] = Field(
        default_factory=list,
        description="Child concept nodes (subject to max tree depth of 3 levels).",
    )

    @field_validator("label")
    @classmethod
    def validate_word_count(cls, value: str) -> str:
        words = value.split()
        if not words:
            raise ValueError("Mindmap node label cannot be empty.")
        if len(words) > MAX_MINDMAP_WORDS_PER_NODE:
            raise ValueError(
                f"Mindmap node label exceeds {MAX_MINDMAP_WORDS_PER_NODE} words "
                f"(got {len(words)}): {value!r}"
            )
        return value

    def max_depth(self) -> int:
        """Return total tree depth starting from this node as level 1."""
        if not self.children:
            return 1
        return 1 + max(child.max_depth() for child in self.children)


MindmapNode.model_rebuild()


class OverviewMindmap(_StrictModel):
    """High-level mindmap rendered as Markmap (screen) and CSS Flexbox tree (print).

    Levels are counted inclusively from ``root`` (Level 1 -> Level 2 -> Level 3).
    Trees deeper than 3 levels are rejected to guarantee A4 print legibility.
    """

    root: MindmapNode = Field(
        ...,
        description="Root concept node (Level 1) containing main branches (Level 2) and leaves (Level 3).",
    )

    @model_validator(mode="after")
    def validate_tree_constraints(self) -> OverviewMindmap:
        if not self.root.children:
            raise ValueError("OverviewMindmap root must have at least one child branch.")
        depth = self.root.max_depth()
        if depth > MAX_MINDMAP_DEPTH:
            raise ValueError(
                f"OverviewMindmap exceeds maximum depth of {MAX_MINDMAP_DEPTH} levels (got {depth})."
            )
        return self


class KeyPoint(_StrictModel):
    """Single atomic medical fact with mandatory provenance tags."""

    text: str = Field(..., min_length=1)
    is_qcm_high_yield: bool = Field(
        default=False,
        description="True only when corroborated by verified MSQUIZ QCM results.",
    )
    sources: list[SourceTag] = Field(
        ...,
        min_length=1,
        description="Provenance tags among PDF, VOCAL, QCM.",
    )

    @field_validator("sources")
    @classmethod
    def deduplicate_sources(cls, value: list[SourceTag]) -> list[SourceTag]:
        seen: list[SourceTag] = []
        for tag in value:
            if tag not in seen:
                seen.append(tag)
        return seen

    @model_validator(mode="after")
    def validate_qcm_high_yield_provenance(self) -> KeyPoint:
        if self.is_qcm_high_yield and "QCM" not in self.sources:
            raise ValueError(
                "KeyPoint marked with is_qcm_high_yield=True must include 'QCM' in sources."
            )
        return self


class KeyPointsBlock(_StrictModel):
    """Bulleted list of atomic clinical facts with optional ★ QCM highlights."""

    type: Literal["key_points"] = "key_points"
    title: str | None = Field(default=None, min_length=1)
    items: list[KeyPoint] = Field(..., min_length=1)


class ComparisonTableBlock(_StrictModel):
    """Compact differential or classification table (2-5 columns, >=2 rows)."""

    type: Literal["comparison_table"] = "comparison_table"
    title: str = Field(..., min_length=1)
    headers: list[str] = Field(
        ...,
        description="Column headers (minimum 2, maximum 5).",
    )
    rows: list[list[str]] = Field(
        ...,
        description="Data rows (minimum 2; each row must match header column count).",
    )

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: list[str]) -> list[str]:
        if not (MIN_TABLE_COLUMNS <= len(value) <= MAX_TABLE_COLUMNS):
            raise ValueError(
                f"ComparisonTableBlock headers must have between {MIN_TABLE_COLUMNS} and "
                f"{MAX_TABLE_COLUMNS} columns (got {len(value)})."
            )
        for idx, header in enumerate(value):
            if not header.strip():
                raise ValueError(f"Header at index {idx} cannot be empty.")
        return value

    @field_validator("rows")
    @classmethod
    def validate_row_count(cls, value: list[list[str]]) -> list[list[str]]:
        if len(value) < MIN_TABLE_ROWS:
            raise ValueError(
                f"ComparisonTableBlock must contain at least {MIN_TABLE_ROWS} rows (got {len(value)})."
            )
        return value

    @model_validator(mode="after")
    def validate_rectangular_shape(self) -> ComparisonTableBlock:
        expected_cols = len(self.headers)
        for idx, row in enumerate(self.rows):
            if len(row) != expected_cols:
                raise ValueError(
                    f"Row {idx} has {len(row)} cells, expected {expected_cols} to match headers."
                )
        return self


class DecisionStep(_StrictModel):
    """Structured diagnostic or therapeutic decision step."""

    step_id: str = Field(..., min_length=1)
    label: str = Field(..., min_length=1)
    condition: str | None = None
    action: str = Field(..., min_length=1)
    yes_next: str | None = None
    no_next: str | None = None
    is_urgent: bool = False


class ClinicalAlgorithmBlock(_StrictModel):
    """Diagnostic or management algorithm via Mermaid code and/or structured steps."""

    type: Literal["clinical_algorithm"] = "clinical_algorithm"
    title: str = Field(..., min_length=1)
    mermaid_code: str | None = Field(default=None, min_length=1)
    steps: list[DecisionStep] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_algorithm_content(self) -> ClinicalAlgorithmBlock:
        has_mermaid = bool(self.mermaid_code and self.mermaid_code.strip())
        has_steps = len(self.steps) >= 2
        if not has_mermaid and not has_steps:
            raise ValueError(
                "ClinicalAlgorithmBlock requires either non-empty 'mermaid_code' "
                "or at least 2 structured 'steps'."
            )
        return self


class VocalCalloutBlock(_StrictModel):
    """Professor lecture note or oral exam emphasis from [VOCAL] transcripts."""

    type: Literal["vocal_callout"] = "vocal_callout"
    speaker_note: str = Field(..., min_length=1)
    emphasis: str = Field(..., min_length=1)


class QcmTrapBlock(_StrictModel):
    """High-yield exam trap paired with the winning clinical reflex and DB question IDs."""

    type: Literal["qcm_trap"] = "qcm_trap"
    trap: str = Field(..., min_length=1)
    reflex: str = Field(..., min_length=1)
    source_question_ids: list[int] = Field(
        ...,
        min_length=1,
        description="Verified Bot_question primary keys from MSQUIZ MCP tool results.",
    )

    @field_validator("source_question_ids")
    @classmethod
    def validate_question_ids(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("QcmTrapBlock requires at least one verified source_question_id.")
        deduped: list[int] = []
        for qid in value:
            if qid <= 0:
                raise ValueError(f"source_question_ids must be positive integers (got {qid}).")
            if qid not in deduped:
                deduped.append(qid)
        return deduped


class CuratedImageBlock(_StrictModel):
    """Validated medical figure or explicit manual-image placeholder."""

    type: Literal["curated_image"] = "curated_image"
    file_path: str | None = Field(default=None)
    caption: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1)
    status: ImageStatus

    @model_validator(mode="after")
    def validate_image_path_for_status(self) -> CuratedImageBlock:
        if self.status == "READY" and not (self.file_path and self.file_path.strip()):
            raise ValueError("CuratedImageBlock requires a non-empty 'file_path' when status='READY'.")
        return self


ContentBlock = Annotated[
    Union[
        KeyPointsBlock,
        ComparisonTableBlock,
        ClinicalAlgorithmBlock,
        VocalCalloutBlock,
        QcmTrapBlock,
        CuratedImageBlock,
    ],
    Field(discriminator="type"),
]


class Section(_StrictModel):
    """Dynamic thematic section composed exclusively of validated UI blocks."""

    heading: str = Field(..., min_length=1)
    blocks: list[ContentBlock] = Field(..., min_length=1)


class CourseSummaryDocument(_StrictModel):
    """Root validated document schema for a medical course summary."""

    course_id: int = Field(..., gt=0)
    module: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    year: str = Field(..., min_length=1)
    overview_mindmap: OverviewMindmap
    sections: list[Section] = Field(..., min_length=1)
