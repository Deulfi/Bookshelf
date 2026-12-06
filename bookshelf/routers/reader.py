"""Browser reader (foliate-js): the reader page, reading position and reader preferences."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from ..deps import DB, AppStorage, CurrentUser
from ..formats import READABLE_FORMATS
from ..icons import reader_icons
from ..models import Book, ReadingProgress, User
from ..services import library, offline, progress, reader_config, reading_stats, tap_patterns
from ..services.library import BookEntry
from ..storage import Storage
from ..templating import render, timestamp

router = APIRouter()


def _entry_or_404(db: DB, user: User, book_id: int) -> BookEntry:
    entry = library.get_entry(db, user, book_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Book not found.")
    return entry


def _reader_book(book: Book) -> dict[str, Any]:
    """What the reader needs to know about a book (also kept by the app for offline reading)."""
    return {
        "id": book.id,
        "document": book.partial_md5,
        "size": book.file_size,
        "title": book.title,
        "author": book.author,
        "fileUrl": f"/books/{book.id}/file",
        "exitUrl": f"/books/{book.id}",
        "format": book.format,
        "positionUrl": f"/api/books/{book.id}/position",
    }


def _bootstrap(db: DB, storage: Storage, user: User) -> dict[str, Any]:
    """The reader page's data, apart from the book."""
    return {
        "userId": user.id,
        "prefsUrl": "/api/reader/prefs",
        "layoutUrl": "/api/reader/layout",
        "layoutSaveUrl": "/settings/reader/layout",
        "fontsUrl": "/reader/fonts/",
        "config": reader_config.effective_config(storage, user),
        "prefs": reader_config.get_prefs(db, user),
        "plugins": reader_config.plugin_urls(storage),
        "tapPatterns": tap_patterns.load_patterns(storage),
    }


@router.get("/read/{book_id}")
def read_book(
    request: Request,
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    book_id: int,
    at: str = "",
    fraction: Annotated[float | None, Query(allow_inf_nan=False)] = None,
) -> Response:
    """Read a book in the browser. Everything the reader needs is inlined as JSON.

    ``at`` (a position) and/or ``fraction`` open the book there instead of at the synced
    position, which they then replace: "resume" on a reading session of the book page."""
    entry = _entry_or_404(db, user, book_id)
    book = entry.book
    if book.format not in READABLE_FORMATS:
        raise HTTPException(status_code=404, detail="This format can't be read in the browser.")
    bootstrap = {"book": _reader_book(book), **_bootstrap(db, storage, user)}
    if at or fraction is not None:
        bootstrap["resume"] = {
            "progress": at[:4000],
            "percentage": min(max(fraction or 0.0, 0.0), 1.0),
        }
    return render(
        request,
        "read.html",
        user=user,
        book=book,
        bootstrap=bootstrap,
        reader_icons=reader_icons(),
    )


# --- Offline reading in the installed app (static/sw.js) ---------------------------------------


@router.get("/offline/read")
def offline_reader(request: Request, db: DB, user: CurrentUser, storage: AppStorage) -> Response:
    """The reader page without a book. The service worker keeps it and shows it for
    ``/read/<id>`` while the server can't be reached; the reader then opens its saved copy."""
    return render(
        request,
        "read.html",
        user=user,
        book=None,
        bootstrap={"offline": True, **_bootstrap(db, storage, user)},
        reader_icons=reader_icons(),
    )


@router.get("/offline")
def offline_page(request: Request, _user: CurrentUser) -> Response:
    """The books saved on this device, filled in by the browser; shown without a connection."""
    return render(request, "offline.html")


def _offline_book(entry: BookEntry, record: ReadingProgress | None) -> dict[str, Any]:
    book = entry.book
    cover = f"/books/{book.id}/cover?v={timestamp(book.updated_at)}" if book.has_cover else None
    return {**_reader_book(book), "cover": cover, "position": _position(record)}


