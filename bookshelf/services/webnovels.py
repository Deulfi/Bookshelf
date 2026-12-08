"""Web-novel ingestion through a remote lncrawl server (lightnovel-crawler >= 4.x).

Bookshelf treats a web novel as a file like any other: it asks an lncrawl instance
to crawl a source URL and render an EPUB, downloads that EPUB, then hands it to
``library.import_book`` (new novel) or ``library.replace_file`` (refresh with new
chapters) exactly as an upload would be. Nothing about Bookshelf's file-based model,
KOReader sync or OPDS changes — the novel is just another EPUB once it lands.

The first half of this module is ONLY the conversation with lncrawl (no database, no
FastAPI): it talks to lncrawl's REST API over httpx and raises :class:`WebnovelError`
(user-facing message) for the router to turn into a response. The orchestration half
further down tracks imports in the database.

A crawl runs for minutes on the lncrawl side, so the flow is submit-then-poll:

    client = WebnovelClient.from_settings(settings)      # None if not configured
    job_id = client.submit_fetch(url)                    # returns immediately
    job = client.wait_for_job(job_id)                    # BACKGROUND worker only
    novel_id = job.novel_id
    client.wait_for_job(client.submit_make_epub(novel_id))
    art = client.latest_epub(novel_id)
    client.download_epub(art, dest_path)                 # -> hand to library.import_book

``wait_for_job`` blocks; never call it from a request handler. Drive it from a
background thread/worker and store ``novel_id`` on the book so the refresh button can
call ``submit_fetch_latest(novel_id)`` later.

Contract verified live against lncrawl 4.14.0; see scripts/lncrawl_client.py for a
standalone probe of the same endpoints.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import utcnow
from ..models import Book, User, WebnovelImport
from ..storage import Storage
from . import chapters, library

MAX_URL_LENGTH = 500  # the URL is stored as the title until lncrawl reports the real one


class WebnovelError(Exception):
    """A web-novel import error carrying a user-facing message."""


class WebnovelJobError(WebnovelError):
    """An lncrawl job did not reach SUCCESS (often: the source blocked the crawl)."""


class WebnovelUnavailable(WebnovelError):
    """A transient failure to reach lncrawl (timeout, connection): worth retrying, not fatal.

    Raised instead of :class:`WebnovelError` when the server could not be reached at all, so a
    busy lncrawl (slow to answer while crawling) does not turn a poll into a permanent failure.
    """


class WebnovelNoAnswer(WebnovelUnavailable):
    """lncrawl got the request but did not answer in time; it may still act on it."""


class JobStatus(IntEnum):
    PENDING = 0
    RUNNING = 1
    SUCCESS = 2
    FAILED = 3
    CANCELED = 4
    PAUSED = 5


def _to_int(value: Any) -> int:
    """An integer field from lncrawl; anything unusable counts as 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _field(data: Any, key: str) -> Any:
    """A required field of an lncrawl reply, or a user-facing error if the reply is not shaped
    as expected (a version mismatch, or an error payload)."""
    try:
        return data[key]
    except (KeyError, IndexError, TypeError):
        raise WebnovelError("The web-novel server sent an unexpected reply.") from None


@dataclass(frozen=True)
class Job:
    """A crawl/render job. ``novel_id`` is only set once a fetch job has succeeded."""

    id: str
    status: JobStatus
    progress: int
    done: bool
    error: str
    title: str
    novel_id: str | None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Job:
        extra = data.get("extra") or {}
        try:
            status = JobStatus(data["status"])
        except (KeyError, ValueError):
            status = JobStatus.FAILED
        return cls(
            id=data.get("id", ""),
            status=status,
            progress=_to_int(data.get("progress")),
            done=bool(data.get("is_done")),
            error=data.get("error") or extra.get("failure_detail") or "",
            title=data.get("job_title", ""),
            novel_id=extra.get("novel_id"),
        )


