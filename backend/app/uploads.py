from __future__ import annotations

from fastapi import UploadFile

from . import config
from .errors import api_error


async def read_upload_bytes(file: UploadFile) -> bytes:
    """Read an uploaded file in bounded chunks, enforcing max_upload_mb and non-empty content."""
    max_upload_mb = config.settings.max_upload_mb
    max_bytes = max(1, max_upload_mb) * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise api_error(
                413,
                "FILE_TOO_LARGE",
                f"File exceeds maximum allowed size ({max_upload_mb} MB).",
                max_mb=max_upload_mb,
            )
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise api_error(400, "EMPTY_FILE", "Empty file.")
    return raw
