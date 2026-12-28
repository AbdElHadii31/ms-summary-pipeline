"""Mocked unit & integration tests for Milestone 2 (Ingestion + DeepSeek Orchestrator)."""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ingestion.bundle import build_bundle
from ingestion.datalab_client import DatalabClient, validate_mode
from ingestion.ingest import ingest_pdf, ingest_vocals
from ingestion.vocal_transcribe import ApiTranscriber, clean_transcript
from mcp_server.msquiz_mcp import DEFAULT_DB_PATH
from pipeline.llm import DeepSeekClient, LLMResponse, TokenUsage, UsageLedger, usage_from_api
from pipeline.run_course import PipelineError, run_course_pipeline

REAL_DB_AVAILABLE = DEFAULT_DB_PATH.is_file()

# 1x1 transparent PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | str) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if isinstance(payload, dict) else str(payload)

    def json(self) -> Any:
        if isinstance(self._payload, dict):
            return self._payload
        return json.loads(self._payload)


class _FakeDatalabSession:
    def __init__(self, polls_before_complete: int = 2) -> None:
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []
        self._polls_before_complete = polls_before_complete

    def post(self, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.post_calls.append({"url": url, "data": kwargs.get("data"), "headers": kwargs.get("headers")})
        return _FakeHttpResponse(
            200,
            {
                "success": True,
                "request_check_url": "https://www.datalab.to/api/v1/convert/job-123",
            },
        )

    def get(self, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.get_calls.append(url)
        if len(self.get_calls) <= self._polls_before_complete:
            return _FakeHttpResponse(200, {"status": "processing"})
        return _FakeHttpResponse(
            200,
            {
                "status": "complete",
                "success": True,
                "page_count": 2,
                "markdown": (
                    "{0}------------------------------------------------\n"
                    "# Occlusion intestinale\nContenu page 1.\n"
                    "{1}------------------------------------------------\n"
                    "Contenu page 2 avec figure ![ASP](fig_asp.png)."
                ),
                "images": {
                    "fig_asp.png": base64.b64encode(_TINY_PNG).decode("ascii"),
                },
            },
        )


class _SequenceLLM:
    """Deterministic fake LLMClient returning pre-scripted JSON replies and recording messages."""

    def __init__(self, replies: list[tuple[dict[str, Any] | str, TokenUsage]], model: str = "deepseek-flash") -> None:
        self.model = model
        self._replies = list(replies)
        self.calls: list[list[dict[str, str]]] = []

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: float = 0.2,
        json_mode: bool = True,
    ) -> LLMResponse:
        assert json_mode is True
        self.calls.append(copy.deepcopy(messages))
        if not self._replies:
            raise AssertionError("Unexpected extra LLM call")
        body, usage = self._replies.pop(0)
        content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return LLMResponse(content=content, usage=usage)


def _valid_summary_payload() -> dict[str, Any]:
    return {
        "course_id": 692,
        "module": "Unité Gastrologie",
        "title": "L'occlusion intestinale",
        "year": "3ème Année",
        "overview_mindmap": {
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
                        "label": "Prise en charge",
                        "children": [
                            {"label": "Aspiration gastrique"},
                            {"label": "Chirurgie si strangulation"},
                        ],
                    },
                ],
            }
        },
        "sections": [
            {
                "heading": "Physiopathologie et Traitement",
                "blocks": [
                    {
                        "type": "key_points",
                        "title": "Points clés",
                        "items": [
                            {
                                "text": "**Occlusion mécanique** : représente **90–95%** des OIA (obstruction ou strangulation).",
                                "is_qcm_high_yield": True,
                                "sources": ["PDF", "QCM"],
                            },
                            {
                                "text": "**Aspiration gastrique** : mesure médicale préalable **indispensable (+++)** avec remplissage.",
                                "is_qcm_high_yield": False,
                                "sources": ["PDF"],
                            },
                        ],
                    },
                    {
                        "type": "comparison_table",
                        "title": "Grêle vs Côlon",
                        "headers": ["Paramètre", "Intestin grêle", "Côlon"],
                        "rows": [
                            ["NHA à l'ASP", "Centraux, plus **larges** que hauts", "Périphériques, plus **hauts** que larges"],
                            ["Fréquence", "**3 à 4 fois** plus fréquente", "Moins fréquente"],
                        ],
                    },
                    {
                        "type": "qcm_trap",
                        "trap": "Qualifier l'insuffisance respiratoire de l'OIA de trouble **obstructif**.",
                        "reflex": "C'est une insuffisance respiratoire **RESTRICTIVE** par refoulement diaphragmatique.",
                        "source_question_ids": [15507],
                    },
                ],
            }
        ],
    }