@dataclass(frozen=True)
class Artifact:
    """A produced file for a novel. ``output_file`` is the path under ``/static/``."""

    novel_id: str
    fmt: str
    file_name: str
    file_size: int
    output_file: str
    created_at: int

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Artifact:
        return cls(
            novel_id=data.get("novel_id", ""),
            fmt=data.get("format", ""),
            file_name=data.get("file_name", ""),
            file_size=_to_int(data.get("file_size")),
            output_file=data.get("output_file", ""),
            created_at=_to_int(data.get("created_at")),
        )


ProgressHook = Callable[[Job], None]


class WebnovelClient:
    """A thin, synchronous REST client for one lncrawl server and one account.

    lncrawl authenticates API calls with HTTP Basic (the account's username/email and
    password); its short-lived "API tokens" are not accepted as bearer credentials. The
    EPUB download is the exception: ``/static`` ignores the Authorization header and wants
    a login token in the query string, so the client logs in for that one call.

    Holds an :class:`httpx.Client` (a connection pool), so close it when done —
    use it as a context manager, or keep one on ``app.state`` for the app's life.
    """

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = True,
        timeout: float = 60.0,
        max_download_bytes: int | None = None,
    ) -> None:
        import httpx  # imported on first use: it takes about 2 MB of memory

        self._max_download_bytes = max_download_bytes
        self._username = username
        self._password = password
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            auth=httpx.BasicAuth(username, password),
            verify=verify_tls,
            timeout=timeout,
            follow_redirects=True,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> WebnovelClient | None:
        """Build a client from configuration, or None when the feature is unconfigured."""
        if not (settings.lncrawl_url and settings.lncrawl_username and settings.lncrawl_password):
            return None
        return cls(
            settings.lncrawl_url,
            settings.lncrawl_username,
            settings.lncrawl_password,
            verify_tls=settings.lncrawl_verify_tls,
            timeout=settings.lncrawl_timeout,
            max_download_bytes=settings.max_upload_bytes,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> WebnovelClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- low level ----------------------------------------------------------------------------

    def _json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        import httpx

        try:
            resp = self._http.request(method, path, json=payload)
            resp.raise_for_status()
            return resp.json()
        except ValueError as exc:  # not JSON
            raise WebnovelError("The web-novel server sent an unexpected reply.") from exc
        except httpx.HTTPStatusError as exc:
            raise WebnovelError(
                f"The web-novel server rejected the request ({exc.response.status_code})."
            ) from exc
        except httpx.ReadTimeout as exc:
            raise WebnovelNoAnswer("The web-novel server did not answer in time.") from exc
        except httpx.HTTPError as exc:
            raise WebnovelUnavailable(f"Could not reach the web-novel server: {exc}.") from exc

    # -- submitting jobs ----------------------------------------------------------------------

    def submit_fetch(self, url: str, *, full: bool = True) -> str:
        """Start crawling a novel: with ``full``, its chapters too; without, only its details
        and chapter list (quick). Returns the job id to poll."""
        job = self._json("POST", "/api/job/create/fetch-novels", {"urls": [url], "full": full})
        return str(_field(job, "id"))

    def submit_make_epub(self, novel_id: str) -> str:
        """Start rendering a crawled novel to EPUB. Returns the job id to poll."""
        payload = {"novel_id": novel_id, "formats": ["epub"]}
        job = self._json("POST", "/api/job/create/make-artifacts", payload)
        return str(_field(job, "id"))

    def submit_fetch_latest(self, novel_id: str) -> str:
        """Refresh metadata, download every chapter lncrawl has no text for yet and render a
        fresh EPUB, in one job (the refresh button, and the second step of linking a book)."""
        payload = {"novel_id": novel_id}
        job = self._json("POST", "/api/job/create/fetch-latest", payload)
        return str(_field(job, "id"))

    # -- polling ------------------------------------------------------------------------------

    def job(self, job_id: str) -> Job:
        return Job.from_json(self._json("GET", f"/api/job/{job_id}"))

    def cancel_job(self, job_id: str) -> None:
        self._json("POST", f"/api/job/{job_id}/cancel")

    def wait_for_job(
        self,
        job_id: str,
        *,
        interval: float = 3.0,
        on_progress: ProgressHook | None = None,
    ) -> Job:
        """Poll until the job finishes. Returns it on SUCCESS, else raises WebnovelJobError.

        Blocks for the length of the crawl — call this from a background worker, never
        from a request handler.
        """
        while True:
            job = self.job(job_id)
            if on_progress is not None:
                on_progress(job)
            if job.done:
                if job.status is JobStatus.SUCCESS:
                    return job
                raise WebnovelJobError(
                    job.error or f"The crawl did not finish ({job.status.name.lower()})."
                )
            time.sleep(interval)

    # -- artifacts ----------------------------------------------------------------------------

    def latest_epub(self, novel_id: str) -> Artifact:
        """The newest EPUB for a novel. Look up by novel_id — not by the submitted job id,
        whose artifacts are produced by a child job."""
        data = self._json("GET", f"/api/novel/{novel_id}/artifacts")
        if not isinstance(data, list):
            raise WebnovelError("The web-novel server sent an unexpected reply.")
        epubs = [
            Artifact.from_json(a)
            for a in data
            if isinstance(a, dict) and a.get("format") == "epub" and a.get("is_available")
        ]
        if not epubs:
            raise WebnovelError("The web-novel server produced no EPUB for this novel.")
        return max(epubs, key=lambda a: a.created_at)

    def _login_token(self) -> str:
        """A short-lived login token for the one endpoint (``/static``) that needs it."""
        import httpx

        try:
            resp = self._http.post(
                "/api/auth/login", json={"email": self._username, "password": self._password}
            )
            resp.raise_for_status()
            return str(_field(resp.json(), "token"))
        except ValueError as exc:  # not JSON
            raise WebnovelError("The web-novel server sent an unexpected reply.") from exc
        except httpx.HTTPStatusError as exc:
            raise WebnovelError(
                f"The web-novel server rejected the sign-in ({exc.response.status_code})."
            ) from exc
        except httpx.HTTPError as exc:
            raise WebnovelUnavailable(f"Could not sign in to the web-novel server: {exc}.") from exc

    def download_epub(self, artifact: Artifact, dest: Path) -> Path:
        """Stream the EPUB to ``dest``. The /static guard reads the token from the query
        string (the Authorization header is ignored there), so a login token is passed."""
        import httpx

        dest.parent.mkdir(parents=True, exist_ok=True)
        # The path comes from the server's reply and goes next to a login token: only a plain
        # relative path is followed, and never a redirect (which would carry the token along).
        parts = artifact.output_file.split("/")
        if (
            not artifact.output_file
            or artifact.output_file.startswith(("/", "\\"))
            or "://" in artifact.output_file
            or any(part in ("", ".", "..") or "\\" in part for part in parts)
        ):
            raise WebnovelError("The web-novel server sent an unexpected file path.")
        token = self._login_token()
        try:
            with self._http.stream(
                "GET",
                f"/static/{artifact.output_file}",
                params={"token": token},
                follow_redirects=False,
            ) as resp:
                resp.raise_for_status()
                limit = self._max_download_bytes
                written = 0
                with dest.open("wb") as fh:
                    for chunk in resp.iter_bytes(1024 * 64):
                        written += len(chunk)
                        if limit is not None and written > limit:
                            raise WebnovelError("The EPUB is larger than the upload limit.")
                        fh.write(chunk)
        except WebnovelError:
            dest.unlink(missing_ok=True)
            raise
        except httpx.HTTPStatusError as exc:
            dest.unlink(missing_ok=True)
            raise WebnovelError(
                f"The web-novel server rejected the download ({exc.response.status_code})."
            ) from exc
        except httpx.HTTPError as exc:
            dest.unlink(missing_ok=True)
            raise WebnovelUnavailable(f"Could not download the EPUB: {exc}.") from exc
        if artifact.file_size and dest.stat().st_size != artifact.file_size:
            dest.unlink(missing_ok=True)
            raise WebnovelError("The downloaded EPUB was incomplete; try again.")
        return dest


# --- Orchestration (DB-backed; drives the two-step import and the refresh) ------------------
#
# A web novel runs through its lncrawl jobs entirely in that server; Bookshelf tracks one
# WebnovelImport row and advances it a step at a time, driven by the Webnovels tab polling
# ``advance`` (once when the tab loads, then every few seconds). No background threads: each poll
# is a quick request that checks the current job and, when it finishes, either starts the next
# one or imports the finished EPUB. Loading the tab itself never waits for lncrawl.
#
# Stages (``WebnovelImport.stage``), each one lncrawl job:
#   fetch   a new novel: crawl it with all chapters, then -> render
#   render  build the EPUB, then import it
#   link    an existing book: read only the novel's details and chapter list, then -> update,
#           so chapters lncrawl already has are not crawled again
#   update  fetch-latest: missing chapters and a fresh EPUB, then import it

_LOG_LINES = 60
_LOG_CHARS = 6000
LOST_CONTACT_LIMIT = timedelta(hours=24)
_advancing: set[int] = set()  # ids of imports being advanced right now (this process)
_advancing_lock = threading.Lock()


def _clean_url(url: str | None) -> str:
    """The trimmed source URL, or a user-facing error if it is not a usable http(s) address."""
    text = (url or "").strip()
    if not text:
        raise WebnovelError("Enter a novel URL.")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise WebnovelError("Enter a web address starting with http:// or https://.")
    if len(text) > MAX_URL_LENGTH:
        raise WebnovelError("That web address is too long.")
    return text


def list_imports(db: Session, user: User) -> list[WebnovelImport]:
    return list(
        db.scalars(
            select(WebnovelImport)
            .where(WebnovelImport.user_id == user.id)
            .order_by(WebnovelImport.created_at.desc(), WebnovelImport.id.desc())
        )
    )


def get_import(db: Session, user: User, import_id: int) -> WebnovelImport | None:
    return db.scalar(
        select(WebnovelImport).where(
            WebnovelImport.id == import_id, WebnovelImport.user_id == user.id
        )
    )


def for_book(db: Session, user: User, book_id: int) -> WebnovelImport | None:
    return db.scalar(
        select(WebnovelImport).where(
            WebnovelImport.book_id == book_id, WebnovelImport.user_id == user.id
        )
    )


def delete_import(db: Session, record: WebnovelImport, settings: Settings | None = None) -> None:
    """Remove the tracking row (and stop a running crawl); the imported book, if any, stays in
    the library."""
    if settings is not None and record.state == "running" and record.job_id:
        client = WebnovelClient.from_settings(settings)
        if client is not None:
            try:
                with client:
                    client.cancel_job(record.job_id)
            except WebnovelError:
                pass  # best effort, like cancel_import
    db.delete(record)
    db.commit()


def cancel_import(db: Session, record: WebnovelImport) -> str | None:
    """Mark a running fetch as canceled. Returns the lncrawl job to stop, if there is one
    (``cancel_job``, after answering the request)."""
    if record.state != "running":
        return None
    job_id = record.job_id
    record.state = "canceled"
    record.job_id = None
    _log(record, "Canceled.")
    db.commit()
    return job_id


def cancel_job(settings: Settings, job_id: str) -> None:
    """Tell lncrawl to stop a job (best effort)."""
    client = WebnovelClient.from_settings(settings)
    if client is None:
        return
    try:
        with client:
            client.cancel_job(job_id)
    except WebnovelError:
        pass


def start_import(db: Session, settings: Settings, user: User, url: str) -> WebnovelImport:
    """Submit a crawl for ``url`` and create the tracking row (state=running, stage=fetch)."""
    url = _clean_url(url)
    client = _client_or_error(settings)
    with client:
        job_id = client.submit_fetch(url)
    record = WebnovelImport(
        user_id=user.id,
        source_url=url,
        title=url,
        job_id=job_id,
        state="running",
        stage="fetch",
    )
    _log(record, "Queued the crawl.")
    db.add(record)
    db.commit()
    return record


def link_book(db: Session, settings: Settings, user: User, book: Book, url: str) -> WebnovelImport:
    """Link an existing book to a web source so it can be updated. Submits a crawl; when it
    finishes, the book's file is replaced with lncrawl's EPUB (or left as-is if identical), and
    the book gains a novel id for future refreshes. Transferred web novels resume this way."""
    url = _clean_url(url)
    existing = for_book(db, user, book.id)
    if existing is not None:
        # A live link (running, or already attached to a novel) must not be clobbered. A leftover
        # from a link that never worked (failed/canceled, no novel id) is just noise: drop it so
        # the user can try again instead of being told the book is "already linked".
        if existing.state == "running" or existing.novel_id:
            raise WebnovelError("This book is already linked to a web source.")
        db.delete(existing)
        db.flush()
    client = _client_or_error(settings)
    with client:
        job_id = client.submit_fetch(url, full=False)
    record = WebnovelImport(
        user_id=user.id,
        book_id=book.id,
        source_url=url,
        title=book.title,
        job_id=job_id,
        state="running",
        stage="link",
    )
    _log(record, "Linking to the web source.")
    db.add(record)
    db.commit()
    return record


def start_refresh(db: Session, record: WebnovelImport) -> WebnovelImport:
    """Queue the novel for lncrawl's fetch-latest (new chapters, then a fresh EPUB). Does not
    talk to lncrawl: a running import without a job is sent by the next ``advance``."""
    if record.state == "running":
        return record
    if not record.novel_id:
        raise WebnovelError("This novel can't be refreshed yet.")
    record.job_id = None
    record.state = "running"
    record.stage = "update"
    _log(record, "Checking for new chapters.")
    db.commit()
    return record


def retry_import(db: Session, record: WebnovelImport) -> WebnovelImport:
    """Queue a failed or canceled import again, like ``start_refresh``, from where it can pick
    up: a novel lncrawl already knows is updated (fetch-latest), a book being linked reads its
    source again, and a new novel is crawled again (lncrawl skips the chapters it already
    downloaded)."""
    if record.state not in ("failed", "canceled"):
        return record
    if record.novel_id:
        return start_refresh(db, record)
    record.job_id = None
    record.state = "running"
    record.stage = "link" if record.book_id is not None else "fetch"
    _log(record, "Trying again.")
    db.commit()
    return record


def send_queued(
    sessions: Callable[[], Session], storage: Storage, settings: Settings, import_id: int
) -> None:
    """Send a queued import to lncrawl, after the request that queued it was answered. If that
    doesn't work out (restart, lncrawl down), the next status poll sends it."""
    with sessions() as db:
        record = db.get(WebnovelImport, import_id)
        user = db.get(User, record.user_id) if record is not None else None
        if record is not None and user is not None and not record.job_id:
            advance(db, storage, settings, user, record)


def advance(
    db: Session, storage: Storage, settings: Settings, user: User, record: WebnovelImport
) -> WebnovelImport:
    """Move a running import forward by one step: send it to lncrawl if it has no job yet, else
    look at its job. A no-op once it is ready or failed."""
    if record.state != "running":
        return record
    # One step at a time per import: the card polls every few seconds and a download can take
    # longer, so a second poll (or tab) would otherwise repeat the step.
    with _advancing_lock:
        if record.id in _advancing:
            return record
        _advancing.add(record.id)
    try:
        # Another request may have moved it on between loading the record and getting here.
        current = db.get(WebnovelImport, record.id, populate_existing=True)
        if current is None or current.state != "running":
            return record
        return _advance(db, storage, settings, user, record)
    finally:
        with _advancing_lock:
            _advancing.discard(record.id)


def _still_running(db: Session, record: WebnovelImport) -> bool:
    """False if it was canceled or removed while we were talking to lncrawl."""
    with db.no_autoflush:
        state = db.scalar(select(WebnovelImport.state).where(WebnovelImport.id == record.id))
    return state == "running"


def _submit(db: Session, record: WebnovelImport, client: WebnovelClient) -> None:
    """Send a queued import (``start_refresh``, ``retry_import``) to lncrawl."""
    try:
        if record.novel_id:
            job_id = client.submit_fetch_latest(record.novel_id)
        else:
            job_id = client.submit_fetch(record.source_url, full=record.stage != "link")
    except WebnovelNoAnswer as exc:
        # lncrawl may have taken the job: sending it again with every poll would pile them up.
        raise WebnovelError(str(exc)) from exc
    if not _still_running(db, record):
        client.cancel_job(job_id)
        return
    record.job_id = job_id
    db.commit()


def _advance(
    db: Session, storage: Storage, settings: Settings, user: User, record: WebnovelImport
) -> WebnovelImport:
    client = WebnovelClient.from_settings(settings)
    if client is None:
        _fail(db, record, "Web-novel fetching is not configured.")
        return record
    try:
        with client:
            if not record.job_id:
                _submit(db, record, client)
                return record
            job = client.job(record.job_id)
            if not job.done:
                record.message = _running_message(record, job)
                db.commit()
                return record
            if job.status is not JobStatus.SUCCESS:
                # A failed crawl may still have created the novel in lncrawl: remember it, so
                # "Try again" continues that novel (only the missing chapters) instead of
                # starting from nothing.
                record.novel_id = record.novel_id or job.novel_id
                if job.error:
                    _fail(db, record, job.error, crawler=True)
                else:
                    _fail(db, record, "The crawl did not finish.")
                return record
            if record.stage == "fetch":
                _after_fetch(db, record, client, job)
            elif record.stage == "link":
                _after_link(db, record, client, job)
            else:
                _ingest(db, storage, settings, user, record, client)
    except WebnovelUnavailable:
        if not _still_running(db, record):
            return record
        # A busy or briefly unreachable lncrawl: leave the import running and retry next poll,
        # rather than failing a crawl that lncrawl is finishing fine.
        lost = "Lost contact with the web-novel server; will retry."
        # The message only changes on the first failed poll, so ``updated_at`` is when contact
        # was lost: give up after a day instead of polling a dead server for ever.
        if record.message == lost and utcnow() - record.updated_at > LOST_CONTACT_LIMIT:
            _fail(db, record, "Lost contact with the web-novel server for too long.")
        else:
            record.message = lost
            db.commit()
    except WebnovelError as exc:
        if _still_running(db, record):
            _fail(db, record, str(exc))
    return record


def _client_or_error(settings: Settings) -> WebnovelClient:
    client = WebnovelClient.from_settings(settings)
    if client is None:
        raise WebnovelError("Web-novel fetching is not configured.")
    return client


def _after_fetch(db: Session, record: WebnovelImport, client: WebnovelClient, job: Job) -> None:
    novel_id = job.novel_id or record.novel_id
    if not novel_id:
        _fail(db, record, "The crawl finished without a novel id.")
        return
    record.novel_id = novel_id
    record.job_id = client.submit_make_epub(novel_id)
    record.stage = "render"
    _log(record, "Crawl finished; building the EPUB.")
    db.commit()


def _after_link(db: Session, record: WebnovelImport, client: WebnovelClient, job: Job) -> None:
    novel_id = job.novel_id or record.novel_id
    if not novel_id:
        _fail(db, record, "The source was read without a novel id.")
        return
    record.novel_id = novel_id
    record.job_id = client.submit_fetch_latest(novel_id)
    record.stage = "update"
    _log(record, "Found the novel; fetching the chapters lncrawl doesn't have yet.")
    db.commit()


def _ingest(
    db: Session,
    storage: Storage,
    settings: Settings,
    user: User,
    record: WebnovelImport,
    client: WebnovelClient,
) -> None:
    artifact = client.latest_epub(record.novel_id or "")
    temp = storage.new_temp_path()
    try:
        client.download_epub(artifact, temp)
        with temp.open("rb") as handle:
            if record.book_id is None:
                _create_book(db, storage, settings, user, record, artifact.file_name, handle)
            else:
                _replace_book(db, storage, settings, record, artifact.file_name, handle, temp)
    finally:
        temp.unlink(missing_ok=True)


def _create_book(
    db: Session,
    storage: Storage,
    settings: Settings,
    user: User,
    record: WebnovelImport,
    filename: str,
    handle: Any,
) -> None:
    try:
        book = library.import_book(
            db, storage, user, filename, handle, max_bytes=settings.max_upload_bytes
        )
    except library.DuplicateBookError as exc:
        record.book_id = exc.book.id
        record.title = exc.book.title
        _finish(db, record, "This novel is already in your library.")
        return
    except library.LibraryError as exc:
        _fail(db, record, str(exc))
        return
    record.book_id = book.id
    record.title = book.title
    _finish(db, record, "Imported the EPUB.")


def _replace_book(
    db: Session,
    storage: Storage,
    settings: Settings,
    record: WebnovelImport,
    filename: str,
    handle: Any,
    path: Path,
) -> None:
    book = db.get(Book, record.book_id)
    if book is None:
        _fail(db, record, "The book is no longer in your library.")
        return
    record.title = book.title
    old = chapters.outline_of(storage, book)
    new = chapters.outline_of_path(path)
    if old is not None and new is not None and old.spine_sizes == new.spine_sizes:
        # lncrawl renders a new EPUB on every update. When its chapters are the same as the
        # book's, keep the current file: a new one would only change the document hash, which
        # makes e-readers download the book again.
        _finish(db, record, f"No new chapters ({_chapters(new.chapter_total)}).")
        return
    try:
        library.replace_file(
            db, storage, book, filename, handle, max_bytes=settings.max_upload_bytes
        )
    except library.LibraryError as exc:
        # The fresh EPUB may be identical (no new chapters): not a failure.
        _finish(db, record, str(exc))
        return
    _finish(db, record, _update_message(old, new))


def _chapters(count: int) -> str:
    return f"{count} chapter{'s' if count != 1 else ''}"


def _update_message(old: chapters.Outline | None, new: chapters.Outline | None) -> str:
    """What an update brought, as far as the two files' tables of contents tell."""
    if old is None or new is None:
        return "Updated the book with a new EPUB."
    added = new.chapter_total - old.chapter_total
    if added > 0:
        return f"Added {_chapters(added)} (now {new.chapter_total})."
    if added < 0:
        return (
            f"Updated; the source now has {_chapters(new.chapter_total)} (was {old.chapter_total})."
        )
    return f"Updated the existing chapters; no new ones ({_chapters(new.chapter_total)})."


_STAGE_LABELS = {
    "fetch": "Crawling chapters",
    "link": "Reading the source",
    "update": "Checking for new chapters",
}


def _running_message(record: WebnovelImport, job: Job) -> str:
    what = _STAGE_LABELS.get(record.stage, "Building the EPUB")
    return f"{what}… {job.progress}%"[:500]


def _finish(db: Session, record: WebnovelImport, message: str) -> None:
    record.state = "ready"
    record.stage = "done"
    record.job_id = None
    _log(record, message)
    db.commit()


def _fail(db: Session, record: WebnovelImport, message: str, *, crawler: bool = False) -> None:
    """Mark the import failed. ``crawler`` says ``message`` is the web-novel server's own
    error text: the log keeps it apart from Bookshelf's lines (see ``_log``)."""
    record.state = "failed"
    record.job_id = None
    if crawler:
        _log(record, "The web-novel server reported an error.", detail=message)
        record.message = message[:500]
    else:
        _log(record, message)
    db.commit()


def _log(record: WebnovelImport, message: str, detail: str = "") -> None:
    """Add a line to the import's log, stamped with the server's local time. ``detail`` is text
    from the web-novel server: its lines are stored without a stamp, which is how the log
    display tells them from Bookshelf's own (``templating.log_entries``)."""
    record.message = message[:500]
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    lines = record.log.splitlines() if record.log else []
    lines.append(f"{stamp} {message}")
    lines.extend(line for line in detail.splitlines() if line.strip())
    record.log = "\n".join(lines[-_LOG_LINES:])[:_LOG_CHARS]
