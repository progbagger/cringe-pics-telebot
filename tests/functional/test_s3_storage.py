import asyncio
import base64
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import aiohttp
import asyncpg
import pytest
import pytest_asyncio
from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from hamcrest import assert_that, equal_to, has_entries, has_length

from tests.functional.conftest import (
    DependencyPorts,
    FakeStatsDServer,
    FakeTelegramServer,
    FunctionalSubscriptionType,
    _bot_env,
    _create_postgres_connection,
    _get_unused_tcp_port,
    _http_ready,
    _postgres_ready,
    _redis_ready,
    _run_checked,
    _terminate_process,
    _wait_until_ready,
)
from tests.functional.enrichment_support import FakeOllamaServer

HERE = Path(__file__).parent
ROOT = HERE.parents[1]


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def s3_stack() -> AsyncIterator[tuple[DependencyPorts, str]]:
    # A separate deployment keeps the session-wide Yandex bot from accessing this catalog.
    ports = DependencyPorts(postgres=_get_unused_tcp_port(), redis=_get_unused_tcp_port())
    port = _get_unused_tcp_port()
    project = f"storage-tests-{os.getpid()}"
    command = ("docker", "compose", "-p", project, "-f", str(HERE / "compose.s3-tests.yml"))
    env = dict(os.environ) | {
        "FUNCTIONAL_S3_PORT": str(port),
        "FUNCTIONAL_POSTGRES_PORT": str(ports.postgres),
        "FUNCTIONAL_REDIS_PORT": str(ports.redis),
    }
    try:
        await _run_checked(*command, "up", "-d", env=env)
        await _wait_until_ready(lambda: _postgres_ready(ports), "S3 PostgreSQL", timeout=60)
        await _wait_until_ready(lambda: _redis_ready(ports), "S3 Redis", timeout=60)
        await _run_checked(
            "uv",
            "run",
            "--isolated",
            "--no-dev",
            "--group",
            "migration",
            "alembic",
            "upgrade",
            "head",
            env=_bot_env(ports),
        )
        endpoint = f"http://127.0.0.1:{port}"
        await _wait_until_ready(lambda: _http_ready(f"{endpoint}/health"), "RustFS", timeout=60)
        yield ports, endpoint
    finally:
        await _run_checked(*command, "down", "-v", env=env)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def docker_compose(s3_stack: tuple[DependencyPorts, str]) -> DependencyPorts:
    return s3_stack[0]


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def real_s3_endpoint(s3_stack: tuple[DependencyPorts, str]) -> str:
    return s3_stack[1]


@pytest.fixture
async def s3_objects(real_s3_endpoint: str) -> AsyncIterator[tuple[Any, str]]:
    async with get_session().create_client(
        "s3",
        endpoint_url=real_s3_endpoint,
        region_name="us-east-1",
        aws_access_key_id="functional-access",
        aws_secret_access_key="functional-secret",
        config=AioConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
    ) as client:
        bucket = f"functional-{uuid4().hex}"
        await client.create_bucket(Bucket=bucket)
        yield client, bucket


@pytest.fixture
async def s3_database(docker_compose: DependencyPorts) -> AsyncIterator[asyncpg.Connection]:
    connection = await _create_postgres_connection(docker_compose)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture
