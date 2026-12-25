import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from botocore.exceptions import BotoCoreError, ClientError

from cringe_pics_telebot.repositories.media_storage.models import (
    DestinationExistsError,
    DownloadedFile,
    DownloadTooLargeError,
    Image,
    PartialMoveError,
    StorageHTTPError,
    StorageOperationFailedError,
    StorageTransportError,
    UnsafeMoveError,
)

from .settings import S3Settings

# SDK type stubs are installed only with development dependencies.
if TYPE_CHECKING:
    from types_aiobotocore_s3.client import S3Client

logger = logging.getLogger(__name__)

MIME_BY_SUFFIX = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "mp4": "video/mp4",
}


def join_key(root: str, path: str) -> str:
    return "/".join(part for part in (root.strip("/"), path.strip("/")) if part)


def source_revision(metadata: dict[str, Any]) -> str:
    values = {
        name: str(metadata.get(name, ""))
        for name in (
            "VersionId",
            "ETag",
            "ContentLength",
            "LastModified",
            "ContentType",
            "ChecksumSHA256",
            "ChecksumType",
        )
    }
    values["Metadata"] = json.dumps(metadata.get("Metadata", {}), sort_keys=True, separators=(",", ":"))
    return "s3-sha256:" + hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def content_digest(metadata: dict[str, Any]) -> str | None:
    if metadata.get("ChecksumType") != "FULL_OBJECT":
        return None

    try:
        value = base64.b64decode(metadata.get("ChecksumSHA256", ""), validate=True)
    except ValueError, TypeError:
        return None

    return value.hex() if len(value) == 32 else None


@contextmanager
def translated_errors() -> Iterator[None]:
    try:
        yield
    except ClientError as error:
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500)
        raise StorageHTTPError(status=status) from None
    except BotoCoreError as error:
        raise StorageTransportError(f"S3 transport failed ({type(error).__name__})") from None


