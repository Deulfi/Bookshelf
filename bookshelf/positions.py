"""Reading positions as text, the way sync records hold them. No other imports: the database
(the SQLite function ``spine_index``) and the services share this one parser."""

from __future__ import annotations

import re

_XPOINTER = re.compile(r"^/body/DocFragment\[(\d+)\]")
_CFI = re.compile(r"^epubcfi\(/6/(\d+)")


def is_xpointer(position: str | None) -> bool:
    return bool(position and _XPOINTER.match(position))


def spine_index(position: str | None) -> int | None:
    """0-based spine item of a KOReader XPointer or an EPUB CFI; None for anything else."""
    if not position:
        return None
    if match := _XPOINTER.match(position):
        index = int(match.group(1)) - 1
    elif match := _CFI.match(position):
        index = int(match.group(1)) // 2 - 1
    else:
        return None
    return index if index >= 0 else None
