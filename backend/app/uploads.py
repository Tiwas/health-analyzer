from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from . import config
from .errors import api_error
from .services.parsers import parse_activity_file

_PARSE_SEMAPHORE = asyncio.Semaphore(2)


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


async def parse_activity_file_async(raw: bytes, filename: str) -> dict[str, Any]:
    """Parse an activity file in a threadpool with bounded concurrency."""
    async with _PARSE_SEMAPHORE:
        return await run_in_threadpool(parse_activity_file, raw, filename)


def _read_and_parse_path(path: Path) -> dict[str, Any]:
    return parse_activity_file(path.read_bytes(), path.name)


async def parse_activity_path_async(path: Path) -> dict[str, Any]:
    """Read and parse an activity file from disk in a threadpool with bounded concurrency."""
    async with _PARSE_SEMAPHORE:
        return await run_in_threadpool(_read_and_parse_path, path)