def start_s3_bot(
    docker_compose: DependencyPorts,
    real_s3_endpoint: str,
    s3_database: asyncpg.Connection,
    fake_statsd_server: FakeStatsDServer,
) -> Callable[..., AbstractAsyncContextManager[FakeTelegramServer]]:
    @asynccontextmanager
    async def start(
        bucket: str,
        *,
        logs: list[str] | None = None,
        endpoint: str | None = None,
        clock_port: int | None = None,
        overrides: dict[str, str] | None = None,
        processes: list[asyncio.subprocess.Process] | None = None,
    ) -> AsyncIterator[FakeTelegramServer]:
        previous_namespace = await s3_database.fetchval("SELECT source_namespace FROM media_storage_state")
        port = _get_unused_tcp_port()
        fake = await asyncio.create_subprocess_exec(
            sys.executable,
            str(HERE / "fake_telegram.py"),
            "--port",
            str(port),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        telegram = FakeTelegramServer(f"http://127.0.0.1:{port}", fake)
        bot: asyncio.subprocess.Process | None = None
        reader: asyncio.Task[None] | None = None
        try:
            await _wait_until_ready(lambda: _http_ready(f"{telegram.base_url}/healthz"), "S3 Telegram")
            env = _bot_env(docker_compose) | {
                "MEDIA_STORAGE_PROVIDER": "s3",
                "S3_ENDPOINT_URL": endpoint or real_s3_endpoint,
                "S3_BUCKET": bucket,
                "S3_ACCESS_KEY_ID": "functional-access",
                "S3_SECRET_ACCESS_KEY": "functional-secret",
                "S3_ROOT_PREFIX": "/root/",
                "TELEGRAM_API_BASE_URL": telegram.base_url,
                "STATSD_HOST": fake_statsd_server.udp_host,
                "STATSD_PORT": str(fake_statsd_server.udp_port),
                "STATSD_PREFIX": "functional-s3",
            }
            env.update(overrides or {})
            env.pop("YANDEX_DISK_TOKEN", None)
            env.pop("YANDEX_DISK_API_BASE_URL", None)
            command = [str(Path(sys.executable).with_name("bot"))]
            if clock_port is not None:
                command = [
                    sys.executable,
                    str(HERE / "main_keyboard_clock_runner.py"),
                    "--port",
                    str(clock_port),
                    "--wall-now",
                    "2030-09-18T00:00:00+00:00",
                ]
            bot = await asyncio.create_subprocess_exec(
                *command,
                env=env,
                cwd=ROOT,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            if processes is not None:
                processes.append(bot)

            async def drain() -> None:
                assert bot is not None and bot.stdout is not None
                async for line in bot.stdout:
                    if logs is not None:
                        logs.append(line.decode(errors="replace"))

            reader = asyncio.create_task(drain())
            await telegram.wait_for_request("getMe", timeout=30)
            yield telegram
        finally:
            if bot is not None:
                await _terminate_process(bot)
            if reader is not None:
                await reader
            await _terminate_process(fake)
            await s3_database.execute("UPDATE media_storage_state SET source_namespace=$1", previous_namespace)

    return start


@pytest.mark.parametrize("reject_url", [False, True], ids=["url", "upload-fallback"])
async def test_s3_private_media_sync_presigned_download_and_cached_delivery(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    set_functional_administrator: Callable[..., Awaitable[None]],
    reject_url: bool,
) -> None:
    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "/storage/"),))
    await set_functional_administrator(user_id=42)
    content = b"GIF89a functional object bytes"
    name = "Картинка + 100%.gif"
    key = f"root/storage/{name}"
    await client.put_object(Bucket=bucket, Key=key, Body=content, ContentType="application/octet-stream")
    await client.put_object(
        Bucket=bucket, Key="root/storage/subdir/hidden.gif", Body=b"nested", ContentType="image/gif"
    )
    await client.put_object(Bucket=bucket, Key="root/storage-old/hidden.gif", Body=b"sibling", ContentType="image/gif")
    await client.put_object(
        Bucket=bucket, Key="root/storage/unsupported.svg", Body=b"<svg/>", ContentType="image/svg+xml"
    )
    async with start_s3_bot(bucket) as telegram:

        async def synced() -> None:
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 1

        await _wait_until_ready(synced, "S3 catalog")
        row = await s3_database.fetchrow("SELECT * FROM category_media")
        assert row is not None
        assert_that(dict(row), has_entries(source_path=f"storage/{name}", content_sha256=sha256(content).hexdigest()))
        await telegram.push_inline_query(query="storage")
        answer = await telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"], has_length(1))
        url = (
            answer["payload"]["results"][0]["mpeg4_url"]
            if "mpeg4_url" in answer["payload"]["results"][0]
            else answer["payload"]["results"][0]["gif_url"]
        )
        async with aiohttp.ClientSession() as http:
            async with http.get(url) as response:
                assert response.status == 200
                assert_that(await response.read(), equal_to(content))
            parsed = urlsplit(url)
            query = parse_qs(parsed.query)
            signature = query["X-Amz-Signature"][0]
            query["X-Amz-Signature"] = [("0" if signature[0] != "0" else "1") + signature[1:]]
            invalid_url = urlunsplit(parsed._replace(query=urlencode(query, doseq=True)))
            async with http.get(invalid_url) as response:
                status = response.status
                assert status == 403

        # arrange
        if reject_url:
            async with (
                aiohttp.ClientSession() as http,
                http.post(
                    f"{telegram.base_url}/test/media-errors",
                    json={
                        "responses": [{"error_code": 400, "description": "Bad Request: failed to get HTTP URL content"}]
                    },
                ) as response,
            ):
                response.raise_for_status()

        # act
        await telegram.push_message(text="/storage")

        # assert
        await telegram.wait_for_request("editMessageMedia")

        async def materialized() -> None:
            assert await s3_database.fetchval("SELECT telegram_file_id FROM category_media") is not None

        await _wait_until_ready(materialized, "S3 materialization")
        edits = await telegram.requests(method="editMessageMedia")
        assert_that(edits, has_length(2 if reject_url else 1))
        if reject_url:
            payload = edits[1]["payload"]
            attachment = payload["media"]["media"]
            assert attachment.startswith("attach://")
            assert_that(
                payload[attachment.removeprefix("attach://")],
                has_entries(filename=name, content=base64.b64encode(content).decode("ascii")),
            )
        file_id = await s3_database.fetchval("SELECT telegram_file_id FROM category_media")
        await client.delete_object(Bucket=bucket, Key=key)
        await telegram.reset()
        await telegram.push_message(text="/storage")
        result = await telegram.wait_for_request("editMessageMedia")
        assert result["payload"]["media"]["media"] == file_id
        await client.put_object(Bucket=bucket, Key=key, Body=b"GIF89a replacement", ContentType="image/gif")
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=701)
        await telegram.wait_for_request(
            "editMessageText", predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", "")
        )
        changed = await s3_database.fetchrow("SELECT * FROM category_media")
        assert changed is not None
        assert changed["source_revision"] != row["source_revision"]
        assert changed["telegram_file_id"] is None
        await client.delete_object(Bucket=bucket, Key=key)
        await telegram.reset()
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=702)
        await telegram.wait_for_request(
            "editMessageText", predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", "")
        )
        assert await s3_database.fetchval("SELECT is_active FROM category_media") is False
        await client.put_object(Bucket=bucket, Key=key, Body=content, ContentType="application/octet-stream")
        await telegram.reset()
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=703)
        await telegram.wait_for_request(
            "editMessageText", predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", "")
        )
        assert await s3_database.fetchval("SELECT telegram_file_id FROM category_media") == file_id


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("Фото.heic", "image/heic"),
        ("Фото.HEIC", "application/octet-stream"),
        ("Фото.heic", None),
    ],
    ids=["explicit-mime", "generic-mime", "default-mime"],
)
async def test_s3_sync_keeps_heic_as_an_active_photo_and_links_original(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    name: str,
    content_type: str | None,
) -> None:
    # arrange
    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    content = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    parameters = {"ContentType": content_type} if content_type is not None else {}
    await client.put_object(Bucket=bucket, Key=f"root/storage/{name}", Body=content, **parameters)

    logs: list[str] = []

    async def synced() -> None:
        assert any("Finished media catalog sync" in line for line in logs)

    # act
    async with start_s3_bot(bucket, logs=logs) as telegram:
        await _wait_until_ready(synced, "HEIC catalog sync")
        await telegram.push_message(text="/storage")
        delivery = await telegram.wait_for_request("editMessageMedia")

        # assert
        row = await s3_database.fetchrow(
            "SELECT source_path, mime_type, telegram_media_type, is_active FROM category_media"
        )
        assert row is not None
        assert_that(
            dict(row),
            has_entries(
                source_path=f"storage/{name}",
                mime_type="image/heic",
                telegram_media_type="photo",
                is_active=True,
            ),
        )
        media = delivery["payload"]["media"]
        assert media["type"] == "photo"
        async with aiohttp.ClientSession() as http, http.get(media["media"]) as response:
            assert response.status == 200
            assert_that(await response.read(), equal_to(content))


