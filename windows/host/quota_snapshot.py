"""Build the bounded, display-only snapshot consumed by the native DeskBand.

This module is the only place that turns ``ai_quotas`` reports into data the
Explorer process will read.  It deliberately keeps an allowlist schema and
strips control characters, credential-like fragments and excess length.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ai_quotas

SNAPSHOT_VERSION = 1
SNAPSHOT_FILENAME = "taskbar-snapshot.json"
MAX_SNAPSHOT_BYTES = 64 * 1024
DEFAULT_STALE_AFTER_SECONDS = 900

# Limits are mirrored by the C++ parser in windows/deskband/src/snapshot.h.
MAX_GROUPS = 5
MAX_WINDOWS = 4
MAX_DETAILS = 2
MAX_TITLE_LEN = 64
MAX_ERROR_LEN = 160
MAX_LABEL_LEN = 24
MAX_RESET_LEN = 64
MAX_DETAIL_LEN = 80
MAX_NOTICE_LEN = 160
MAX_UPDATED_TEXT_LEN = 32

_DISALLOWED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def clean_text(value: object, max_length: int) -> str:
    """Redact, strip unsafe characters, collapse whitespace and bound length."""
    if value is None:
        return ""
    text = ai_quotas.redact_sensitive(str(value))
    safe_chars: list[str] = []
    for char in text:
        if unicodedata.category(char) in _DISALLOWED_CATEGORIES:
            safe_chars.append(" ")
        else:
            safe_chars.append(char)
    text = " ".join("".join(safe_chars).split())
    if max_length <= 0:
        return ""
    if len(text) > max_length:
        if max_length == 1:
            text = "\u2026"
        else:
            text = text[: max_length - 1].rstrip() + "\u2026"
    return text


def _percent_for(window: object) -> int:
    try:
        remaining = float(getattr(window, "remaining"))
    except (AttributeError, TypeError, ValueError):
        return 0
    if not math.isfinite(remaining):
        remaining = 0.0
    try:
        return int(ai_quotas.display_percent(remaining))
    except (TypeError, ValueError):
        return 0


def _as_list(value: object) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value]
    try:
        return list(value)  # type: ignore[arg-type]
    except TypeError:
        return []


def build_groups(groups: Iterable[Any], now_utc: dt.datetime) -> list[dict[str, Any]]:
    """Convert ProviderQuota objects into the safe, bounded group list."""
    safe_groups: list[dict[str, Any]] = []
    for group in groups:
        if len(safe_groups) >= MAX_GROUPS:
            break
        title = clean_text(getattr(group, "title", ""), MAX_TITLE_LEN) or "Provider"
        raw_error = getattr(group, "error", "")
        error = clean_text(raw_error, MAX_ERROR_LEN)
        if raw_error and not error:
            error = "Error"
        details: list[str] = []
        windows: list[dict[str, Any]] = []
        if not error:
            for item in _as_list(getattr(group, "details", None)):
                if len(details) >= MAX_DETAILS:
                    break
                detail = clean_text(item, MAX_DETAIL_LEN)
                if detail:
                    details.append(detail)
            for window in _as_list(getattr(group, "windows", None)):
                if len(windows) >= MAX_WINDOWS:
                    break
                label = clean_text(getattr(window, "label", ""), MAX_LABEL_LEN)
                if not label:
                    continue
                reset_at = getattr(window, "reset_at", None)
                try:
                    reset = ai_quotas.format_reset(reset_at, now_utc)
                except Exception:
                    reset = "\u2014"
                reset = clean_text(reset, MAX_RESET_LEN) or "\u2014"
                windows.append(
                    {
                        "label": label,
                        "percent": _percent_for(window),
                        "reset": reset,
                    }
                )
        safe_groups.append(
            {
                "title": title,
                "error": error,
                "details": details,
                "windows": windows,
            }
        )
    return safe_groups


def summarize_groups(groups: Iterable[Any]) -> tuple[int | None, bool]:
    """Compute the true lowest percent and error flag before display caps.

    The DeskBand headline must reflect every provider/window even if the
    bounded detail list omits some entries.
    """
    values: list[int] = []
    has_errors = False
    for group in groups:
        raw_error = getattr(group, "error", "")
        error = clean_text(raw_error, MAX_ERROR_LEN)
        if raw_error or error:
            has_errors = True
            continue
        for window in _as_list(getattr(group, "windows", None)):
            values.append(_percent_for(window))
    return (min(values) if values else None), has_errors


def compose_snapshot(
    *,
    visible: bool,
    groups: list[dict[str, Any]],
    updated_ms: int = 0,
    updated_text: str = "",
    attempt_ms: int = 0,
    stale: bool = False,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    lowest_percent: int | None = None,
    has_errors: bool = False,
    notice: str = "",
) -> dict[str, Any]:
    """Assemble a snapshot from already-sanitized groups."""
    try:
        stale_after = int(stale_after_seconds)
    except (TypeError, ValueError):
        stale_after = DEFAULT_STALE_AFTER_SECONDS
    stale_after = max(1, min(86400, stale_after))
    if isinstance(lowest_percent, bool) or not isinstance(lowest_percent, int):
        lowest_value: int | None = None
    else:
        lowest_value = max(0, min(100, lowest_percent))
    return {
        "version": SNAPSHOT_VERSION,
        "visible": bool(visible),
        "updated_ms": max(0, int(updated_ms)),
        "updated_text": clean_text(updated_text, MAX_UPDATED_TEXT_LEN),
        "attempt_ms": max(0, int(attempt_ms)),
        "stale": bool(stale),
        "stale_after_seconds": stale_after,
        "lowest_percent": lowest_value,
        "has_errors": bool(has_errors),
        "notice": clean_text(notice, MAX_NOTICE_LEN),
        "groups": groups,
    }


def build_snapshot(
    groups: Iterable[Any],
    *,
    visible: bool,
    updated_ms: int = 0,
    updated_text: str = "",
    attempt_ms: int = 0,
    stale: bool = False,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    notice: str = "",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build one safe display snapshot from ``ai_quotas`` ProviderQuota objects."""
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    else:
        now_utc = now_utc.astimezone(dt.timezone.utc)
    group_list = list(groups)
    lowest, has_errors = summarize_groups(group_list)
    return compose_snapshot(
        visible=visible,
        groups=build_groups(group_list, now_utc),
        updated_ms=updated_ms,
        updated_text=updated_text,
        attempt_ms=attempt_ms,
        stale=stale,
        stale_after_seconds=stale_after_seconds,
        lowest_percent=lowest,
        has_errors=has_errors,
        notice=notice,
    )


