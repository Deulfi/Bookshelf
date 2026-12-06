"""Books the installed app (PWA) keeps on the device, and reading done without the server.

The app keeps the books it opened last plus the ones marked with "Send to reader"; the service
worker (``static/sw.js``) does the downloading. Reading the server didn't hear about at the time
arrives later, with the time it happened (``static/js/reader/outbox.js``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..formats import READABLE_FORMATS
from ..models import Book, ReadingSession, User
from ..storage import Storage
from . import chapters, library, progress, reading_stats

MAX_OPENED = 10  # most recently opened books the app may ask for
MAX_MARKED = 50  # newest books marked with "Send to reader"


def books_to_keep(db: Session, user: User, opened: list[int]) -> list[library.BookEntry]:
    """Books for the app: those opened last on it, then the newest marked ones."""
    marked = db.scalars(
        select(Book.id)
        .where(
            Book.user_id == user.id,
            Book.device_sync_at.is_not(None),
            Book.format.in_(READABLE_FORMATS),
        )
        .order_by(Book.device_sync_at.desc(), Book.id.desc())
        .limit(MAX_MARKED)
    ).all()
    entries = (
        library.get_entry(db, user, book_id)
        for book_id in dict.fromkeys([*opened[:MAX_OPENED], *marked])
    )
    return [e for e in entries if e is not None and e.book.format in READABLE_FORMATS]


@dataclass(frozen=True)
class LateReading:
    """A stretch of reading in the web reader, reported after the fact."""

    book_id: int
    document: str  # the file that was read; the book may have a newer one by now
    title: str
    progress: str
    fraction: float
    start_progress: str
    start_fraction: float
    seconds: float
    ended: int  # unix seconds, by the device's clock
    device: str
    device_id: str


def add_late_reading(db: Session, storage: Storage, user: User, item: LateReading) -> bool:
    """Add late reading to the statistics and the session log. It becomes the book's position
    unless another device read on after it; the session log can still resume it then. The app
    re-sends what it got no answer for, so time that a session already covers is skipped.
    False if the book is gone."""
    entry = library.get_entry(db, user, item.book_id)
    if entry is None or not item.progress:
        return False
    book = entry.book
    fraction, start_fraction = item.fraction, item.start_fraction
    if item.document != book.partial_md5:
        if item.title != book.title:
            return False  # ids are reused: this is another book
        # A new version of the file: positions still fit, percentages are measured again.
        outline = chapters.outline_of(storage, book)
        if outline is not None:
            measured = chapters.fraction_of(outline, item.progress)
            fraction = fraction if measured is None else measured
            measured = chapters.fraction_of(outline, item.start_progress)
            start_fraction = start_fraction if measured is None else measured
    fraction = min(max(fraction, 0.0), 1.0)
    start_fraction = min(max(start_fraction, 0.0), 1.0)
    ended = min(item.ended, int(time.time()))  # a device's clock may run ahead

    known = db.scalar(
        select(ReadingSession.id)
        .where(
            ReadingSession.user_id == user.id,
            ReadingSession.document == book.partial_md5,
            ReadingSession.device_id == item.device_id,
            ReadingSession.started_at <= ended,
            ReadingSession.ended_at >= ended,
        )
        .limit(1)
    )
    if known is None:
        reading_stats.add_web_time(
            db,
            user.id,
            book.partial_md5,
            item.seconds,
            ended,
            fraction=fraction,
            previous_fraction=start_fraction,
            previous_position=item.start_progress,
            device=item.device,
            device_id=item.device_id,
            position=item.progress,
        )
    current = progress.get_progress(db, user.id, book.partial_md5)
    if current is None or current.timestamp <= ended:
        progress.save_progress(
            db,
            user.id,
            book.partial_md5,
            progress=item.progress,
            percentage=fraction,
            device=item.device,
            device_id=item.device_id,
            timestamp=ended,
        )
    return True
