"""Match existing books to the file naming pattern: preview, start and progress."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from ..deps import DB, AppStorage, CurrentUser
from ..models import User
from ..services import renaming
from ..templating import render

router = APIRouter(prefix="/settings/rename")

_DONE_URL = "/settings/rename?done=1"


def _render_page(
    request: Request, db: DB, user: User, status_code: int = 200, error: str | None = None
) -> Response:
    storage = request.app.state.storage
    job = request.app.state.renamer.job(user.id)
    running = job is not None and not job.finished
    context: dict[str, object] = {}
    if not running:
        newest = renaming.newest_book(db, user.id)
        context = {
            "newest": newest,
            "total": len(renaming.pending_ids(db, storage, user.id, newest)),
            "page": renaming.preview(db, storage, user.id, newest),
        }
    return render(
        request,
        "rename.html",
        status_code=status_code,
        user=user,
        nav="settings",
        pattern=storage.naming_pattern,
        job=job,
        running=running,
        error=error,
        **context,
    )


@router.get("")
def rename_page(request: Request, db: DB, user: CurrentUser) -> Response:
    return _render_page(request, db, user)


@router.get("/rows")
def rename_rows(
    request: Request, db: DB, user: CurrentUser, storage: AppStorage, newest: int, offset: int = 0
) -> Response:
    page = renaming.preview(db, storage, user.id, newest, max(offset, 0))
    return render(request, "partials/rename_rows.html", page=page, newest=newest)


@router.get("/status")
def rename_status(request: Request, user: CurrentUser) -> Response:
    job = request.app.state.renamer.job(user.id)
    if job is None or job.finished:
        return Response(headers={"HX-Redirect": _DONE_URL})
    return render(request, "partials/rename_progress.html", job=job)


@router.post("")
def start_rename(
    request: Request,
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    pattern: Annotated[str, Form()],
    newest: Annotated[int, Form()],
    mode: Annotated[str, Form()],
    ids: Annotated[str, Form()] = "",
) -> Response:
    """``mode=all`` moves every listed book except ``ids`` (the list loads while scrolling, so the
    page does not know them all); ``mode=only`` moves just ``ids``. ``newest`` leaves out books
    added after the preview."""
    if pattern != storage.naming_pattern:
        error = "The naming pattern was changed in the meantime. Check the new list."
        return _render_page(request, db, user, 422, error)
    given = {int(part) for part in ids.split(",") if part.isascii() and part.isdigit()}
    if mode not in ("all", "only"):
        return _render_page(request, db, user, 422, "Choose the books to move.")
    pending = renaming.pending_ids(db, storage, user.id, newest)
    chosen = [i for i in pending if (i in given) == (mode == "only")]
    if not chosen:
        return _render_page(request, db, user, 422, "Choose at least one book.")
    request.app.state.renamer.start(user.id, chosen, pattern)
    return RedirectResponse(_DONE_URL, status_code=303)
