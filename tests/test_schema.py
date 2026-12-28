"""Unit tests for strict Pydantic v2 validation in schema/blocks.py."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from schema.blocks import (
    ClinicalAlgorithmBlock,
    ComparisonTableBlock,
    CourseSummaryDocument,
    CuratedImageBlock,
    DecisionStep,
    KeyPoint,
    KeyPointsBlock,
    MindmapNode,
    OverviewMindmap,
    QcmTrapBlock,
    Section,
    VocalCalloutBlock,
)


def _valid_mindmap() -> dict:
    return {
        "root": {
            "label": "Occlusion intestinale aiguë",
            "children": [
                {
                    "label": "Mécanismes",
                    "children": [
                        {"label": "Obstruction simple"},
                        {"label": "Strangulation vasculaire"},
                    ],
                },
                {
                    "label": "Diagnostic",
                    "children": [
                        {"label": "Clinique et ASP"},
                        {"label": "TDM de référence"},
                    ],
                },
            ],
        }
    }


def _valid_document_payload() -> dict:
    return {
        "course_id": 692,
        "module": "Unité Gastrologie",
        "title": "L'occlusion intestinale",
        "year": "3ème Année",
        "overview_mindmap": _valid_mindmap(),
        "sections": [
            {
                "heading": "Physiopathologie",
                "blocks": [
                    {
                        "type": "key_points",
                        "items": [
                            {
                                "text": "La strangulation compromet la vascularisation de l'anse.",
                                "is_qcm_high_yield": True,
                                "sources": ["PDF", "QCM"],
                            }
                        ],
                    },
                    {
                        "type": "comparison_table",
                        "title": "Obstruction vs Strangulation",
                        "headers": ["Critère", "Obstruction", "Strangulation"],
                        "rows": [
                            ["Vascularisation", "Préservée initialement", "Compromise d'emblée"],
                            ["Risque de sphacèle", "Tardif", "Rapide (urgence)"],
                        ],
                    },
                    {
                        "type": "clinical_algorithm",
                        "title": "Orientation initiale",
                        "steps": [
                            {
                                "step_id": "S1",
                                "label": "Évaluation hémodynamique",
                                "action": "Rechercher un état de choc ou une défense abdominale.",
                                "is_urgent": True,
                            },
                            {
                                "step_id": "S2",
                                "label": "Réanimation et aspiration",
                                "action": "Pose de sonde nasogastrique et remplissage vasculaire.",
                            },
                        ],
                    },
                    {
                        "type": "vocal_callout",
                        "speaker_note": "Bien distinguer grêle (central) et côlon (périphérique) à l'ASP.",
                        "emphasis": "Insistance examen",
                    },
                    {
                        "type": "qcm_trap",
                        "trap": "Confondre arrêt des matières et des gaz avec une complication évolutive.",
                        "reflex": "C'est un signe cardinal du syndrome occlusif, pas une complication.",
                        "source_question_ids": [15509],
                    },
                    {
                        "type": "curated_image",
                        "file_path": None,
                        "caption": "Niveaux hydro-aériques grêliques vs coliques sur ASP.",
                        "source": "Diapo cours 4-occlusion intestinale aigue.pdf",
                        "status": "NEEDS_MANUAL_IMAGE",
                    },
                ],
            }
        ],
    }


def test_valid_course_summary_document_passes() -> None:
    doc = CourseSummaryDocument.model_validate(_valid_document_payload())
    assert doc.course_id == 692
    assert doc.overview_mindmap.root.max_depth() == 3
    assert len(doc.sections[0].blocks) == 6
    assert isinstance(doc.sections[0].blocks[0], KeyPointsBlock)
    assert isinstance(doc.sections[0].blocks[1], ComparisonTableBlock)
    assert isinstance(doc.sections[0].blocks[2], ClinicalAlgorithmBlock)
    assert isinstance(doc.sections[0].blocks[3], VocalCalloutBlock)
    assert isinstance(doc.sections[0].blocks[4], QcmTrapBlock)
    assert isinstance(doc.sections[0].blocks[5], CuratedImageBlock)


def test_mindmap_rejects_more_than_three_levels() -> None:
    deep_mindmap = {
        "root": {
            "label": "Level One",
            "children": [
                {
                    "label": "Level Two",
                    "children": [
                        {
                            "label": "Level Three",
                            "children": [
                                {"label": "Level Four"},
                            ],
                        }
                    ],
                }
            ],
        }
    }
    with pytest.raises(ValidationError, match="maximum depth of 3"):
        OverviewMindmap.model_validate(deep_mindmap)


@pytest.mark.parametrize(
    "bad_label",
    [
        "un deux trois quatre cinq",
        "Occlusion intestinale aiguë mécanique grave",
        "one two three four five six",
    ],
)
def test_mindmap_rejects_more_than_four_words_per_node(bad_label: str) -> None:
    with pytest.raises(ValidationError, match="exceeds 4 words"):
        MindmapNode(label=bad_label)

    # Also rejected at leaf level inside OverviewMindmap
    payload = _valid_mindmap()
    payload["root"]["children"][0]["children"][0]["label"] = bad_label
    with pytest.raises(ValidationError, match="exceeds 4 words"):
        OverviewMindmap.model_validate(payload)


def test_mindmap_rejects_root_without_children() -> None:
    with pytest.raises(ValidationError, match="at least one child branch"):
        OverviewMindmap(root=MindmapNode(label="Occlusion seule", children=[]))


def test_comparison_table_rejects_more_than_five_columns() -> None:
    with pytest.raises(ValidationError, match="between 2 and 5 columns"):
        ComparisonTableBlock(
            title="Too wide",
            headers=["C1", "C2", "C3", "C4", "C5", "C6"],
            rows=[
                ["1", "2", "3", "4", "5", "6"],
                ["a", "b", "c", "d", "e", "f"],
            ],
        )


def test_comparison_table_rejects_fewer_than_two_columns() -> None:
    with pytest.raises(ValidationError, match="between 2 and 5 columns"):
        ComparisonTableBlock(
            title="Too narrow",
            headers=["OnlyOne"],
            rows=[["a"], ["b"]],
        )


def test_comparison_table_rejects_fewer_than_two_rows() -> None:
    with pytest.raises(ValidationError, match="at least 2 rows"):
        ComparisonTableBlock(
            title="Single row",
            headers=["Critère", "Valeur"],
            rows=[["Siège", "Grêle"]],
        )


def test_comparison_table_rejects_ragged_row() -> None:
    with pytest.raises(ValidationError, match="expected 3 to match headers"):
        ComparisonTableBlock(
            title="Ragged",
            headers=["A", "B", "C"],
            rows=[
                ["1", "2", "3"],
                ["4", "5"],
            ],
        )


def test_key_point_high_yield_requires_qcm_source() -> None:
    with pytest.raises(ValidationError, match="must include 'QCM'"):
        KeyPoint(
            text="Claim tagged high yield without QCM provenance.",
            is_qcm_high_yield=True,
            sources=["PDF"],
        )


def test_qcm_trap_requires_positive_source_question_ids() -> None:
    with pytest.raises(ValidationError):
        QcmTrapBlock(trap="Trap", reflex="Reflex", source_question_ids=[])
    with pytest.raises(ValidationError, match="positive integers"):
        QcmTrapBlock(trap="Trap", reflex="Reflex", source_question_ids=[0])


def test_curated_image_ready_requires_file_path() -> None:
    with pytest.raises(ValidationError, match="requires a non-empty 'file_path'"):
        CuratedImageBlock(
            file_path=None,
            caption="Radiographie ASP",
            source="Cours",
            status="READY",
        )

    placeholder = CuratedImageBlock(
        file_path=None,
        caption="Radiographie ASP",
        source="Cours",
        status="NEEDS_MANUAL_IMAGE",
    )
    assert placeholder.status == "NEEDS_MANUAL_IMAGE"


def test_clinical_algorithm_requires_mermaid_or_two_steps() -> None:
    with pytest.raises(ValidationError, match="either non-empty 'mermaid_code' or at least 2"):
        ClinicalAlgorithmBlock(
            title="Empty algo",
            steps=[DecisionStep(step_id="S1", label="Only one", action="Wait")],
        )

    mermaid_only = ClinicalAlgorithmBlock(
        title="Mermaid algo",
        mermaid_code="flowchart TD\n  A[Suspicion OIA] --> B[TDM]",
    )
    assert mermaid_only.mermaid_code is not None


def test_extra_fields_forbidden_everywhere() -> None:
    payload = _valid_document_payload()
    payload["custom_css"] = "body { color: red; }"
    with pytest.raises(ValidationError):
        CourseSummaryDocument.model_validate(payload)