async def test_versioned_s3_quarantine_either_moves_safely_or_reports_unsupported_conditions(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    record_property: Callable[[str, Any], None],
) -> None:
    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    for name in ("first.gif", "second.gif"):
        await client.put_object(
            Bucket=bucket, Key=f"root/storage/{name}", Body=b"GIF89a duplicate bytes", ContentType="image/gif"
        )
    logs: list[str] = []
    async with start_s3_bot(bucket, logs=logs):

        async def completed() -> None:
            assert any("Finished media catalog sync" in line for line in logs)

        await _wait_until_ready(completed, "S3 deduplication completion")
        objects = await client.list_objects_v2(Bucket=bucket, Prefix="root/storage/")
        keys = [item["Key"] for item in objects.get("Contents", [])]
        assert len(keys) == 2
        active = [key for key in keys if "/storage/" in key and key.count("/") == 2]
        record_property("rustfs_safe_quarantine", len(active) == 1)
        if len(active) == 1:
            assert len([key for key in keys if "-duplicates/" in key]) == 1
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 1
        else:
            assert len(active) == 2
            assert any("UnsafeMoveError" in line for line in logs)
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 2


async def test_manual_yandex_to_s3_copy_reuses_existing_telegram_id_by_content(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    fake_statsd_server: FakeStatsDServer,
) -> None:
    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    content = b"GIF89a original copied manually"
    digest = sha256(content).hexdigest()
    media_id = await s3_database.fetchval(
        """
        INSERT INTO category_media(subscription_type_id, source_namespace, source_path, source_revision, content_sha256,
            name, mime_type, telegram_media_type, telegram_file_id, telegram_file_unique_id,
            materialized_at, last_seen_at)
        VALUES (1, 'yandex:legacy', 'storage/old.gif', $1, $2, 'old.gif', 'image/gif', 'animation',
            'existing-telegram-id', 'existing-unique', now(), now()) RETURNING id
    """,
        f"sha256:{digest}",
        digest,
    )
    await s3_database.execute(
        """
        INSERT INTO media_content_cache(content_sha256, telegram_media_type, telegram_file_id,
            telegram_file_unique_id, materialized_at, origin_media_id)
        VALUES ($1, 'animation', 'existing-telegram-id', 'existing-unique', now(), $2)
    """,
        digest,
        media_id,
    )
    await client.put_object(Bucket=bucket, Key="root/storage/new.gif", Body=content, ContentType="image/gif")
    async with start_s3_bot(bucket) as telegram:

        async def ready() -> None:
            assert (
                await s3_database.fetchval(
                    "SELECT telegram_file_id FROM category_media WHERE source_path='storage/new.gif'"
                )
                == "existing-telegram-id"
            )

        await _wait_until_ready(ready, "cross-provider content mapping")
        await fake_statsd_server.reset()
        await telegram.push_inline_query(query="storage")
        answer = await telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"], has_length(1))
        assert_that(answer["payload"]["results"][0], has_entries(gif_file_id="existing-telegram-id"))
        await fake_statsd_server.wait_for_metric("functional-s3.inline.dependencies.s3.calls")
        metrics = await fake_statsd_server.metrics()
        calls = {
            item["name"].rsplit("dependencies.", 1)[-1]: item["value"]
            for item in metrics
            if "dependencies." in item["name"]
        }
        assert_that(calls, has_entries({"s3.calls": 0, "yandex.calls": 0, "storage.calls": 0}))