def lowest_percent(snapshot: dict[str, Any]) -> int | None:
    """Return the snapshot's headline minimum (or derive it from groups)."""
    if isinstance(snapshot, dict) and "lowest_percent" in snapshot:
        value = snapshot.get("lowest_percent")
        if value is None:
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, min(100, value))
    values: list[int] = []
    groups = snapshot.get("groups", [])
    if not isinstance(groups, list):
        return None
    for group in groups:
        if not isinstance(group, dict):
            continue
        error = group.get("error", "")
        if isinstance(error, str) and error.strip():
            continue
        windows = group.get("windows", [])
        if not isinstance(windows, list):
            continue
        for window in windows:
            if not isinstance(window, dict):
                continue
            percent = window.get("percent")
            if isinstance(percent, int) and not isinstance(percent, bool):
                values.append(max(0, min(100, percent)))
    return min(values) if values else None


def resolve_data_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the directory shared with the DeskBand DLL.

    Precedence: explicit override, ``AI_AGENT_QUOTAS_WIN_DIR``, then
    ``%LOCALAPPDATA%\\ai-agent-quotas``.  The C++ side uses the same order.
    """
    if override:
        return Path(override).expanduser()
    env = os.environ.get("AI_AGENT_QUOTAS_WIN_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    local = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local).expanduser() if local else Path.home() / "AppData" / "Local"
    return base / "ai-agent-quotas"


class SnapshotStore:
    """Atomic writer/reader for the single snapshot file."""

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / SNAPSHOT_FILENAME

    def write(self, snapshot: dict[str, Any]) -> None:
        payload = json.dumps(
            snapshot, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(payload) > MAX_SNAPSHOT_BYTES:
            raise ValueError("snapshot exceeds the 64 KiB display-data limit")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self.data_dir / (
            f".{SNAPSHOT_FILENAME}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with open(temp_path, "wb") as stream:
                stream.write(payload)
                stream.flush()
            # On Windows a reader that did not open with FILE_SHARE_DELETE
            # (for example Python's open() or a scanner) can make os.replace
            # fail transiently with PermissionError.  Retry briefly rather
            # than dropping a refresh result.
            last_error: OSError | None = None
            for _attempt in range(20):
                try:
                    os.replace(temp_path, self.path)
                    last_error = None
                    break
                except PermissionError as exc:
                    last_error = exc
                    time.sleep(0.005)
            if last_error is not None:
                raise last_error
        except Exception:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise

    def read(self) -> dict[str, Any] | None:
        try:
            if self.path.stat().st_size > MAX_SNAPSHOT_BYTES:
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None