@router.get("/api/offline")
def offline_books(
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    opened: Annotated[list[int] | None, Query()] = None,
) -> JSONResponse:
    """The books the app should keep; ``opened`` are those it opened last, newest first."""
    entries = offline.books_to_keep(db, user, opened or [])
    return JSONResponse(
        {
            "user": user.id,
            "fonts": reader_config.font_urls(storage),
            "books": [
                _offline_book(e, progress.get_progress(db, user.id, e.book.partial_md5))
                for e in entries
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


class LateReadingBody(BaseModel):
    """See ``offline.LateReading``."""

    book_id: int
    document: str = Field(max_length=128)
    title: str = ""
    progress: str = Field(max_length=4000)
    fraction: float = Field(allow_inf_nan=False)
    start_progress: str = Field(default="", max_length=4000)
    start_fraction: float = Field(default=0, allow_inf_nan=False)
    seconds: float = Field(default=0, allow_inf_nan=False)
    ended: int = Field(gt=0)
    device: str = "Web reader"
    device_id: str = ""


class OfflineReadingBody(BaseModel):
    user_id: int
    items: list[LateReadingBody] = Field(max_length=200)


@router.post("/api/offline/reading")
def offline_reading(
    body: OfflineReadingBody, db: DB, user: CurrentUser, storage: AppStorage
) -> JSONResponse:
    """Reading done while the server was out of reach, oldest first."""
    if body.user_id != user.id:  # someone else signed in on the device since
        return JSONResponse({"error": "Read by another user."}, status_code=409)
    added = [
        offline.add_late_reading(db, storage, user, offline.LateReading(**item.model_dump()))
        for item in body.items
    ]
    return JSONResponse({"added": sum(added)})


# --- Position and preferences ------------------------------------------------------------------


class PositionBody(BaseModel):
    """Position reported by the browser reader. ``progress`` is a KOReader XPointer for EPUBs
    (so KOReader and Readest can open it) or a foliate CFI; ``cfi`` is the older field name."""

    progress: str = Field(default="", max_length=4000)
    cfi: str = Field(default="", max_length=4000)
    fraction: float = Field(allow_inf_nan=False)
    device: str = "Web reader"
    device_id: str = ""
    # Active reading time since the last successful update, for the reading statistics.
    seconds: float = Field(default=0, allow_inf_nan=False)


def _position(record: ReadingProgress | None) -> dict[str, Any]:
    if record is None:
        return {"progress": None, "cfi": None, "percentage": None}
    return {
        "progress": record.progress,
        "cfi": record.progress,  # older reader scripts
        "percentage": record.percentage,
        "device": record.device,
        "device_id": record.device_id,
        "timestamp": record.timestamp,
    }


@router.get("/api/books/{book_id}/position")
def get_position(db: DB, user: CurrentUser, book_id: int) -> JSONResponse:
    """Saved reading position for the browser reader, if any."""
    entry = _entry_or_404(db, user, book_id)
    return JSONResponse(_position(progress.get_progress(db, user.id, entry.book.partial_md5)))


@router.put("/api/books/{book_id}/position")
def put_position(body: PositionBody, db: DB, user: CurrentUser, book_id: int) -> JSONResponse:
    """Save the reader position into the KOReader sync record. Foliate's 0–1 fraction becomes
    the record's percentage, in the same units the KOReader sync protocol uses."""
    entry = _entry_or_404(db, user, book_id)
    position = body.progress or body.cfi
    if not position:
        return JSONResponse({"error": "No position given."}, status_code=422)
    before = progress.get_progress(db, user.id, entry.book.partial_md5)
    previous_fraction = before.percentage if before is not None else None
    previous_position = before.progress if before is not None else ""
    record = progress.save_progress(
        db,
        user.id,
        entry.book.partial_md5,
        progress=position,
        percentage=body.fraction,
        device=body.device.strip() or "Web reader",
        device_id=body.device_id.strip(),
    )
    reading_stats.add_web_time(
        db,
        user.id,
        entry.book.partial_md5,
        body.seconds,
        fraction=record.percentage,
        previous_fraction=previous_fraction,
        previous_position=previous_position,
        device=record.device,
        device_id=record.device_id,
        position=record.progress,
    )
    return JSONResponse(_position(record))


@router.put("/api/reader/prefs")
def put_prefs(db: DB, user: CurrentUser, prefs: Any = Body()) -> JSONResponse:
    """Save the values chosen in the reader's settings panel."""
    try:
        saved = reader_config.save_prefs(db, user, prefs)
    except reader_config.ReaderConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(saved)


@router.get("/api/reader/layout")
def layout_editor_data(user: CurrentUser, storage: AppStorage, scope: str = "user") -> JSONResponse:
    """Everything the bar editor on the settings page needs. ``scope=server`` (admins) edits
    the server-wide bars, which start from the built-in defaults instead of the user's file."""
    server = scope == "server" and user.is_admin
    server_layout = reader_config.effective_config(storage, None)["layout"]
    own_layout = reader_config.effective_config(storage, user)["layout"]
    return JSONResponse(
        {
            "layout": server_layout if server else own_layout,
            "defaultLayout": reader_config.load_defaults()["layout"] if server else server_layout,
            "plugins": reader_config.plugin_urls(storage),
            "limits": reader_config.LAYOUT_NUMBERS,
        }
    )


@router.get("/reader/plugins/{name}")
def reader_plugin(_user: CurrentUser, storage: AppStorage, name: str) -> Response:
    """Bar element plugins the server owner placed in ``<data_dir>/reader/plugins/``."""
    path = reader_config.plugin_file(storage, name)
    if path is None:
        raise HTTPException(status_code=404, detail="Plugin not found.")
    return FileResponse(
        path, media_type="text/javascript", headers={"Cache-Control": "private, max-age=86400"}
    )


@router.get("/reader/fonts/{name}")
def reader_font(_user: CurrentUser, storage: AppStorage, name: str) -> Response:
    """Fonts the server owner placed in ``<data_dir>/reader/fonts/`` for use in the config."""
    path = reader_config.font_file(storage, name)
    if path is None:
        raise HTTPException(status_code=404, detail="Font not found.")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})
