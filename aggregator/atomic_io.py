"""Shared atomic JSON file I/O helpers.

Consolidates the write-tmp-then-replace pattern into one place, plus a read
helper that tells a missing file apart from a file that exists but failed to
parse.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class CorruptJsonError(Exception):
    """Raised when a JSON file exists but cannot be read or parsed.

    Carries the offending path and the underlying exception so callers can
    log or surface both without re-deriving them from a generic message.
    """

    def __init__(self, path: Path, error: Exception) -> None:
        self.path = path
        self.error = error
        super().__init__(f"{path}: {error}")


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    """Write data as JSON to path atomically.

    Writes to a temp file in the same directory (path with an extra .tmp
    suffix), then replaces path with it, so readers never observe a
    partially written file. Output is UTF-8, ensure_ascii=False (non-ASCII text
    is stored as literal characters, not \\uXXXX escapes), and a trailing
    newline. On any failure the temp file is removed on a best-effort basis
    and the original error is reraised.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=indent, ensure_ascii=False)
            handle.write("\n")
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_or_none(path: Path) -> Any | None:
    """Return the parsed JSON at path, or None if the file does not exist.

    Raises CorruptJsonError if the file exists but cannot be read or
    parsed. Parse errors are never swallowed; a damaged file is a real
    defect the caller needs to see, not a silent default.
    """
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        raise CorruptJsonError(path, error) from error