async def test_partial_s3_quarantine_retries_delete_without_overwriting_its_copy(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
    set_functional_administrator: Callable[..., Awaitable[None]],
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await set_functional_administrator(user_id=42)
    await client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    for name in ("first.gif", "second.gif"):
        await client.put_object(
            Bucket=bucket, Key=f"root/storage/{name}", Body=b"GIF89a identical", ContentType="image/gif"
        )
    logs: list[str] = []
    async with (
        s3_fault_proxy(real_s3_endpoint, enforce_copy_conditions=True, fail_deletes=3) as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, logs=logs) as telegram,
    ):

        async def failed() -> None:
            assert any("PartialMoveError" in line for line in logs)
            assert any("Finished media catalog sync" in line for line in logs)

        await _wait_until_ready(failed, "partial S3 quarantine")
        before = await client.list_objects_v2(Bucket=bucket, Prefix="root/storage/")
        assert len(before.get("Contents", [])) == 3
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=501)
        await telegram.wait_for_request(
            "editMessageText",
            predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", ""),
        )
        objects = await client.list_objects_v2(Bucket=bucket, Prefix="root/storage/")
        assert len(objects.get("Contents", [])) == 2
        assert await s3_database.fetchval("SELECT count(*) FROM category_media WHERE is_active") == 1
        copies = [path for method, path in proxy.operations if method == "COPIED" and "-duplicates/" in path]
        assert len(copies) == 1


