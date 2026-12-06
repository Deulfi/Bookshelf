"""Reading progress records as stored by the KOReader sync protocol."""

from __future__ import annotations

import time

from sqlalchemy.orm import Session

from ..models import Book, ReadingProgress
from ..storage import Storage
from . import chapters


def get_progress(db: Session, user_id: int, document: str) -> ReadingProgress | None:
    return db.get(ReadingProgress, (user_id, document))


def save_progress(
    db: Session,
    user_id: int,
    document: str,
    *,
    progress: str,
    percentage: float,
    device: str,
    device_id: str,
    timestamp: int | None = None,
) -> ReadingProgress:
    """Store a position; ``timestamp`` is when it was read, if not just now."""
    record = get_progress(db, user_id, document)
    if record is None:
        record = ReadingProgress(user_id=user_id, document=document)
        db.add(record)
    record.progress = progress
    record.percentage = min(max(percentage, 0.0), 1.0)
    record.device = device[:200]
    record.device_id = device_id[:200]
    record.timestamp = int(time.time()) if timestamp is None else timestamp
    db.commit()
    return record


def move_progress(db: Session, user_id: int, old: str, new: str) -> ReadingProgress | None:
    """Carry a position over to another document ID (a book's file was replaced). If the new
    file already has a position (read on a device before it was replaced here), the newer one
    wins. Returns the record that was moved, if any. Does not commit."""
    if old == new:
        return None
    record = get_progress(db, user_id, old)
    if record is None:
        return None
    current = get_progress(db, user_id, new)
    if current is not None and current.timestamp >= record.timestamp:
        db.delete(record)
        return None
    if current is not None:
        db.delete(current)
        db.flush()
    record.document = new
    return record


# --- Editing progress by hand (book page) ----------------------------------------------------

MANUAL_DEVICE = "Bookshelf (edited)"
MANUAL_DEVICE_ID = "bookshelf-book-page"


class ProgressError(Exception):
    """Invalid manual progress, with a user-facing message."""


def set_manual_progress(
    db: Session,
    storage: Storage,
    book: Book,
    *,
    percent: float | None = None,
    chapter: int | None = None,
) -> ReadingProgress:
    """Set ``book``'s progress to a percentage (0–100) or to the start of a chapter. Values
    out of range are capped. Chapter 0 means nothing read yet (0%), the last chapter means
    the book is finished (100%).

    The record is shared with KOReader, Readest and the web reader, so the position is written
    in their format where possible: a KOReader XPointer for EPUBs, a page number for PDFs.
    Other formats only get the percentage; readers then fall back to it.
    """
    outline = chapters.outline_of(storage, book)
    if chapter is not None:
        if outline is None:
            raise ProgressError("This book has no chapters to choose from.")
        chapter = min(max(chapter, 0), outline.chapter_total)
        if chapter == 0:
            fraction = 0.0
            position = _position_at(storage, book, outline, fraction)
        elif chapter == outline.chapter_total:
            fraction = 1.0
            position = _position_at(storage, book, outline, fraction)
        else:
            position, fraction = chapters.chapter_position(outline, chapter)
    elif percent is not None:
        fraction = min(max(percent, 0.0), 100.0) / 100
        position = _position_at(storage, book, outline, fraction)
    else:
        raise ProgressError("Enter a percentage or a chapter.")
    return save_progress(
        db,
        book.user_id,
        book.partial_md5,
        progress=position,
        percentage=fraction,
        device=MANUAL_DEVICE,
        device_id=MANUAL_DEVICE_ID,
    )


def _position_at(
    storage: Storage, book: Book, outline: chapters.Outline | None, fraction: float
) -> str:
    if outline is not None:
        return chapters.position_at(outline, fraction)
    if book.format == "pdf":
        pages = _pdf_pages(storage, book)
        if pages:
            return str(min(pages, max(1, round(fraction * pages))))
    return ""


def _pdf_pages(storage: Storage, book: Book) -> int | None:
    path = storage.find_book_file(book)
    if path is None:
        return None
    try:
        from pypdf import PdfReader  # imported on first use: it takes about 6 MB of memory

        return len(PdfReader(path).pages)
    except Exception:  # pypdf raises many types for damaged files
        return None


def delete_progress(db: Session, user_id: int, document: str) -> bool:
    record = get_progress(db, user_id, document)
    if record is None:
        return False
    db.delete(record)
    db.commit()
    return True
