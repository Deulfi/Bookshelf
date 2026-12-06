"""Tests for file naming patterns: rendering, validation, the settings card and its preview."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bookshelf.config import Settings
from bookshelf.main import create_app
from bookshelf.models import Book
from bookshelf.services import library as library_service
from bookshelf.services import naming
from bookshelf.services.naming import BookFields, NamingError, render

from .conftest import make_epub, upload

_INVALID = re.compile(r"[\\/:*?\"<>|\x00-\x1f]")


def _clean(value: str | None, limit: int = 100) -> str:
    value = _INVALID.sub(" ", value or "")
    return " ".join(value.split())[:limit].strip(" .")


def _old_layout(author, series, title, fmt, series_index=None) -> str:
    """The hardcoded layout used before naming patterns, as a reference."""
    name = _clean(title) or "book"
    series_name = _clean(series)
    if series_name == name and series_index is None:
        series_name = ""
    folder = name
    if series_name and series_index is not None:
        number = int(series_index) if float(series_index).is_integer() else series_index
        folder = _clean(f"Vol {number} - {name}", limit=110)
    segments = [s for s in (_clean(author), series_name) if s]
    return "/".join([*segments, folder, f"{name}.{fmt}"])


@pytest.mark.parametrize(
    ("author", "series", "title", "index"),
    [
        ("Ann Leckie", "Imperial Radch", "Ancillary Sword", 2.0),
        ("A", "S", "Novella", 1.5),
        ("A", "S", "No Number", None),
        ("A", None, "Alone", 3),
        (None, None, "Anonymous", None),
        ("K", "Might As Well", "Might As Well", None),
        ("F. Herbert", "Dune", "Dune", 1),
        ("J. R. R. Tolkien.", " The  Lord: of the Rings ", "...Fellowship?", 1),
        (None, None, "???", None),
        ("..", ".", "../../evil", None),
        ("A" * 150, "S" * 150, "T" * 150, 12),
        ("A", "S", "x" * 99 + " y", 3),
    ],
)
def test_default_pattern_matches_the_old_layout_without_a_file_name(author, series, title, index):
    """Without an original file name the default falls back to the title, which is exactly the
    layout used before naming patterns."""
    fields = BookFields(title=title, author=author, series=series, series_index=index)
    assert render(naming.DEFAULT_PATTERN, fields, "epub") == _old_layout(
        author, series, title, "epub", index
    )


def test_default_pattern_keeps_the_uploaded_file_name():
    fields = BookFields(
        title="Neuromancer",
        author="William Gibson",
        series="Sprawl",
        series_index=1,
        original_filename="gibson_neuromancer.epub",
    )
    assert render(naming.DEFAULT_PATTERN, fields, "epub") == (
        "William Gibson/Sprawl/Vol 1 - Neuromancer/gibson_neuromancer.epub"
    )
    # A name that cleans down to nothing falls back to the title.
    nameless = BookFields(title="Neuromancer", original_filename="???.epub")
    assert render(naming.DEFAULT_PATTERN, nameless, "epub") == "Neuromancer/Neuromancer.epub"


def test_optional_groups_and_fallbacks():
    book = BookFields(title="Neuromancer", author="William Gibson", series="Sprawl", series_index=1)
    alone = BookFields(title="Neuromancer")
    pattern = "{author|Unknown Author}/[{series}/][{seriesIndex}. ]{title}[ ({language})]"
    assert render(pattern, book, "epub") == "William Gibson/Sprawl/1. Neuromancer.epub"
    assert render(pattern, alone, "pdf") == "Unknown Author/Neuromancer.pdf"
    # A group with one empty token is dropped as a whole, even if another one has a value.
    assert render("[{author} - {series} - ]{title}", book, "epub") == (
        "William Gibson - Sprawl - Neuromancer.epub"
    )
    assert render("[{author} - {language} - ]{title}", book, "epub") == "Neuromancer.epub"
    # Nested groups: the inner one can go while the outer one stays.
    assert render("[{author}[ ({language})]/]{title}", book, "epub") == (
        "William Gibson/Neuromancer.epub"
    )
    # An empty token outside a group leaves no empty folder behind.
    assert render("{publisher}/{title}", alone, "epub") == "Neuromancer.epub"


def test_values_cannot_add_folders_or_escape_the_library():
    fields = BookFields(title="../../etc/passwd", author="/", series="a/b", series_index=1)
    path = render("{author}/{series}/{title}", fields, "epub")
    assert path == "a b/etc passwd.epub"
    for pattern in ("../{title}", "/{title}", "./{author}/../{title}"):
        relative = render(pattern, fields, "epub")
        assert ".." not in relative.split("/")
        assert not relative.startswith("/")


def test_original_filename_and_more_tokens():
    fields = BookFields(
        title="T", language="de", publisher="Pub", original_filename="My.Book.v2.epub"
    )
    assert render("{publisher}/{language}/{originalFilename}", fields, "epub") == (
        "Pub/de/My.Book.v2.epub"
    )


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ("", "empty"),
        ("{title", "not closed"),
        ("[{title}", "not closed"),
        ("{title}]", "no matching"),
        ("title}", "no matching"),
        ("{nope}/{title}", "Unknown token"),
        ("{title}/", "file name"),
        ("books/all", "no tokens"),
        ("{" + "t" * 600 + "}", "too long"),
    ],
)
def test_validate_rejects_unusable_patterns(pattern, message):
    with pytest.raises(NamingError, match=message):
        naming.validate(pattern)


# --- Settings card ------------------------------------------------------------------------------


def _book(client: TestClient, book_id: int) -> Book:
    with client.app.state.sessionmaker() as db:
        return db.get(Book, book_id)


def test_settings_card_and_live_preview(admin_client: TestClient):
    page = admin_client.get("/settings").text
    assert 'id="file-naming"' in page
    assert "Ancillary Sword" in page  # the sample book's preview is rendered with the page

    preview = admin_client.post(
        "/settings/naming/preview", data={"pattern": "{author}/{title}"}
    ).text
    assert "Ann Leckie" in preview and "Imperial Radch" not in preview
    assert "No author" in preview

    error = admin_client.post("/settings/naming/preview", data={"pattern": "{nope}"})
    assert error.status_code == 200  # htmx only swaps successful responses
    assert "Unknown token" in error.text

    book_id = upload(admin_client, "x.epub", make_epub(title="Mine", author="Me")).json()["id"]
    assert f'value="{book_id}"' in admin_client.get("/settings").text
    preview = admin_client.post(
        "/settings/naming/preview", data={"pattern": "{author}/{title}", "book": str(book_id)}
    ).text
    assert "Me" in preview and "Mine" in preview


def test_saved_pattern_is_used_for_uploads_and_kept(settings: Settings, admin_client):
    response = admin_client.post(
        "/settings/naming", data={"pattern": "{author|Unknown}/{title}"}, follow_redirects=False
    )
    assert response.status_code == 303
    # The "saved" message is marked so app.js clears it from the address and fades it out.
    assert 'data-flash="naming"' in admin_client.get(response.headers["location"]).text
    book_id = upload(admin_client, "a.epub", make_epub(title="Pat", author="Ann")).json()["id"]
    assert _book(admin_client, book_id).file_path == "Ann/Pat.epub"

    bad = admin_client.post("/settings/naming", data={"pattern": "{title"})
    assert bad.status_code == 422
    assert "not closed" in bad.text
    assert admin_client.app.state.scanner.naming_pattern == "{author|Unknown}/{title}"

    # A restart reads the saved pattern back.
    with TestClient(create_app(settings)) as again:
        assert again.app.state.storage.naming_pattern == "{author|Unknown}/{title}"

    reset = admin_client.post("/settings/naming", data={"action": "reset", "pattern": ""})
    assert admin_client.app.state.storage.naming_pattern == naming.DEFAULT_PATTERN
    assert "reset to the default" in reset.text and "pattern saved" not in reset.text


def test_naming_settings_are_for_admins(admin_client: TestClient):
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert 'id="file-naming"' not in admin_client.get("/settings").text
    assert admin_client.post("/settings/naming", data={"pattern": "{title}"}).status_code == 403
    assert admin_client.post("/settings/naming/preview", data={"pattern": "x"}).status_code == 403
    assert admin_client.app.state.storage.naming_pattern == naming.DEFAULT_PATTERN


def test_edits_move_files_only_when_the_pattern_uses_the_value(admin_client: TestClient):
    book_id = upload(admin_client, "a.epub", make_epub(title="Old", author="Ann")).json()["id"]
    old_path = _book(admin_client, book_id).file_path
    admin_client.post("/settings/naming", data={"pattern": "{language|xx}/{title}"})
    storage = admin_client.app.state.storage
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        # Not used by the pattern: the file stays where the old pattern put it.
        library_service.update_metadata(db, storage, book, author="Someone")
        assert book.file_path == old_path
        library_service.update_metadata(db, storage, book, language="fr")
        assert book.file_path == "fr/Old.epub"
        root = storage.library_root(book.user_id)
        assert (root / "fr" / "Old.epub").is_file()
        assert not (root / Path(old_path)).exists()