async def test_s3_scheduled_delivery_uses_url_then_cached_id_without_original(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    create_functional_user: Callable[..., Awaitable[None]],
    create_user_subscription: Callable[..., Awaitable[None]],
) -> None:
    from datetime import time

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", time(10), "storage"),))
    await create_functional_user(user_id=42)
    await create_user_subscription(user_id=42, subscription_type_id=1, timezone_offset_minutes=420)
    await client.put_object(
        Bucket=bucket, Key="root/storage/one.gif", Body=b"GIF89a scheduled", ContentType="image/gif"
    )
    port = _get_unused_tcp_port()
    async with start_s3_bot(bucket, clock_port=port) as telegram:

        async def synced() -> None:
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 1

        await _wait_until_ready(synced, "scheduled S3 catalog")
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{port}/advance", json={"wall_now": "2030-09-19T03:00:00+00:00"}
            ) as response:
                response.raise_for_status()
            sent = await telegram.wait_for_request("sendAnimation")
            assert "X-Amz-Signature=" in sent["payload"]["animation"]

            async def ready() -> None:
                assert await s3_database.fetchval("SELECT telegram_file_id FROM category_media") is not None

            await _wait_until_ready(ready, "scheduled S3 materialization")
            file_id = await s3_database.fetchval("SELECT telegram_file_id FROM category_media")
            await client.delete_object(Bucket=bucket, Key="root/storage/one.gif")
            await telegram.reset()
            async with session.post(
                f"http://127.0.0.1:{port}/advance", json={"wall_now": "2030-09-20T03:00:00+00:00"}
            ) as response:
                response.raise_for_status()
            sent = await telegram.wait_for_request("sendAnimation")
            assert sent["payload"]["animation"] == file_id


async def test_quarantine_does_not_delete_concurrent_source_version_with_same_etag(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    content = b"GIF89a same bytes different version"
    for name in ("first.gif", "second.gif"):
        await client.put_object(Bucket=bucket, Key=f"root/storage/{name}", Body=content, ContentType="image/gif")
    logs: list[str] = []
    async with (
        s3_fault_proxy(real_s3_endpoint, enforce_copy_conditions=True, block_delete=True) as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, logs=logs),
    ):
        await asyncio.wait_for(proxy.delete_started.wait(), timeout=30)
        source = next(
            path
            for method, path in reversed(proxy.operations)
            if method == "DELETE" and ".media-storage-probe-" not in path
        )
        key = source.removeprefix(f"/{bucket}/")
        original = await client.head_object(Bucket=bucket, Key=key)
        replacement = await client.put_object(Bucket=bucket, Key=key, Body=content, ContentType="image/gif")
        assert replacement["ETag"] == original["ETag"]
        assert replacement["VersionId"] != original["VersionId"]
        proxy.delete_release.set()

        async def completed() -> None:
            assert any("PartialMoveError" in line for line in logs)
            assert any("Finished media catalog sync" in line for line in logs)

        await _wait_until_ready(completed, "same-ETag concurrent replacement preserved")
        current = await client.head_object(Bucket=bucket, Key=key)
        assert current["VersionId"] == replacement["VersionId"]


