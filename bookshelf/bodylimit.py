"""Caps how much of a request body is accepted.

FastAPI reads the whole body (JSON into memory, uploads into a temporary file) before it runs the
endpoint's dependencies, the login check among them. Without a cap, anyone who can reach the server
could fill its memory or disk with one request.
"""

from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .services.metadata.base import MAX_COVER_BYTES

MB = 1024 * 1024
MAX_BODY_BYTES = 4 * MB  # everything but uploads: forms, reader config, sync and statistics JSON


class BodyLimit:
    """Refuses bodies over the limit with a 413 when the app reads them. The rest of the body is
    received and dropped first: browsers only show an answer once they have sent everything."""

    def __init__(self, app: ASGIApp, max_upload_bytes: int) -> None:
        self.app = app
        self.max_upload_bytes = max(max_upload_bytes, MAX_COVER_BYTES) + MB  # multipart framing

    def _limit(self, path: str) -> int | None:
        if path.startswith("/webdav"):
            return None  # checks the login first, then counts what it writes
        if path == "/api/books" or path.startswith("/books/"):  # book files and covers
            return self.max_upload_bytes
        return MAX_BODY_BYTES

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self._limit(scope["path"]) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length", b"")
        too_large = length.isdigit() and int(length) > limit
        size = 0

        async def limited() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if not too_large and size <= limit:
                return message
            while message["type"] == "http.request" and message.get("more_body"):
                message = await receive()
            if message["type"] == "http.disconnect":
                return message
            raise HTTPException(413, "The upload is larger than the server allows.")

        await self.app(scope, limited, send)
