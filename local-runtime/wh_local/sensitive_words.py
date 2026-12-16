"""User-managed sensitive words shared by collection and draft-pool filtering.

The word list lives in ``workbench_settings`` under :data:`SENSITIVE_WORDS_KEY`
as ``{"words": [...]}`` so every module reading the shared runtime database sees
the same list. Matching is case-insensitive substring matching against product
titles.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

SENSITIVE_WORDS_KEY = "sensitive_words"
MAX_SENSITIVE_WORDS = 2000
MAX_SENSITIVE_WORD_LENGTH = 100

_TITLE_KEYS = ("source_title", "title", "product_name")


def normalize_sensitive_words(words: Iterable[Any] | None) -> list[str]:
    """Trim, drop empties, de-duplicate case-insensitively while keeping order."""
    result: list[str] = []
    seen: set[str] = set()
    if not words:
        return result
    for raw in words:
        if not isinstance(raw, str):
            continue
        word = " ".join(raw.split())[:MAX_SENSITIVE_WORD_LENGTH]
        if not word:
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(word)
        if len(result) >= MAX_SENSITIVE_WORDS:
            break
    return result


def _decode_words(value_json: Any) -> list[str]:
    if not value_json:
        return []
    try:
        data = json.loads(value_json)
    except (TypeError, ValueError):
        return []
    if isinstance(data, Mapping):
        data = data.get("words", [])
    if not isinstance(data, list):
        return []
    return normalize_sensitive_words(data)


def read_sensitive_words(database_path: str | Path | None) -> list[str]:
    """Read the current word list; returns ``[]`` when storage is unavailable."""
    if not database_path:
        return []
    path = Path(database_path)
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            row = conn.execute(
                "SELECT value_json FROM workbench_settings WHERE key = ?",
                (SENSITIVE_WORDS_KEY,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    if not row:
        return []
    return _decode_words(row[0])


def save_sensitive_words(
    database_path: str | Path,
    words: Iterable[Any],
    actor_id: str = "local",
) -> dict[str, Any]:
    normalized = normalize_sensitive_words(words)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    value_json = json.dumps({"words": normalized}, ensure_ascii=False, sort_keys=True)
    from .db import transaction

    with transaction(Path(database_path)) as conn:
        conn.execute(
            """
            INSERT INTO workbench_settings(key, value_json, updated_by, updated_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (SENSITIVE_WORDS_KEY, value_json, actor_id, now),
        )
        conn.execute(
            """
            INSERT INTO action_logs(actor_id, action, target_type, target_id, request_json, result_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_id,
                "sensitive_words.save",
                "sensitive_words",
                SENSITIVE_WORDS_KEY,
                json.dumps({"count": len(normalized)}, ensure_ascii=False),
                json.dumps({"ok": True}, ensure_ascii=False),
                now,
            ),
        )
    return {"words": normalized, "updated_at": now}


def match_sensitive_word(texts: Iterable[Any], words: Iterable[Any]) -> str:
    """Return the first sensitive word found in any text (or ``""``)."""
    needles: list[tuple[str, str]] = []
    for raw in words or ():
        if not isinstance(raw, str):
            continue
        trimmed = raw.strip()
        if trimmed:
            needles.append((trimmed, trimmed.casefold()))
    if not needles:
        return ""
    lowered_texts = [
        str(text).casefold()
        for text in texts
        if isinstance(text, str) and text.strip()
    ]
    if not lowered_texts:
        return ""
    for word, needle in needles:
        if any(needle in text for text in lowered_texts):
            return word
    return ""


def candidate_title_texts(candidate: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(candidate, Mapping):
        return []
    return [
        value
        for key in _TITLE_KEYS
        if isinstance((value := candidate.get(key)), str) and value.strip()
    ]


def candidate_matches_sensitive_word(
    candidate: Mapping[str, Any] | None, words: Iterable[Any]
) -> str:
    return match_sensitive_word(candidate_title_texts(candidate), words)


def draft_title_texts(draft: Mapping[str, Any] | None) -> list[str]:
    """Titles shown for a draft: edited title/product name, else raw source title."""
    if not isinstance(draft, Mapping):
        return []
    primary = [
        value
        for key in ("title", "product_name")
        if isinstance((value := draft.get(key)), str) and value.strip()
    ]
    if primary:
        return primary
    raw = draft.get("raw_payload")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    if isinstance(raw, Mapping):
        return candidate_title_texts(raw)
    return []