async def test_s3_paginated_snapshot_failure_preserves_catalog_until_complete_retry(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
    set_functional_administrator: Callable[..., Awaitable[None]],
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await set_functional_administrator(user_id=42)
    await client.put_object(
        Bucket=bucket, Key="root/storage/first.gif", Body=b"GIF89a page one", ContentType="image/gif"
    )
    async with s3_fault_proxy(real_s3_endpoint) as proxy, start_s3_bot(bucket, endpoint=proxy.endpoint) as telegram:

        async def synced() -> None:
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 1

        await _wait_until_ready(synced, "initial S3 snapshot")
        await s3_database.execute("""
            INSERT INTO category_media(subscription_type_id, source_path, source_revision, name, mime_type,
                telegram_media_type, last_seen_at) VALUES (1, 'storage/ghost.gif', 'old', 'ghost.gif', 'image/gif',
                'animation', now())
        """)
        original = [dict(row) for row in await s3_database.fetch("SELECT * FROM category_media ORDER BY id")]
        limit = asyncio.Semaphore(16)

        async def add(index: int) -> None:
            async with limit:
                await client.put_object(Bucket=bucket, Key=f"root/storage/ignored-{index:04}.bin", Body=b"x")

        await asyncio.gather(*(add(index) for index in range(1001)))
        proxy.fail_listing_pages = True
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=601)
        await telegram.wait_for_request(
            "editMessageText",
            timeout=60,
            predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", ""),
        )
        assert_that(
            [dict(row) for row in await s3_database.fetch("SELECT * FROM category_media ORDER BY id")],
            equal_to(original),
        )
        proxy.fail_listing_pages = False
        await telegram.reset()
        await telegram.push_callback_query(data="admin_panel:synchronize_media", message_id=602)
        await telegram.wait_for_request(
            "editMessageText",
            timeout=60,
            predicate=lambda item: "Синхронизация медиа завершена" in item["payload"].get("text", ""),
        )
        assert await s3_database.fetchval("SELECT is_active FROM category_media WHERE name='ghost.gif'") is False
        assert await s3_database.fetchval("SELECT count(*) FROM category_media WHERE is_active") == 1


async def test_s3_source_download_enriches_aliases_and_admin_can_preview_media(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    fake_ollama_server: FakeOllamaServer,
    set_functional_administrator: Callable[..., Awaitable[None]],
) -> None:
    from io import BytesIO

    from PIL import Image

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await set_functional_administrator(user_id=42)
    await fake_ollama_server.reset()
    image = BytesIO()
    Image.new("RGB", (16, 16), color="red").save(image, format="PNG")
    await client.put_object(Bucket=bucket, Key="root/storage/photo.png", Body=image.getvalue(), ContentType="image/png")
    overrides = {
        "MEDIA_ALIAS_ENRICHMENT_ENABLED": "true",
        "OLLAMA_BASE_URL": fake_ollama_server.base_url,
        "OLLAMA_MODEL": "functional-vision",
        "MEDIA_ALIAS_LLM_PROMPT": "Describe the image",
        "MEDIA_ALIAS_ENRICHMENT_POLL_INTERVAL_SECONDS": "0.1",
    }
    async with start_s3_bot(bucket, overrides=overrides) as telegram:

        async def enriched() -> None:
            assert await s3_database.fetchval("SELECT count(*) FROM media_search_aliases") == 2

        await _wait_until_ready(enriched, "S3 alias enrichment")
        assert await s3_database.fetchval("SELECT status::text FROM media_alias_enrichment_jobs") == "succeeded"
        assert await s3_database.fetchval(
            "SELECT source_namespace FROM media_alias_enrichment_jobs"
        ) == await s3_database.fetchval("SELECT source_namespace FROM media_storage_state")
        await telegram.push_message(text="/admin")
        root = await telegram.wait_for_request(
            "sendMessage", predicate=lambda item: "Управление категориями" in str(item["payload"])
        )
        message_id = root["response"]["result"]["message_id"]
        payload = root["payload"]
        for label in ("Управление категориями", "✅ /storage — активна", "Медиа и алиасы"):
            button = next(
                button
                for row in payload["reply_markup"]["inline_keyboard"]
                for button in row
                if button["text"] == label
            )
            before = len(await telegram.requests(method="editMessageText"))
            await telegram.push_callback_query(data=button["callback_data"], message_id=message_id)
            await telegram.wait_for_requests("editMessageText", count=before + 1)
            payload = (await telegram.requests(method="editMessageText"))[-1]["payload"]
        photos = [block["photo"]["media"] for block in payload["rich_message"]["blocks"] if block["type"] == "photo"]
        assert len(photos) == 1
        assert "X-Amz-Signature=" in photos[0]