# --------------------------------------------------------------------------- 1. Datalab SHA-256 caching
def test_datalab_sha256_cache_prevents_double_billing(tmp_path: Path) -> None:
    pdf_a = tmp_path / "cours_original.pdf"
    pdf_b = tmp_path / "cours_renamed_copy.pdf"
    pdf_bytes = b"%PDF-1.4\nfake-medical-course-slides-bytes\n%%EOF"
    pdf_a.write_bytes(pdf_bytes)
    pdf_b.write_bytes(pdf_bytes)

    session = _FakeDatalabSession(polls_before_complete=2)
    sleeps: list[float] = []
    client = DatalabClient(
        api_key="dl-test-key",
        cache_dir=tmp_path / "workspace" / ".cache" / "datalab",
        session=session,
        sleep=sleeps.append,
        poll_initial=1.0,
        poll_factor=2.0,
    )

    # First run: calls /api/v1/convert, polls with backoff, saves pdf.md + extracted PNG
    res1 = ingest_pdf(692, pdf_a, client=client, mode="fast", workspace_root=tmp_path / "workspace")
    assert res1.cached is False
    assert client.api_calls == 1
    assert len(session.post_calls) == 1
    assert session.post_calls[0]["url"].endswith("/api/v1/convert")
    assert session.post_calls[0]["data"]["mode"] == "fast"
    assert sleeps == [1.0, 2.0]

    pdf_md = (tmp_path / "workspace" / "692" / "sources" / "pdf.md").read_text(encoding="utf-8")
    assert pdf_md.startswith('[PDF] source="cours_original.pdf"')
    assert "[PDF p.1]" in pdf_md
    assert "[PDF p.2]" in pdf_md

    raw_img = tmp_path / "workspace" / "692" / "images" / "raw" / "fig_asp.png"
    assert raw_img.is_file() and raw_img.read_bytes() == _TINY_PNG

    # Second run with identical bytes under a different filename: 100% cache hit, zero API call!
    res2 = ingest_pdf(692, pdf_b, client=client, mode="fast", workspace_root=tmp_path / "workspace")
    assert res2.cached is True
    assert res2.sha256 == res1.sha256
    assert client.api_calls == 1
    assert len(session.post_calls) == 1
    assert "fig_asp.png" in res2.images


def test_datalab_rejects_lite_mode() -> None:
    assert validate_mode("fast") == "fast"
    assert validate_mode("balanced") == "balanced"
    with pytest.raises(ValueError, match="lite"):
        validate_mode("lite")


