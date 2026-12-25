from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol


@dataclass(slots=True, kw_only=True)
class Image:
    name: str
    mime_type: str
    path: str
    source_revision: str
    size: int | None = None
    modified_at: datetime | None = None
    content_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    content: bytes
    content_type: str | None


class StorageError(Exception): ...


class DownloadTooLargeError(StorageError, ValueError): ...


class DestinationExistsError(StorageError, FileExistsError): ...


class StorageOperationFailedError(StorageError, RuntimeError): ...


class StorageHTTPError(StorageOperationFailedError):
    def __init__(self, *, status: int) -> None:
        self.status = status
        super().__init__(f"Media storage HTTP request failed status={status}")


class StorageTransportError(StorageOperationFailedError): ...


class UnsafeMoveError(StorageOperationFailedError): ...


class PartialMoveError(StorageOperationFailedError): ...


class MediaStorage(Protocol):
    async def get_namespace(self) -> str: ...

    def list_dir(self, path: str) -> AsyncIterator[Image]: ...

    async def get_download_url(self, path: str) -> str: ...

    async def download_file(
        self, *, path: str, max_bytes: int, timeout: timedelta, expected_revision: str | None = None
    ) -> DownloadedFile: ...

    async def create_directory(self, path: str) -> None: ...

    async def move_resource(
        self, *, source_path: str, destination_path: str, expected_revision: str | None = None
    ) -> None: ...