async def test_s3_download_without_content_length_stops_at_enrichment_byte_limit(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
    fake_ollama_server: FakeOllamaServer,
) -> None:
    from io import BytesIO

    from PIL import Image

    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await fake_ollama_server.reset()
    image = BytesIO()
    Image.new("RGB", (16, 16), color="red").save(image, format="PNG")
    await client.put_object(Bucket=bucket, Key="root/storage/photo.png", Body=image.getvalue(), ContentType="image/png")
    overrides = {
        "MEDIA_ALIAS_ENRICHMENT_ENABLED": "true",
        "OLLAMA_BASE_URL": fake_ollama_server.base_url,
        "OLLAMA_MODEL": "functional-vision",
        "MEDIA_ALIAS_LLM_PROMPT": "Describe the image",
        "MEDIA_ALIAS_LLM_PROMPT_FILE": "",
        "MEDIA_ALIAS_ENRICHMENT_POLL_INTERVAL_SECONDS": "0.1",
        "MEDIA_ALIAS_ENRICHMENT_MAX_SOURCE_BYTES": "20",
    }
    async with (
        s3_fault_proxy(real_s3_endpoint, stream_without_length=True) as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, overrides=overrides),
    ):

        async def failed() -> None:
            assert (
                await s3_database.fetchval("SELECT result_class FROM media_alias_enrichment_jobs") == "source_too_large"
            )

        await _wait_until_ready(failed, "bounded chunked S3 download")
        assert await s3_database.fetchval("SELECT status::text FROM media_alias_enrichment_jobs") == "failed"
        assert len(await fake_ollama_server.requests()) == 0


async def test_cancelled_s3_copy_without_confirmation_never_deletes_source(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    for name in ("first.gif", "second.gif"):
        await client.put_object(Bucket=bucket, Key=f"root/storage/{name}", Body=b"GIF89a same", ContentType="image/gif")
    processes: list[asyncio.subprocess.Process] = []
    async with (
        s3_fault_proxy(real_s3_endpoint, enforce_copy_conditions=True, block_copy_response=True) as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, processes=processes),
    ):
        await asyncio.wait_for(proxy.copy_started.wait(), timeout=30)
        processes[0].terminate()
        await asyncio.wait_for(processes[0].wait(), timeout=10)
        proxy.copy_release.set()
        assert not any(method == "DELETE" and ".media-storage-probe-" not in path for method, path in proxy.operations)
        for name in ("first.gif", "second.gif"):
            metadata = await client.head_object(Bucket=bucket, Key=f"root/storage/{name}")
            assert metadata["ContentLength"] == len(b"GIF89a same")


async def test_s3_inline_batch_keeps_other_results_when_one_object_disappears(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    fake_statsd_server: FakeStatsDServer,
) -> None:
    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    for name in ("good.gif", "gone.gif"):
        await client.put_object(
            Bucket=bucket, Key=f"root/storage/{name}", Body=f"GIF89a {name}".encode(), ContentType="image/gif"
        )
    async with start_s3_bot(bucket) as telegram:

        async def synced() -> None:
            assert await s3_database.fetchval("SELECT count(*) FROM category_media") == 2

        await _wait_until_ready(synced, "two S3 objects")
        await client.delete_object(Bucket=bucket, Key="root/storage/gone.gif")
        await fake_statsd_server.reset()
        await telegram.push_inline_query(query="storage")
        answer = await telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"], has_length(1))
        await fake_statsd_server.wait_for_metric("functional-s3.inline.dependencies.s3.calls")
        metrics = await fake_statsd_server.metrics()
        counts = {
            item["name"].rsplit("dependencies.", 1)[-1]: item["value"]
            for item in metrics
            if "dependencies." in item["name"]
        }
        assert_that(counts, has_entries({"s3.calls": 2, "yandex.calls": 0, "storage.calls": 2}))
        assert await s3_database.fetchval("SELECT count(*) FROM category_media WHERE is_active") == 2


