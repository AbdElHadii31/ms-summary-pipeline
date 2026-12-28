"""Shared configuration helpers: `.env` loading, workspace paths, required settings."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACE_ROOT = PROJECT_ROOT / "workspace"
WORKSPACE_ENV_VAR = "MS_WORKSPACE_DIR"


class MissingConfigError(RuntimeError):
    """Raised when a required setting (API key, ...) is not configured."""


def load_env(env_file: str | Path | None = None) -> Path | None:
    """Load variables from ``env_file`` (or ``<project>/.env``) without overriding the real environment.

    Returns the file that was loaded, or ``None`` when no file exists.
    """
    candidate = Path(env_file).expanduser() if env_file else PROJECT_ROOT / ".env"
    if candidate.is_file():
        load_dotenv(candidate, override=False)
        return candidate
    return None


def require_env(name: str, hint: str = "") -> str:
    value = (os.environ.get(name) or "").strip().strip("'\"")
    if not value:
        extra = f" {hint}" if hint else ""
        raise MissingConfigError(
            f"{name} is not set. Add it to {PROJECT_ROOT / '.env'} (see .env.example) "
            f"or export it in your shell.{extra}"
        )
    return value


def get_env(name: str, default: str | None = None) -> str | None:
    value = (os.environ.get(name) or "").strip().strip("'\"")
    return value or default


def workspace_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env_value = get_env(WORKSPACE_ENV_VAR)
    return Path(env_value).expanduser().resolve() if env_value else DEFAULT_WORKSPACE_ROOT


def course_dir(course_id: int, root: str | Path | None = None) -> Path:
    return workspace_root(root) / str(int(course_id))


def sources_dir(course_id: int, root: str | Path | None = None) -> Path:
    return course_dir(course_id, root) / "sources"


def raw_images_dir(course_id: int, root: str | Path | None = None) -> Path:
    return course_dir(course_id, root) / "images" / "raw"


def cache_dir(kind: str, root: str | Path | None = None) -> Path:
    """Shared cache area (``workspace/.cache/<kind>``), e.g. Datalab results or transcripts."""
    return workspace_root(root) / ".cache" / kind
