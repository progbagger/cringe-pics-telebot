import asyncio
import logging
from collections.abc import AsyncIterator, Iterable
from datetime import timedelta

from .connection import get_connection
from .models import DownloadedFile, Image

logger = logging.getLogger(__name__)
MAX_URL_CONCURRENCY = 8


async def get_namespace() -> str:
    async with get_connection() as client:
        return await client.get_namespace()


async def list_dir(path: str) -> AsyncIterator[Image]:
    async with get_connection() as client:
        async for image in client.list_dir(path):
            yield image


async def get_download_urls(paths: Iterable[str]) -> list[str | None]:
    paths = list(paths)
    if not paths:
        return []

    semaphore = asyncio.Semaphore(MAX_URL_CONCURRENCY)
    async with get_connection() as client:

        async def get_url(path: str) -> str | None:
            async with semaphore:
                try:
                    return await client.get_download_url(path)
                except Exception as error:
                    logger.warning("Media download URL lookup failed error_type=%s", type(error).__name__)
                    return None

        tasks = [asyncio.create_task(get_url(path)) for path in paths]
        try:
            return await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def download_file(
    *, path: str, max_bytes: int, timeout: timedelta, expected_revision: str | None = None
) -> DownloadedFile:
    async with get_connection() as client:
        if expected_revision is not None:
            return await client.download_file(
                path=path, max_bytes=max_bytes, timeout=timeout, expected_revision=expected_revision
            )
        return await client.download_file(path=path, max_bytes=max_bytes, timeout=timeout)


async def create_directory(path: str) -> None:
    async with get_connection() as client:
        await client.create_directory(path)


async def move_resource(*, source_path: str, destination_path: str, expected_revision: str | None = None) -> None:
    async with get_connection() as client:
        await client.move_resource(
            source_path=source_path, destination_path=destination_path, expected_revision=expected_revision
        )
