"""Datalab PDF -> Markdown client with exponential-backoff polling and SHA-256 result caching.

Endpoint: ``POST {base}/api/v1/convert`` (multipart) -> ``request_check_url`` -> poll ``GET``.
Results are cached per ``<sha256 of PDF bytes>-<mode>`` so the same PDF is never billed twice.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_BASE_URL = "https://www.datalab.to"
CONVERT_PATH = "/api/v1/convert"
ALLOWED_MODES = ("fast", "balanced")

_TRANSIENT_STATUS = {429, 500, 502, 503, 504}
_DATA_URI_RE = re.compile(r"^data:[^;]+;base64,", re.IGNORECASE)


class DatalabError(RuntimeError):
    """Raised for non-recoverable Datalab API failures."""


@dataclass
class ConvertResult:
    markdown: str
    images: dict[str, bytes]
    sha256: str
    mode: str
    page_count: int | None = None
    cached: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


def sha256_file(path: str | Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_mode(mode: str) -> str:
    normalized = (mode or "").strip().lower()
    if normalized == "lite":
        raise ValueError("Datalab mode 'lite' is not allowed: it does not extract figures. Use 'fast' or 'balanced'.")
    if normalized not in ALLOWED_MODES:
        raise ValueError(f"Unsupported Datalab mode {mode!r}; choose one of {ALLOWED_MODES}.")
    return normalized


def _safe_image_name(name: str, index: int) -> str:
    base = Path(str(name)).name.strip()
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return base or f"figure_{index:03d}.png"


def _decode_b64(value: str) -> bytes:
    return base64.b64decode(_DATA_URI_RE.sub("", value.strip()))


class DatalabClient:
    def __init__(
        self,
        api_key: str | None,
        cache_dir: str | Path,
        *,
        base_url: str = DEFAULT_BASE_URL,
        session: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll_initial: float = 2.0,
        poll_factor: float = 1.5,
        poll_max: float = 10.0,
        timeout_s: float = 900.0,
        max_transient_retries: int = 5,
    ) -> None:
        self.api_key = api_key
        self.cache_dir = Path(cache_dir)
        self.base_url = base_url.rstrip("/")
        self._session = session
        self._sleep = sleep
        self._clock = clock
        self.poll_initial = poll_initial
        self.poll_factor = poll_factor
        self.poll_max = poll_max
        self.timeout_s = timeout_s
        self.max_transient_retries = max_transient_retries
        self.api_calls = 0  # number of conversion jobs submitted (billable)

    # ------------------------------------------------------------------ cache
    def _entry_dir(self, sha: str, mode: str) -> Path:
        return self.cache_dir / f"{sha}-{mode}"

    def _load_cached(self, sha: str, mode: str) -> ConvertResult | None:
        entry = self._entry_dir(sha, mode)
        meta_path = entry / "meta.json"
        md_path = entry / "result.md"
        if not (meta_path.is_file() and md_path.is_file()):
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        images = {p.name: p.read_bytes() for p in sorted((entry / "images").glob("*")) if p.is_file()}
        return ConvertResult(
            markdown=md_path.read_text(encoding="utf-8"),
            images=images,
            sha256=sha,
            mode=mode,
            page_count=meta.get("page_count"),
            cached=True,
            meta=meta,
        )

    def _store(self, result: ConvertResult) -> None:
        entry = self._entry_dir(result.sha256, result.mode)
        if entry.exists():
            shutil.rmtree(entry)
        (entry / "images").mkdir(parents=True)
        (entry / "result.md").write_text(result.markdown, encoding="utf-8")
        for name, data in result.images.items():
            (entry / "images" / name).write_bytes(data)
        meta = dict(result.meta)
        meta.update({"sha256": result.sha256, "mode": result.mode, "page_count": result.page_count})
        # meta.json is written last: its presence marks a complete cache entry.
        (entry / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------- HTTP
    @property
    def session(self) -> Any:
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise DatalabError("DATALAB_API_KEY is required for an uncached conversion.")
        return {"X-API-Key": self.api_key}

    def _request_with_retry(self, fn: Callable[[], Any], what: str) -> Any:
        delay = self.poll_initial
        for attempt in range(self.max_transient_retries + 1):
            response = fn()
            if response.status_code not in _TRANSIENT_STATUS:
                return response
            if attempt == self.max_transient_retries:
                raise DatalabError(f"{what} failed with HTTP {response.status_code} after retries: {response.text[:300]}")
            self._sleep(delay)
            delay = min(delay * self.poll_factor, self.poll_max)
        raise AssertionError("unreachable")

    def _submit(self, pdf_path: Path, mode: str) -> str:
        def _post() -> Any:
            with open(pdf_path, "rb") as handle:
                return self.session.post(
                    f"{self.base_url}{CONVERT_PATH}",
                    headers=self._headers(),
                    files={"file": (pdf_path.name, handle, "application/pdf")},
                    data={"output_format": "markdown", "mode": mode, "paginate_output": "true"},
                    timeout=180,
                )

        response = self._request_with_retry(_post, "Datalab submit")
        self.api_calls += 1
        if response.status_code >= 400:
            raise DatalabError(f"Datalab submit failed (HTTP {response.status_code}): {response.text[:400]}")
        payload = response.json()
        check_url = payload.get("request_check_url")
        if payload.get("success") is False or not check_url:
            raise DatalabError(f"Datalab submit rejected: {payload.get('error') or payload}")
        return check_url

    def _poll(self, check_url: str) -> dict[str, Any]:
        started = self._clock()
        delay = self.poll_initial
        while True:
            response = self._request_with_retry(
                lambda: self.session.get(check_url, headers=self._headers(), timeout=60), "Datalab poll"
            )
            if response.status_code >= 400:
                raise DatalabError(f"Datalab poll failed (HTTP {response.status_code}): {response.text[:400]}")
            payload = response.json()
            status = str(payload.get("status", "")).lower()
            if status == "complete":
                if payload.get("success") is False:
                    raise DatalabError(f"Datalab conversion failed: {payload.get('error')}")
                return payload
            if status == "failed" or (payload.get("success") is False and payload.get("error")):
                raise DatalabError(f"Datalab conversion failed: {payload.get('error', 'unknown error')}")
            if self._clock() - started > self.timeout_s:
                raise DatalabError(f"Datalab conversion timed out after {self.timeout_s:.0f}s ({check_url}).")
            self._sleep(delay)
            delay = min(delay * self.poll_factor, self.poll_max)

    # ------------------------------------------------------------------- API
    def convert(self, pdf_path: str | Path, mode: str = "fast", *, force: bool = False) -> ConvertResult:
        mode = validate_mode(mode)
        path = Path(pdf_path)
        if not path.is_file():
            raise FileNotFoundError(f"PDF not found: {path}")
        sha = sha256_file(path)

        if not force:
            cached = self._load_cached(sha, mode)
            if cached is not None:
                return cached

        check_url = self._submit(path, mode)
        payload = self._poll(check_url)

        raw_images = payload.get("images") or {}
        images: dict[str, bytes] = {}
        for index, (name, value) in enumerate(raw_images.items(), start=1):
            if isinstance(value, str) and value:
                images[_safe_image_name(name, index)] = _decode_b64(value)

        page_count = payload.get("page_count")
        meta = {
            "source_file": path.name,
            "page_count": page_count,
            "image_count": len(images),
            "request_check_url": check_url,
            "parse_quality_score": payload.get("parse_quality_score"),
            "cost_breakdown": payload.get("cost_breakdown"),
        }
        result = ConvertResult(
            markdown=payload.get("markdown") or "",
            images=images,
            sha256=sha,
            mode=mode,
            page_count=page_count,
            cached=False,
            meta=meta,
        )
        if not result.markdown.strip():
            raise DatalabError("Datalab returned an empty Markdown document.")
        self._store(result)
        return result
