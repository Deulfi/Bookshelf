"""Input limits and malformed-input handling (from the 2026-11-26 code review)."""

from __future__ import annotations

import io
import threading
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from bookshelf.models import Book
from bookshelf.routers import library as library_router
from bookshelf.security import md5_hex
from bookshelf.services import chapters, webnovels
from bookshelf.services.files import FileStore, PreconditionFailed
from bookshelf.services.metadata.base import read_member
from bookshelf.services.webnovels import Artifact, WebnovelClient, WebnovelError

from .conftest import ADMIN, make_epub, upload

HEADERS = {"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}


# --- cover upload ----------------------------------------------------------------------------


def test_oversized_cover_is_rejected(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(library_router, "MAX_COVER_UPLOAD_BYTES", 1024)
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    response = admin_client.post(
        f"/books/{book_id}",
        data={"title": "Changed"},
        files={"cover": ("cover.jpg", b"x" * 2048, "image/jpeg")},
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "too large" in response.text


# --- KOSync field lengths --------------------------------------------------------------------


def test_kosync_rejects_oversized_fields(admin_client: TestClient) -> None:
    body = {"document": "d" * 129, "progress": "p", "percentage": 0.5}
    response = admin_client.put("/syncs/progress", json=body, headers=HEADERS)
    assert response.status_code == 403
    assert response.json()["code"] == 2003

    body = {"document": "d" * 32, "progress": "p" * 5000, "percentage": 0.5}
    assert admin_client.put("/syncs/progress", json=body, headers=HEADERS).status_code == 403

    body = {"document": "d" * 128, "progress": "p" * 100, "percentage": 0.5}
    assert admin_client.put("/syncs/progress", json=body, headers=HEADERS).status_code == 200


# --- blank form fields -----------------------------------------------------------------------


def test_blank_login_and_setup_rerender_the_page(client: TestClient) -> None:
    setup = client.post("/setup", data={"username": "", "password": "", "password_confirm": ""})
    assert setup.status_code == 422
    assert "text/html" in setup.headers["content-type"]

    client.post(
        "/setup",
        data={"username": "admin", "password": "secret123", "password_confirm": "secret123"},
    )
    client.cookies.clear()
    login = client.post("/login", data={"username": "", "password": ""})
    assert login.status_code == 401
    assert "text/html" in login.headers["content-type"]


# --- chapters: nesting and oversized members -------------------------------------------------


def _nested_epub(depth: int) -> bytes:
    """make_epub's book with a chapter nested deeper than the recursion limit allows."""
    source = zipfile.ZipFile(io.BytesIO(make_epub()))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "OEBPS/text.xhtml":
                nested = "<div>" * depth + "<p>text</p>" + "</div>" * depth
                data = f"<html><body>{nested}</body></html>".encode()
            archive.writestr(info.filename, data)
    return buffer.getvalue()


def test_deeply_nested_chapter_reads_as_unavailable(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "deep.epub", _nested_epub(3000)).json()["id"]
    assert admin_client.get(f"/books/{book_id}").status_code == 200
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        outline = chapters.outline_of(admin_client.app.state.storage, book)
    assert outline is not None
    assert outline.section(0) is None  # RecursionError in the walk is handled, not raised


def test_read_member_refuses_oversized_member() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.xml", b"a" * 5000)
        archive.writestr("small.xml", b"<a/>")
    with zipfile.ZipFile(buffer) as archive:
        assert read_member(archive, "small.xml", limit=100) == b"<a/>"
        with pytest.raises(ValueError):
            read_member(archive, "big.xml", limit=100)


# --- WebDAV commit ---------------------------------------------------------------------------


def test_concurrent_if_match_commits_only_one_wins(tmp_path: Path) -> None:
    store = FileStore(tmp_path)
    first = store.new_temp_path()
    first.write_bytes(b"v1")
    store.commit(first, "a.sqlite3")
    etag = store.get("a.sqlite3").etag

    results: list[str] = []

    def put(content: bytes) -> None:
        temp = store.new_temp_path()
        temp.write_bytes(content)
        try:
            store.commit(temp, "a.sqlite3", if_match=etag)
            results.append("ok")
        except PreconditionFailed:
            results.append("412")

    threads = [threading.Thread(target=put, args=(b"v%d" % i,)) for i in range(2, 8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 1
    assert results.count("412") == len(threads) - 1


# --- web-novel client ------------------------------------------------------------------------


def _client(handler, **kwargs) -> WebnovelClient:
    client = WebnovelClient("https://lncrawl.test", "u", "p", **kwargs)
    client._http = httpx.Client(
        base_url="https://lncrawl.test", transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.parametrize("url", ["ftp://x.test/a", "javascript:alert(1)", "novel", "http://"])
def test_novel_url_must_be_http(url: str) -> None:
    with pytest.raises(WebnovelError):
        webnovels._clean_url(url)


def test_novel_url_length_and_trim() -> None:
    assert webnovels._clean_url("  https://x.test/n  ") == "https://x.test/n"
    with pytest.raises(WebnovelError):
        webnovels._clean_url("https://x.test/" + "a" * 600)


def test_unexpected_lncrawl_replies_become_webnovel_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/job/create"):
            return httpx.Response(200, json={"detail": "nope"})  # no "id"
        if request.url.path.endswith("/artifacts"):
            return httpx.Response(200, json={"detail": "nope"})  # not a list
        return httpx.Response(200, text="<html>not json</html>")

    client = _client(handler)
    with pytest.raises(WebnovelError):
        client.submit_fetch("https://x.test/n")
    with pytest.raises(WebnovelError):
        client.latest_epub("nv")
    with pytest.raises(WebnovelError):
        client.job("j1")


def test_job_with_garbage_progress_parses() -> None:
    job = webnovels.Job.from_json({"id": "j", "status": 1, "progress": "n/a"})
    assert job.progress == 0


def test_download_stops_at_the_size_cap(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "t"})
        return httpx.Response(200, content=b"x" * 10_000)

    artifact = Artifact("nv", "epub", "a.epub", 0, "novels/a.epub", 1)  # size unknown
    dest = tmp_path / "out.epub"
    with pytest.raises(WebnovelError):
        _client(handler, max_download_bytes=1000).download_epub(artifact, dest)
    assert not dest.exists()

    _client(handler, max_download_bytes=20_000).download_epub(artifact, dest)
    assert dest.stat().st_size == 10_000


# --- large libraries (2026-11-26 review, round 12) ------------------------------------------


def test_books_by_document_handles_more_ids_than_one_statement_takes(
    admin_client: TestClient,
) -> None:
    """A KOReader statistics database can list thousands of books; the lookup is chunked."""
    from sqlalchemy import select

    from bookshelf.db import IN_CHUNK
    from bookshelf.models import User
    from bookshelf.services import library

    book_id = upload(admin_client, "a.epub", make_epub(title="Known", series=None)).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        known = db.get(Book, book_id).partial_md5
        ids = [f"{n:032x}" for n in range(IN_CHUNK * 3)] + [known]
        found = library.books_by_document(db, user, ids)
    assert list(found) == [known]


def test_deleting_a_user_removes_their_book_files(admin_client: TestClient) -> None:
    from sqlalchemy import func, select

    from bookshelf.services import users

    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    app = admin_client.app
    storage = app.state.storage
    files = []
    with app.state.sessionmaker() as db:
        bob = users.get_by_username(db, "bob")
        for n in range(3):
            path = storage.library_root(bob.id) / f"b{n}.epub"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            files.append(path)
            db.add(
                Book(
                    user_id=bob.id,
                    title=f"B{n}",
                    original_filename=path.name,
                    file_path=path.name,
                    format="epub",
                    file_size=1,
                    partial_md5=f"{n:032x}",
                    filename_md5=f"{n:032x}",
                )
            )
        db.commit()
        users.delete_user(db, storage, bob)
        assert db.scalar(select(func.count(Book.id))) == 0
    assert not any(path.exists() for path in files)


def test_forwarded_allow_ips_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from bookshelf.config import Settings

    monkeypatch.delenv("BOOKSHELF_FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    assert Settings.from_env().forwarded_allow_ips == "127.0.0.1"
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "10.0.0.1")  # uvicorn's name, still honoured
    assert Settings.from_env().forwarded_allow_ips == "10.0.0.1"
    monkeypatch.setenv("BOOKSHELF_FORWARDED_ALLOW_IPS", "*")
    assert Settings.from_env().forwarded_allow_ips == "*"


# --- 2026-12-02 review fixes -----------------------------------------------------------------


def test_nan_and_oversized_numbers_are_rejected(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "n.epub", make_epub()).json()["id"]
    bad = admin_client.put(
        f"/api/books/{book_id}/position",
        content='{"progress": "/body/DocFragment[1]", "fraction": NaN}',
        headers={"content-type": "application/json"},
    )
    assert bad.status_code == 422
    assert admin_client.get("/?page=1000000000000000000000").status_code == 422
    assert admin_client.get(f"/read/{book_id}?fraction=nan").status_code == 422


def test_kosync_registration_needs_an_md5_key(client: TestClient) -> None:
    from bookshelf.routers import kosync

    assert kosync._SYNC_KEY.fullmatch(md5_hex("secret"))
    assert not kosync._SYNC_KEY.fullmatch("x" * 100)


def test_store_book_never_overwrites(tmp_path: Path) -> None:
    from bookshelf.storage import Storage

    storage = Storage(tmp_path)
    source = tmp_path / "src"
    source.write_bytes(b"one")
    first = storage.store_book(source, tmp_path / "lib", "A/B.epub")
    source.write_bytes(b"two")
    second = storage.store_book(source, tmp_path / "lib", "A/B.epub")
    assert first != second
    assert (tmp_path / "lib" / first).read_bytes() == b"one"


@pytest.mark.parametrize("path", ["../x.epub", "/abs.epub", "http://evil/x", "a//b.epub"])
def test_download_rejects_odd_artifact_paths(tmp_path: Path, path: str) -> None:
    client = WebnovelClient("http://lncrawl.invalid", "u", "p")
    artifact = Artifact("n", "epub", "x.epub", 0, path, 0)
    with pytest.raises(WebnovelError):
        client.download_epub(artifact, tmp_path / "out.epub")


def test_deleting_a_user_removes_rows_before_files(admin_client: TestClient) -> None:
    from bookshelf.services import users

    app = admin_client.app
    with app.state.sessionmaker() as db:
        user = users.create_user(db, "temp", password="secret1")
        users.delete_user(db, app.state.storage, user)
        assert users.get_by_username(db, "temp") is None


def test_metadata_edit_moves_the_file_only_when_the_layout_changes(
    admin_client: TestClient,
) -> None:
    from bookshelf.services import library

    book_id = upload(admin_client, "m.epub", make_epub(series=None)).json()["id"]
    app = admin_client.app
    storage = app.state.storage
    with app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        root = storage.library_root(book.user_id)
        own = root / "Own Layout" / "m.epub"  # as if registered in place by a scan
        own.parent.mkdir(parents=True)
        storage.find_book_file(book).replace(own)
        book.file_path = "Own Layout/m.epub"
        db.commit()
        library.update_metadata(db, storage, book, description="changed")
        assert book.file_path == "Own Layout/m.epub" and own.is_file()
        library.update_metadata(db, storage, book, title="Renamed")
        assert book.file_path != "Own Layout/m.epub"
        assert storage.find_book_file(book) is not None


def test_repeated_wrong_passwords_are_refused_without_checking(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bookshelf.services import users

    for _ in range(5):
        assert admin_client.get("/opds", auth=(ADMIN[0], "wrong")).status_code == 401
    calls = []
    monkeypatch.setattr(users, "authenticate", lambda *a: calls.append(a))
    blocked = admin_client.get("/opds", auth=(ADMIN[0], ADMIN[1]))
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert calls == []  # no password check was made
    sync = admin_client.get(
        "/users/auth", headers={"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}
    )
    assert sync.status_code == 429 and sync.json()["code"] == 2001
    login = admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    assert login.status_code == 429


def test_throttle_is_per_address_and_resets_on_success() -> None:
    from bookshelf.throttle import LoginThrottle

    throttle = LoginThrottle(limit=2, window=60)
    throttle.failed("1.1.1.1", "Ann")
    throttle.failed("1.1.1.1", "ann")
    assert throttle.retry_after("1.1.1.1", "ANN") > 0
    assert throttle.retry_after("2.2.2.2", "ann") == 0  # someone else can't lock Ann out
    throttle.succeeded("1.1.1.1", "ann")
    assert throttle.retry_after("1.1.1.1", "ann") == 0


def test_webdav_quota(tmp_path: Path) -> None:
    from bookshelf.config import Settings
    from bookshelf.main import create_app

    settings = Settings(data_dir=tmp_path / "data", max_webdav_mb=1)
    with TestClient(create_app(settings)) as c:
        c.post(
            "/setup",
            data={"username": ADMIN[0], "password": ADMIN[1], "password_confirm": ADMIN[1]},
        )
        half = b"x" * (600 * 1024)
        assert c.put("/webdav/a.bin", content=half, auth=ADMIN).status_code == 201
        assert c.put("/webdav/b.bin", content=half, auth=ADMIN).status_code == 507
        assert c.put("/webdav/a.bin", content=half + b"y", auth=ADMIN).status_code == 204
