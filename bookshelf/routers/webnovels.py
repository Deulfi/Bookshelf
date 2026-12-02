"""The Web novels tab: fetch novels from a remote lncrawl server and keep them updated.

Thin HTTP layer over ``services.webnovels``. Adding a novel submits a crawl and returns at
once; each running card polls ``/webnovels/{id}/status`` (htmx: once when the tab loads, then
every few seconds) to advance its import and render its banner. The tab itself never waits for
lncrawl, so a busy or unreachable server can't hold up the page."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from ..deps import DB, AppSettings, AppStorage, CurrentUser
from ..services import webnovels
from ..templating import render

router = APIRouter()


def _back(next_url: str) -> RedirectResponse:
    """Back to the book page the button was on (a path under /books/ only), else the tab."""
    ok = re.fullmatch(r"/books/\d+", next_url) is not None
    return RedirectResponse(next_url if ok else "/webnovels", status_code=303)


def _configured(settings: AppSettings) -> bool:
    return bool(settings.lncrawl_url and settings.lncrawl_username and settings.lncrawl_password)


def _page(
    request: Request,
    db: DB,
    user: CurrentUser,
    settings: AppSettings,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "webnovels.html",
        status_code=status_code,
        user=user,
        nav="webnovels",
        configured=_configured(settings),
        imports=webnovels.list_imports(db, user),
        error=error,
    )


@router.get("/webnovels")
def webnovels_page(request: Request, db: DB, user: CurrentUser, settings: AppSettings) -> Response:
    # Running imports catch up through their cards, which poll once as soon as the page loads.
    return _page(request, db, user, settings)


@router.post("/webnovels")
def add_webnovel(
    request: Request,
    db: DB,
    user: CurrentUser,
    settings: AppSettings,
    url: Annotated[str, Form()] = "",
) -> Response:
    try:
        webnovels.start_import(db, settings, user, url)
    except webnovels.WebnovelError as exc:
        return _page(request, db, user, settings, error=str(exc), status_code=422)
    return RedirectResponse("/webnovels", status_code=303)


@router.post("/webnovels/{import_id}/status")
def webnovel_status(
    request: Request,
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    settings: AppSettings,
    import_id: int,
) -> Response:
    """Advance one import and return its card (htmx polling target)."""
    record = webnovels.get_import(db, user, import_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Web novel not found.")
    webnovels.advance(db, storage, settings, user, record)
    return render(request, "partials/webnovel_card.html", item=record)


@router.post("/webnovels/{import_id}/refresh")
def refresh_webnovel(
    request: Request,
    db: DB,
    user: CurrentUser,
    settings: AppSettings,
    import_id: int,
    next: Annotated[str, Form()] = "",
) -> Response:
    record = webnovels.get_import(db, user, import_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Web novel not found.")
    try:
        webnovels.start_refresh(db, settings, user, record)
    except webnovels.WebnovelError as exc:
        return _page(request, db, user, settings, error=str(exc), status_code=422)
    return _back(next)


@router.post("/webnovels/{import_id}/retry")
def retry_webnovel(
    request: Request,
    db: DB,
    user: CurrentUser,
    settings: AppSettings,
    import_id: int,
    next: Annotated[str, Form()] = "",
) -> Response:
    record = webnovels.get_import(db, user, import_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Web novel not found.")
    try:
        webnovels.retry_import(db, settings, user, record)
    except webnovels.WebnovelError as exc:
        return _page(request, db, user, settings, error=str(exc), status_code=422)
    return _back(next)


@router.post("/webnovels/{import_id}/cancel")
def cancel_webnovel(
    db: DB,
    user: CurrentUser,
    settings: AppSettings,
    import_id: int,
    next: Annotated[str, Form()] = "",
) -> Response:
    record = webnovels.get_import(db, user, import_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Web novel not found.")
    webnovels.cancel_import(db, settings, user, record)
    return _back(next)


@router.post("/webnovels/{import_id}/delete")
def delete_webnovel(db: DB, user: CurrentUser, settings: AppSettings, import_id: int) -> Response:
    record = webnovels.get_import(db, user, import_id)
    if record is not None:
        webnovels.delete_import(db, record, settings)
    return RedirectResponse("/webnovels", status_code=303)
