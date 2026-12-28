"""Telegram voice-note / audio transcription -> clean French `[VOCAL]` Markdown.

Backends (first available wins):
1. Remote OpenAI-compatible transcription API: ``TRANSCRIBE_API_URL`` (+ ``TRANSCRIBE_API_KEY``,
   ``TRANSCRIBE_MODEL`` default ``whisper-1``).
2. Local ``faster-whisper`` (``TRANSCRIBE_LOCAL_MODEL`` default ``small``) when the package is installed.

Transcripts are cached per audio-file SHA-256 so re-runs never re-bill / re-transcribe.
No LLM rewriting happens here: cleaning is limited to whitespace/punctuation and filler removal
so nothing the professor said can be altered or invented.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

SUPPORTED_EXTENSIONS = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".webm"}
DEFAULT_PROMPT = "Cours de médecine en français : terminologie médicale, signes cliniques, examens et traitements."


class TranscriptionError(RuntimeError):
    pass


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio_path: Path) -> str: ...


# --------------------------------------------------------------------------- cleaning
_FILLER_RE = re.compile(r"\b(?:euh+|heu+|hum+|hmm+|ben|bah)\b[,.]?\s*", re.IGNORECASE)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def clean_transcript(text: str, sentences_per_paragraph: int = 4) -> str:
    """Conservative cleanup: collapse whitespace, drop spoken fillers, fix spacing, paragraph the text."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = _FILLER_RE.sub("", text)
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    sentences = _SENTENCE_SPLIT_RE.split(text)
    paragraphs = [
        " ".join(sentences[i : i + sentences_per_paragraph]) for i in range(0, len(sentences), sentences_per_paragraph)
    ]
    return "\n\n".join(paragraphs)


# --------------------------------------------------------------------------- backends
class ApiTranscriber:
    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        model: str = "whisper-1",
        language: str = "fr",
        prompt: str | None = DEFAULT_PROMPT,
        session: Any | None = None,
        timeout: float = 600.0,
    ) -> None:
        self.url = url
        self.api_key = api_key
        self.model = model
        self.language = language
        self.prompt = prompt
        self.timeout = timeout
        self._session = session
        self.name = f"api:{model}"

    @property
    def session(self) -> Any:
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def transcribe(self, audio_path: Path) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = {"model": self.model, "language": self.language, "response_format": "json"}
        if self.prompt:
            data["prompt"] = self.prompt
        with open(audio_path, "rb") as handle:
            response = self.session.post(
                self.url, headers=headers, files={"file": (audio_path.name, handle)}, data=data, timeout=self.timeout
            )
        if response.status_code >= 400:
            raise TranscriptionError(f"Transcription API error (HTTP {response.status_code}): {response.text[:300]}")
        try:
            return str(response.json().get("text", ""))
        except ValueError:
            return response.text


class LocalWhisperTranscriber:
    def __init__(self, model_size: str = "small", language: str = "fr") -> None:
        self.model_size = model_size
        self.language = language
        self.name = f"faster-whisper:{model_size}"
        self._model: Any | None = None

    def transcribe(self, audio_path: Path) -> str:
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.model_size, device="auto", compute_type="int8")
        segments, _info = self._model.transcribe(str(audio_path), language=self.language, vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments)


def pick_transcriber(env: dict[str, str] | None = None, session: Any | None = None) -> Transcriber:
    import os

    env = dict(os.environ) if env is None else env
    url = (env.get("TRANSCRIBE_API_URL") or "").strip()
    if url:
        return ApiTranscriber(
            url=url,
            api_key=(env.get("TRANSCRIBE_API_KEY") or "").strip() or None,
            model=(env.get("TRANSCRIBE_MODEL") or "whisper-1").strip(),
            session=session,
        )
    try:
        import faster_whisper  # noqa: F401
    except ImportError as exc:
        raise TranscriptionError(
            "No transcription backend available. Set TRANSCRIBE_API_URL (+ TRANSCRIBE_API_KEY) in .env, "
            "or install the local fallback with: pip install faster-whisper"
        ) from exc
    return LocalWhisperTranscriber(model_size=(env.get("TRANSCRIBE_LOCAL_MODEL") or "small").strip())


# --------------------------------------------------------------------------- orchestration
@dataclass
class VocalTranscript:
    source: str
    sha256: str
    transcriber: str
    text: str
    cached: bool


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def transcribe_files(paths: list[str | Path], transcriber: Transcriber, cache_dir: str | Path) -> list[VocalTranscript]:
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    results: list[VocalTranscript] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"Audio file not found: {path}")
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise TranscriptionError(f"Unsupported audio format {path.suffix!r} for {path.name}.")
        sha = _sha256(path)
        backend_key = re.sub(r"[^A-Za-z0-9._-]", "_", transcriber.name)
        cache_file = cache / f"{sha}-{backend_key}.json"
        if cache_file.is_file():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            results.append(VocalTranscript(path.name, sha, transcriber.name, cached["text"], cached=True))
            continue
        text = clean_transcript(transcriber.transcribe(path))
        if not text:
            raise TranscriptionError(f"Empty transcript for {path.name}.")
        cache_file.write_text(json.dumps({"source": path.name, "text": text}, ensure_ascii=False), encoding="utf-8")
        results.append(VocalTranscript(path.name, sha, transcriber.name, text, cached=False))
    return results


def format_vocals_markdown(transcripts: list[VocalTranscript]) -> str:
    blocks = [
        f'[VOCAL] source="{t.source}" sha256={t.sha256[:12]} transcriber={t.transcriber}\n\n{t.text}' for t in transcripts
    ]
    return "\n\n---\n\n".join(blocks) + "\n"


def write_vocals_md(path: str | Path, transcripts: list[VocalTranscript]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(format_vocals_markdown(transcripts), encoding="utf-8")
    return target