class S3Storage:
    def __init__(self, settings: S3Settings) -> None:
        self.settings = settings
        self._stack = AsyncExitStack()
        self._head_limit = asyncio.Semaphore(8)
        self._move_lock = asyncio.Lock()
        self._moves_verified = False

    async def __aenter__(self) -> S3Storage:
        try:
            self._client = cast(
                "S3Client",
                await self._stack.enter_async_context(
                    get_session().create_client(
                        "s3",
                        endpoint_url=self.settings.endpoint,
                        region_name=self.settings.region,
                        aws_access_key_id=self.settings.access_key,
                        aws_secret_access_key=self.settings.secret_key,
                        aws_session_token=self.settings.session_token,
                        config=AioConfig(
                            signature_version="s3v4",
                            connect_timeout=10,
                            read_timeout=60,
                            max_pool_connections=16,
                            retries={"max_attempts": 2, "mode": "standard"},
                            s3={"addressing_style": self.settings.addressing_style},
                            proxies={},
                        ),
                    )
                ),
            )
        except BaseException:
            await self._stack.aclose()
            raise

        return self

    async def __aexit__(self, *args: Any) -> None:
        await self._stack.aclose()

    async def get_namespace(self) -> str:
        value = json.dumps([self.settings.endpoint, self.settings.bucket, self.settings.root_prefix])
        return "s3:" + hashlib.sha256(value.encode()).hexdigest()

    def _key(self, path: str) -> str:
        key = join_key(self.settings.root_prefix, path)
        if not key:
            raise StorageOperationFailedError("S3 object path must not be empty")

        return key

    async def _head(self, key: str) -> dict[str, Any]:
        async with self._head_limit:
            try:
                return dict(
                    await self._client.head_object(Bucket=self.settings.bucket, Key=key, ChecksumMode="ENABLED")
                )
            except ClientError as error:
                if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {400, 501}:
                    raise
                # Optional checksum metadata is unavailable on some compatible endpoints.
                # Body identity is then verified by the bounded download path.
                return dict(await self._client.head_object(Bucket=self.settings.bucket, Key=key))

    async def list_dir(self, path: str) -> AsyncIterator[Image]:
        directory = join_key(self.settings.root_prefix, path)
        prefix = directory + "/" if directory else ""
        token: str | None = None
        seen_tokens: set[str] = set()

        with translated_errors():
            async with asyncio.timeout(300):
                while True:
                    parameters: dict[str, Any] = {
                        "Bucket": self.settings.bucket,
                        "Prefix": prefix,
                        "Delimiter": "/",
                        "MaxKeys": 1000,
                    }
                    if token is not None:
                        parameters["ContinuationToken"] = token

                    page = await self._client.list_objects_v2(**parameters)

                    keys = [item["Key"] for item in page.get("Contents", []) if "Key" in item]
                    keys = [
                        key
                        for key in keys
                        if key.startswith(prefix) and key != prefix and "/" not in key[len(prefix) :]
                    ]

                    # A page bounds both tasks and memory; HEAD concurrency is bounded independently.
                    tasks = [asyncio.create_task(self._head(key)) for key in keys]
                    try:
                        metadata = await asyncio.gather(*tasks)
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)

                    for key, item in zip(keys, metadata, strict=True):
                        name = key[len(prefix) :]
                        if name.startswith(".media-storage-probe-"):
                            continue

                        mime = str(item.get("ContentType") or "").split(";", 1)[0].strip().lower()
                        if mime in {"", "application/octet-stream", "binary/octet-stream"}:
                            mime = MIME_BY_SUFFIX.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream")
                        if mime not in MIME_BY_SUFFIX.values():
                            continue

                        relative = key[len(self.settings.root_prefix) + 1 :] if self.settings.root_prefix else key
                        yield Image(
                            name=name,
                            path=relative,
                            mime_type=mime,
                            source_revision=source_revision(item),
                            size=item.get("ContentLength"),
                            modified_at=item.get("LastModified"),
                            content_sha256=content_digest(item),
                        )

                    if not page.get("IsTruncated"):
                        break

                    next_token = page.get("NextContinuationToken")
                    if not next_token or next_token in seen_tokens:
                        raise StorageOperationFailedError("S3 listing returned an invalid continuation token")

                    seen_tokens.add(next_token)
                    token = next_token

    async def get_download_url(self, path: str) -> str:
        key = self._key(path)

        with translated_errors():
            metadata = await self._head(key)

            parameters = {"Bucket": self.settings.bucket, "Key": key}
            if version := metadata.get("VersionId"):
                parameters["VersionId"] = version

            return await self._client.generate_presigned_url(
                "get_object",
                Params=parameters,
                ExpiresIn=self.settings.url_ttl,
            )

    async def download_file(
        self,
        *,
        path: str,
        max_bytes: int,
        timeout: timedelta,
        expected_revision: str | None = None,
    ) -> DownloadedFile:
        if max_bytes <= 0 or timeout.total_seconds() <= 0:
            raise ValueError("Storage download byte/time limits must be positive")

        key = self._key(path)

        with translated_errors():
            async with asyncio.timeout(timeout.total_seconds()):
                metadata = await self._head(key)
                revision = source_revision(metadata)
                if expected_revision is not None and revision != expected_revision:
                    raise StorageOperationFailedError("S3 source changed before download")
                if metadata.get("ContentLength", 0) > max_bytes:
                    raise DownloadTooLargeError("S3 download exceeds byte limit")

                parameters: dict[str, Any] = {"Bucket": self.settings.bucket, "Key": key, "IfMatch": metadata["ETag"]}
                if version := metadata.get("VersionId"):
                    parameters["VersionId"] = version

                response = await self._client.get_object(**parameters)
                content = bytearray()
                async with response["Body"] as body:
                    async for chunk in body.iter_chunks(64 * 1024):
                        if len(content) + len(chunk) > max_bytes:
                            raise DownloadTooLargeError("S3 streaming download exceeds byte limit")
                        content.extend(chunk)

                if expected_revision is not None and source_revision(await self._head(key)) != revision:
                    raise StorageOperationFailedError("S3 source changed during download")

                return DownloadedFile(content=bytes(content), content_type=response.get("ContentType"))

    async def create_directory(self, path: str) -> None:
        # S3 prefixes are virtual: do not create marker objects.
        self._key(path)

    async def move_resource(
        self, *, source_path: str, destination_path: str, expected_revision: str | None = None
    ) -> None:
        source, destination = self._key(source_path), self._key(destination_path)
        if source == destination:
            raise UnsafeMoveError("Source and quarantine destination must differ")

        with translated_errors():
            async with asyncio.timeout(120):
                await self._verify_moves()

                original = await self._head(source)
                if expected_revision is not None and source_revision(original) != expected_revision:
                    raise UnsafeMoveError("S3 source revision changed after duplicate analysis")

                version = original.get("VersionId")
                if not version or version == "null":
                    raise UnsafeMoveError("Safe S3 quarantine requires an immutable source VersionId")

                identity = hashlib.sha256(json.dumps([source, version, original["ETag"]]).encode()).hexdigest()
                provenance = {"media-storage-source": identity}

                existing = await self._optional_head(destination)
                if existing is not None and existing.get("Metadata", {}).get("media-storage-source") != identity:
                    raise DestinationExistsError("S3 quarantine destination exists")

                if existing is None:
                    try:
                        copied = await self._client.copy_object(
                            Bucket=self.settings.bucket,
                            Key=destination,
                            CopySource={"Bucket": self.settings.bucket, "Key": source, "VersionId": version},
                            CopySourceIfMatch=original["ETag"],
                            IfNoneMatch="*",
                            Metadata={**original.get("Metadata", {}), **provenance},
                            MetadataDirective="REPLACE",
                            ContentType=original.get("ContentType", "application/octet-stream"),
                        )
                    except ClientError as error:
                        if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in {409, 412}:
                            raise DestinationExistsError("S3 quarantine copy precondition failed") from None
                        raise

                    copied_version = copied.get("VersionId")
                    if not copied_version or copied_version == "null":
                        raise PartialMoveError("S3 copy returned no immutable destination version; source retained")
                    existing = dict(
                        await self._client.head_object(
                            Bucket=self.settings.bucket,
                            Key=destination,
                            VersionId=copied_version,
                        )
                    )

                if not existing.get("VersionId") or existing["VersionId"] == "null":
                    raise PartialMoveError("S3 quarantine destination has no immutable version; source retained")
                if (
                    existing.get("ETag") != original["ETag"]
                    or existing.get("ContentLength") != original.get("ContentLength")
                    or existing.get("Metadata", {}).get("media-storage-source") != identity
                ):
                    raise PartialMoveError("S3 quarantine copy could not be verified; source retained")

                try:
                    await self._client.delete_object(Bucket=self.settings.bucket, Key=source, VersionId=version)
                except ClientError:
                    raise PartialMoveError("S3 quarantine copy exists but source deletion failed") from None

                # Deleting one version must never hide a concurrent replacement or delete older versions.
                if await self._optional_head(source) is not None:
                    raise PartialMoveError("S3 copied revision removed; another source version remains")

    async def _optional_head(self, key: str) -> dict[str, Any] | None:
        try:
            return await self._head(key)
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return None
            raise

    async def _verify_moves(self) -> None:
        async with self._move_lock:
            if self._moves_verified:
                return

            status = await self._client.get_bucket_versioning(Bucket=self.settings.bucket)
            if status.get("Status") != "Enabled":
                raise UnsafeMoveError("Safe S3 quarantine requires bucket versioning")

            prefix = self._key(f".media-storage-probe-{uuid4().hex}/")
            source, target = prefix + "/source", prefix + "/destination"

            try:
                first = await self._client.put_object(Bucket=self.settings.bucket, Key=source, Body=b"first")
                occupied = await self._client.put_object(Bucket=self.settings.bucket, Key=target, Body=b"occupied")

                first_version = first.get("VersionId")
                if not first_version or first_version == "null" or not occupied.get("VersionId"):
                    raise UnsafeMoveError("S3 endpoint does not provide immutable versions")

                try:
                    await self._client.copy_object(
                        Bucket=self.settings.bucket,
                        Key=target,
                        CopySource={"Bucket": self.settings.bucket, "Key": source, "VersionId": first_version},
                        CopySourceIfMatch=first["ETag"],
                        IfNoneMatch="*",
                    )
                except ClientError as error:
                    if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {409, 412}:
                        raise
                else:
                    raise UnsafeMoveError("S3 endpoint ignores destination copy preconditions")

                try:
                    await self._client.copy_object(
                        Bucket=self.settings.bucket,
                        Key=prefix + "/missing",
                        CopySource={"Bucket": self.settings.bucket, "Key": source, "VersionId": first_version},
                        CopySourceIfMatch='"incorrect-validator"',
                        IfNoneMatch="*",
                    )
                except ClientError as error:
                    if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {409, 412}:
                        raise
                else:
                    raise UnsafeMoveError("S3 endpoint ignores source copy preconditions")

                second = await self._client.put_object(Bucket=self.settings.bucket, Key=source, Body=b"second")
                await self._client.delete_object(Bucket=self.settings.bucket, Key=source, VersionId=first_version)
                current = await self._head(source)
                if current.get("VersionId") != second.get("VersionId") or current.get("ETag") != second.get("ETag"):
                    raise UnsafeMoveError("S3 endpoint does not safely delete a specific version")

                self._moves_verified = True
            except ClientError:
                raise UnsafeMoveError("S3 endpoint cannot verify safe quarantine operations") from None
            finally:
                # Only the random probe namespace is eligible for cleanup.
                try:
                    versions = await self._client.list_object_versions(Bucket=self.settings.bucket, Prefix=prefix + "/")
                    for item in [*versions.get("Versions", []), *versions.get("DeleteMarkers", [])]:
                        if "Key" in item and "VersionId" in item:
                            await self._client.delete_object(
                                Bucket=self.settings.bucket,
                                Key=item["Key"],
                                VersionId=item["VersionId"],
                            )
                except (ClientError, BotoCoreError) as error:
                    logger.warning("S3 probe cleanup failed error_type=%s", type(error).__name__)