async def test_s3_source_download_total_timeout_is_retryable_without_blocking_bot(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
    fake_ollama_server: FakeOllamaServer,
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await fake_ollama_server.reset()
    content = b"PNG bytes which must time out before decoding"
    await client.put_object(Bucket=bucket, Key="root/storage/photo.png", Body=content, ContentType="image/png")
    overrides = {
        "MEDIA_ALIAS_ENRICHMENT_ENABLED": "true",
        "OLLAMA_BASE_URL": fake_ollama_server.base_url,
        "OLLAMA_MODEL": "functional-vision",
        "MEDIA_ALIAS_LLM_PROMPT": "Describe the image",
        "MEDIA_ALIAS_LLM_PROMPT_FILE": "",
        "MEDIA_ALIAS_ENRICHMENT_POLL_INTERVAL_SECONDS": "0.1",
        "MEDIA_ALIAS_ENRICHMENT_DOWNLOAD_TIMEOUT_SECONDS": "0.2",
    }
    async with (
        s3_fault_proxy(real_s3_endpoint, block_get=True, head_digest=sha256(content).hexdigest()) as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, overrides=overrides) as telegram,
    ):
        await asyncio.wait_for(proxy.get_started.wait(), timeout=10)
        await telegram.push_message(text="/start")
        await telegram.wait_for_request(
            "sendMessage", predicate=lambda item: "Что умеет бот" in item["payload"].get("text", "")
        )

        async def retried() -> None:
            assert await s3_database.fetchval("SELECT result_class FROM media_alias_enrichment_jobs") == "network_error"
            assert await s3_database.fetchval("SELECT status::text FROM media_alias_enrichment_jobs") == "retry"

        await _wait_until_ready(retried, "bounded total S3 download timeout", timeout=5)
        assert len(await fake_ollama_server.requests()) == 0
        proxy.get_release.set()


@pytest.mark.parametrize("profile", ["unversioned", "ignores_copy_preconditions"])
async def test_s3_unsafe_quarantine_profile_keeps_originals_available_in_catalog(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    s3_objects: tuple[Any, str],
    s3_database: asyncpg.Connection,
    start_s3_bot: Callable[..., AbstractAsyncContextManager[FakeTelegramServer]],
    real_s3_endpoint: str,
    profile: str,
) -> None:
    from tests.functional.s3_faults import s3_fault_proxy

    client, bucket = s3_objects
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    if profile != "unversioned":
        await client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    for name in ("first.gif", "second.gif"):
        await client.put_object(Bucket=bucket, Key=f"root/storage/{name}", Body=b"GIF89a same", ContentType="image/gif")
    logs: list[str] = []
    async with (
        s3_fault_proxy(real_s3_endpoint, ignore_copy_preconditions=profile != "unversioned") as proxy,
        start_s3_bot(bucket, endpoint=proxy.endpoint, logs=logs),
    ):

        async def completed() -> None:
            assert any("UnsafeMoveError" in line for line in logs)
            assert any("Finished media catalog sync" in line for line in logs)

        await _wait_until_ready(completed, "unsupported S3 move profile")
        objects = await client.list_objects_v2(Bucket=bucket, Prefix="root/storage/")
        assert len(objects.get("Contents", [])) == 2
        assert await s3_database.fetchval("SELECT count(*) FROM category_media WHERE is_active") == 2
        assert not any(method == "DELETE" and ".media-storage-probe-" not in path for method, path in proxy.operations)
