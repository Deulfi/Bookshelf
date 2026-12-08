"""Guards for costs that are easy to bring back: idle memory, book page work, request bodies."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from bookshelf import bodylimit
from bookshelf.config import Settings
from bookshelf.main import create_app
from bookshelf.models import Book
from bookshelf.services import chapters, koreader_stats, reading_stats
from bookshelf.services.metadata.base import MAX_COVER_BYTES


def test_rarely_used_libraries_are_not_loaded_at_startup() -> None:
    code = "import sys, bookshelf.main; print({'httpx', 'alembic', 'pypdf'} & set(sys.modules))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.stdout.strip() == "set()", result.stderr


def test_session_log_only_looks_up_the_chapters_it_shows(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sittings = tuple(
        koreader_stats.Sitting(1_700_000_000 + i * 5000, 60, i + 1, i + 1, i + 1, 300)
        for i in range(300)
    )
    monkeypatch.setattr(koreader_stats, "sittings", lambda path, md5: sittings)
    looked_up = []
    original = chapters.Outline.chapter_at

    def chapter_at(self: chapters.Outline, *place):
        looked_up.append(place)
        return original(self, *place)

    monkeypatch.setattr(chapters.Outline, "chapter_at", chapter_at)
    toc = tuple((i, f"Chapter {i + 1}") for i in range(30))
    outline = chapters.Outline(30, toc, (100,) * 30)  # no source: reading a file would fail
    state = client.app.state
    with state.sessionmaker() as db:
        result = reading_stats.book_sessions(
            db,
            state.storage,
            Book(user_id=1, partial_md5="x"),
            ZoneInfo("UTC"),
            page=2,
            per_page=10,
            outline=outline,
        )
    rows = result.rows
    assert (len(rows), result.page, result.pages, result.total) == (10, 2, 30, 300)
    assert rows[0].detail == "page 290 of 300"
    assert rows[0].chapters == "Ch. 30"
    assert len(looked_up) == 20  # start and end of ten rows


@pytest.mark.parametrize("auth", ["password", "none"])
@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_bodies_are_refused(tmp_path: Path, auth: str, chunked: bool) -> None:
    def body(size: int):
        data = b"a" * size
        return iter([data[: size // 2], data[size // 2 :]]) if chunked else data

    settings = Settings(data_dir=tmp_path / "data", max_upload_mb=1, auth=auth)
    with TestClient(create_app(settings)) as client:
        json = {"Content-Type": "application/json"}
        too_big = bodylimit.MAX_BODY_BYTES + 1
        assert client.put("/syncs/progress", content=body(too_big), headers=json).status_code == 413
        assert client.put("/syncs/progress", content=body(1000), headers=json).status_code == 422
        # Uploads and covers may be larger.
        form = {"Content-Type": "multipart/form-data; boundary=b"}
        assert client.post("/api/books", content=body(too_big), headers=form).status_code != 413
        too_big = MAX_COVER_BYTES + bodylimit.MB + 1
        response = client.post("/api/books", content=body(too_big), headers=form)
        assert response.status_code == 413
        assert "larger" in response.json()["detail"]


def test_no_public_api_schema(client: TestClient) -> None:
    assert client.get("/openapi.json").status_code == 404
