"""Custom hotwords and domain vocabulary management."""

from __future__ import annotations

import re
from typing import Any

HOTWORDS_KEY = "asr.hotwords"
HOTWORDS_INCLUDE_PEOPLE_KEY = "asr.hotwords.include_people"
MAX_HOTWORDS = 200

_DEFAULT_SETTINGS_REPO: Any = None
_DEFAULT_PEOPLE_REPO: Any = None


def set_hotword_repos(settings_repo: Any = None, people_repo: Any = None) -> None:
    """Bind default repositories for runtime hotword resolution."""
    global _DEFAULT_SETTINGS_REPO, _DEFAULT_PEOPLE_REPO
    _DEFAULT_SETTINGS_REPO = settings_repo
    _DEFAULT_PEOPLE_REPO = people_repo


def parse_hotwords_text(raw: str) -> list[str]:
    """Split newline/comma-separated hotwords, deduplicating while preserving order."""
    if not raw:
        return []
    parts = re.split(r"[\r\n,，;；]+", raw)
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        word = " ".join(part.strip().split())
        if not word or word in seen:
            continue
        seen.add(word)
        out.append(word)
        if len(out) >= MAX_HOTWORDS:
            break
    return out


def get_hotwords_config(settings_repo: Any = None) -> dict[str, Any]:
    """Read stored hotword settings without expanding people names."""
    repo = settings_repo if settings_repo is not None else _DEFAULT_SETTINGS_REPO
    raw_words = ""
    include_people = True
    if repo is not None:
        stored_words = repo.get(HOTWORDS_KEY)
        if stored_words is not None:
            raw_words = str(stored_words)
        stored_include = repo.get(HOTWORDS_INCLUDE_PEOPLE_KEY)
        if stored_include is not None:
            include_people = str(stored_include).strip().lower() in {"1", "true", "yes", "on"}
    words = parse_hotwords_text(raw_words)
    return {
        "words": words,
        "raw_text": "\n".join(words),
        "include_people": include_people,
    }


def save_hotwords_config(
    settings_repo: Any,
    *,
    words: list[str] | str,
    include_people: bool,
) -> dict[str, Any]:
    """Persist normalized hotwords and people-name inclusion preference."""
    parsed = parse_hotwords_text(words) if isinstance(words, str) else parse_hotwords_text("\n".join(words))
    raw_text = "\n".join(parsed)
    settings_repo.set(HOTWORDS_KEY, raw_text)
    settings_repo.set(HOTWORDS_INCLUDE_PEOPLE_KEY, "true" if include_people else "false")
    return {
        "words": parsed,
        "raw_text": raw_text,
        "include_people": bool(include_people),
    }


def resolve_effective_hotwords(
    settings_repo: Any = None,
    people_repo: Any = None,
) -> list[str]:
    """Return deduplicated hotwords combining custom terms and enrolled people names."""
    cfg = get_hotwords_config(settings_repo)
    combined: list[str] = list(cfg["words"])
    seen = set(combined)

    if cfg["include_people"]:
        p_repo = people_repo if people_repo is not None else _DEFAULT_PEOPLE_REPO
        if p_repo is not None and hasattr(p_repo, "list"):
            try:
                for row in p_repo.list():
                    name = str(row.get("name") or "").strip()
                    if name and name not in seen and len(combined) < MAX_HOTWORDS:
                        seen.add(name)
                        combined.append(name)
            except Exception:
                pass
    return combined


def format_hotwords_for_asr(words: list[str]) -> str:
    """Format hotwords for FunASR/Paraformer `hotword` argument."""
    return " ".join(w for w in words if w)


def format_hotwords_for_prompt(words: list[str]) -> str:
    """Format hotwords as a compact comma-separated terminology hint."""
    return ", ".join(w for w in words if w)