# --------------------------------------------------------------------------- 2. Vocal + Bundle
def test_vocal_transcription_cleaning_caching_and_bundle_merge(tmp_path: Path) -> None:
    audio = tmp_path / "note_prof.ogg"
    audio.write_bytes(b"OggS-fake-voice-note")

    post_count = 0

    class _FakeAudioSession:
        def post(self, url: str, **kwargs: Any) -> _FakeHttpResponse:
            nonlocal post_count
            post_count += 1
            return _FakeHttpResponse(
                200,
                {"text": "euh alors en examen , retenez que la TDM est l'examen de référence . hum voilà."},
            )

    transcriber = ApiTranscriber("https://api.example/v1/audio/transcriptions", api_key="k", session=_FakeAudioSession())
    ws = tmp_path / "workspace"

    first = ingest_vocals(692, [audio], transcriber=transcriber, workspace_root=ws)
    assert len(first) == 1 and first[0].cached is False
    assert post_count == 1
    assert "euh" not in first[0].text.lower()
    assert "TDM" in first[0].text

    # Re-running hits SHA-256 vocal cache
    second = ingest_vocals(692, [audio], transcriber=transcriber, workspace_root=ws)
    assert second[0].cached is True
    assert post_count == 1

    # Add local pdf.md and merge into bundle.md
    (ws / "692" / "sources" / "pdf.md").write_text("[PDF] source=\"cours.pdf\"\n\nTexte PDF.", encoding="utf-8")
    info = build_bundle(692, workspace_root=ws, msquiz_fallback=False)
    assert info.pdf_origin == "local"
    assert info.vocal_origin == "local"
    bundle = info.path.read_text(encoding="utf-8")
    assert "## [PDF] SOURCES" in bundle
    assert "## [VOCAL] SOURCES" in bundle
    assert "[VOCAL]" in bundle

    assert clean_transcript("  euh bonjour , test . ") == "Bonjour, test."


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_bundle_falls_back_to_msquiz_course_source_document(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    info = build_bundle(692, workspace_root=ws, db_path=DEFAULT_DB_PATH, msquiz_fallback=True)
    assert info.pdf_origin == "msquiz"
    assert info.pdf_chars > 1000
    assert info.vocal_origin == "none"
    assert "[PDF]" in info.path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- 3. Pydantic auto-repair loop
@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_writer_auto_repair_loop_fixes_invalid_mindmap_and_table(tmp_path: Path) -> None:
    broken = _valid_summary_payload()
    # Violate mindmap (>4 words AND >3 levels) + comparison_table (>5 columns)
    broken["overview_mindmap"]["root"]["children"][0]["children"][0]["label"] = (
        "Obstruction mécanique intestinale aiguë très sévère"
    )
    broken["overview_mindmap"]["root"]["children"][0]["children"][0]["children"] = [
        {"label": "Niveau quatre interdit"}
    ]
    broken["sections"][0]["blocks"][1]["headers"] = ["C1", "C2", "C3", "C4", "C5", "C6"]
    broken["sections"][0]["blocks"][1]["rows"] = [
        ["1", "2", "3", "4", "5", "6"],
        ["a", "b", "c", "d", "e", "f"],
    ]

    repaired = _valid_summary_payload()

    llm = _SequenceLLM(
        [
            (broken, TokenUsage(prompt=3000, cache_hit=0, cache_miss=3000, completion=800)),
            (repaired, TokenUsage(prompt=4100, cache_hit=3000, cache_miss=1100, completion=780)),
        ]
    )

    result = run_course_pipeline(
        692,
        llm=llm,
        workspace_root=tmp_path / "workspace",
        db_path=DEFAULT_DB_PATH,
        skip_critic=True,
        render_pdf_output=False,
    )

    assert result.repairs_used == 1
    assert result.critic_report_path is None
    assert len(llm.calls) == 2

    # Verify prefix-cache preservation: system prompt and initial user message are byte-identical
    assert llm.calls[0][0]["content"] == llm.calls[1][0]["content"]
    assert llm.calls[0][1]["content"] == llm.calls[1][1]["content"]

    # Verify repair turn passes exact Pydantic validation errors for mindmap + table
    repair_prompt = llm.calls[1][-1]["content"]
    assert "VALIDATION ERRORS" in repair_prompt
    assert "exceeds 4 words" in repair_prompt
    assert "between 2 and 5 columns" in repair_prompt

    assert result.summary_json.is_file()
    assert result.summary_html.is_file()
    assert result.ledger.total.cache_hit == 3000
    assert result.ledger.calls == {"writer": 1, "writer_repair": 1}


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_writer_exhausting_max_repairs_raises_pipeline_error(tmp_path: Path) -> None:
    broken = _valid_summary_payload()
    broken["overview_mindmap"]["root"]["label"] = "un deux trois quatre cinq six"

    llm = _SequenceLLM(
        [
            (broken, TokenUsage(prompt=100, cache_miss=100, completion=50)),
            (broken, TokenUsage(prompt=150, cache_hit=100, cache_miss=50, completion=50)),
            (broken, TokenUsage(prompt=200, cache_hit=150, cache_miss=50, completion=50)),
        ]
    )

    with pytest.raises(PipelineError, match="after 2 repair attempt"):
        run_course_pipeline(
            692,
            llm=llm,
            workspace_root=tmp_path / "workspace",
            db_path=DEFAULT_DB_PATH,
            skip_critic=True,
            render_pdf_output=False,
            max_repairs=2,
        )
    assert len(llm.calls) == 3  # initial + 2 repairs


# --------------------------------------------------------------------------- 4. Clinical Critic catches inverted contraindication
@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_clinical_critic_catches_and_patches_inverted_contraindication(tmp_path: Path) -> None:
    draft_with_inverted_ci = _valid_summary_payload()
    bad_bullet = (
        "**Aspiration gastrique** : formellement **contre-indiquée** devant toute occlusion "
        "intestinale aiguë mécanique."
    )
    fixed_bullet = (
        "**Aspiration gastrique** : mesure médicale préalable **indispensable (+++)** avec "
        "réanimation hydro-électrolytique."
    )
    draft_with_inverted_ci["sections"][0]["blocks"][0]["items"][1]["text"] = bad_bullet

    critic_reply = {
        "verdict": "REJECT_WITH_DIFF",
        "findings": [
            {
                "id": "AUD-001",
                "severity": "BLOCKING",
                "category": "inverted_contraindication",
                "json_path": "/sections/0/blocks/0/items/1/text",
                "current_value": bad_bullet,
                "expected_value": fixed_bullet,
                "source_evidence": "[PDF] Le temps du traitement médical préalable comprend : Aspiration gastrique +++",
                "rationale": "Le brouillon inverse une indication majeure du cours en contre-indication.",
            }
        ],
    }

    patch_reply = {
        "patches": [
            {
                "json_path": "/sections/0/blocks/0/items/1/text",
                "new_value": fixed_bullet,
            }
        ]
    }

    llm = _SequenceLLM(
        [
            (draft_with_inverted_ci, TokenUsage(prompt=4000, cache_hit=0, cache_miss=4000, completion=900)),
            (critic_reply, TokenUsage(prompt=4900, cache_hit=3900, cache_miss=1000, completion=220)),
            (patch_reply, TokenUsage(prompt=4300, cache_hit=3900, cache_miss=400, completion=90)),
        ]
    )

    result = run_course_pipeline(
        692,
        llm=llm,
        workspace_root=tmp_path / "workspace",
        db_path=DEFAULT_DB_PATH,
        skip_critic=False,
        final_student=True,
        render_pdf_output=True,
    )

    assert result.repairs_used == 0
    assert result.critic_verdict == "REJECT_WITH_DIFF"
    assert result.patches_applied == 1
    assert result.critic_report_path is not None and result.critic_report_path.is_file()

    report_disk = json.loads(result.critic_report_path.read_text(encoding="utf-8"))
    assert report_disk["blocking_count"] == 1
    assert report_disk["patched"] is True
    assert report_disk["findings"][0]["category"] == "inverted_contraindication"

    # Final validated JSON & rendered HTML/PDF reflect the patched correction
    final_json = json.loads(result.summary_json.read_text(encoding="utf-8"))
    final_text = final_json["sections"][0]["blocks"][0]["items"][1]["text"]
    assert final_text == fixed_bullet
    assert "contre-indiquée" not in final_text

    html = result.summary_html.read_text(encoding="utf-8")
    assert "contre-indiquée" not in html
    assert "<strong>indispensable (+++)</strong>" in html

    assert result.summary_pdf is not None and result.summary_pdf.is_file()
    assert result.summary_pdf.read_bytes().startswith(b"%PDF-")

    # Prefix-cache check: system prompt identical across writer, critic, and patch
    assert llm.calls[0][0]["content"] == llm.calls[1][0]["content"] == llm.calls[2][0]["content"]
    assert result.ledger.calls == {"writer": 1, "critic": 1, "critic_patch": 1}
    assert result.cost_log_path.is_file()


# --------------------------------------------------------------------------- 5. DeepSeekClient + Ledger
def test_deepseek_client_sends_non_thinking_json_mode_and_parses_cache_usage() -> None:
    captured: dict[str, Any] = {}

    class _FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'), finish_reason="stop")],
                usage=SimpleNamespace(
                    prompt_tokens=2000,
                    prompt_cache_hit_tokens=1500,
                    prompt_cache_miss_tokens=500,
                    completion_tokens=300,
                ),
            )

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    client = DeepSeekClient(api_key="test-key", model="deepseek-flash", thinking=False, client=fake_openai)

    resp = client.chat([{"role": "user", "content": "hi"}], max_tokens=1024, temperature=0.2, json_mode=True)
    assert resp.content == '{"ok": true}'
    assert captured["model"] == "deepseek-flash"
    assert captured["response_format"] == {"type": "json_object"}
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}
    assert captured["temperature"] == 0.2
    assert resp.usage == TokenUsage(prompt=2000, cache_hit=1500, cache_miss=500, completion=300)

    ledger = UsageLedger("deepseek-flash")
    ledger.record("writer", resp.usage)
    summary = ledger.summary()
    assert summary["cache_hit_tokens"] == 1500
    assert summary["estimated_cost_usd_offpeak"] > 0
    assert "prefix-cache hit rate: 75.0%" in ledger.format_report()
    assert usage_from_api(None) == TokenUsage()


def test_resolve_finding_pointer_recovers_miscounted_array_index() -> None:
    from pipeline.run_course import CriticFinding, resolve_finding_pointer

    draft = _valid_summary_payload()
    # Critic miscounted /sections/10/blocks/0/trap (actual path is /sections/0/blocks/2/trap)
    finding = CriticFinding(
        id="AUD-009",
        severity="BLOCKING",
        category="inverted_mechanism",
        json_path="/sections/10/blocks/0/trap",
        current_value=draft["sections"][0]["blocks"][2]["trap"],
        expected_value="Corrected trap text.",
    )
    resolved, actual = resolve_finding_pointer(draft, finding)
    assert resolved == "/sections/0/blocks/2/trap"
    assert actual == draft["sections"][0]["blocks"][2]["trap"]

