import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256

import aiohttp
import asyncpg
import pytest
from hamcrest import assert_that, empty, equal_to, has_entries, has_length

from tests.functional.conftest import (
    DependencyPorts,
    FakeStatsDServer,
    FakeYandexServer,
    FunctionalBotStarter,
    FunctionalSubscriptionType,
    RunningFunctionalBot,
    _create_postgres_connection,
    _wait_until_ready,
)


@dataclass(slots=True)
class StorageBot:
    bot: RunningFunctionalBot
    logs: list[str] = field(default_factory=list)

    async def wait_for_log(self, fragment: str) -> str:
        async with asyncio.timeout(10):
            while not any(fragment in line for line in self.logs):
                assert self.bot.process.stdout is not None
                line = await self.bot.process.stdout.readline()
                assert line, "Bot exited before the expected log event"
                self.logs.append(line.decode())

        return next(line for line in self.logs if fragment in line)


@pytest.fixture
async def storage_database(docker_compose: DependencyPorts) -> AsyncIterator[asyncpg.Connection]:
    connection = await _create_postgres_connection(docker_compose)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture
def start_storage_bot(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    fake_yandex_server: FakeYandexServer,
    start_functional_bot_process: FunctionalBotStarter,
) -> Callable[..., AbstractAsyncContextManager[StorageBot]]:
    @asynccontextmanager
    async def start(*names: str) -> AsyncIterator[StorageBot]:
        await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
        await fake_yandex_server.configure_directory("storage", images=[{"name": name} for name in names])
        async with start_functional_bot_process(capture_output=True) as process:
            bot = StorageBot(process)
            await bot.wait_for_log("Finished media catalog sync")
            yield bot

    return start


async def test_default_storage_preserves_cold_and_cached_delivery(
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
    start_storage_bot: Callable[..., AbstractAsyncContextManager[StorageBot]],
    storage_database: asyncpg.Connection,
) -> None:
    async with start_storage_bot("first.png") as storage:
        telegram = storage.bot.telegram
        assert await storage_database.fetchval("SELECT count(*) FROM category_media") == 1
        await fake_statsd_server.reset()
        await telegram.push_inline_query(query="storage", query_id="storage-cold")
        answer = await telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"], has_length(1))
        await storage.wait_for_log('"scenario":"pending_only"')
        counters = await _dependency_counts(fake_statsd_server)
        assert_that(counters, has_entries({"storage.calls": 1, "yandex.calls": 1, "s3.calls": 0}))

        await telegram.push_message(text="/storage")
        sent = await telegram.wait_for_request("editMessageMedia")
        assert sent["payload"]["media"]["media"].startswith(fake_yandex_server.base_url)

        async def materialized() -> None:
            assert await storage_database.fetchval("SELECT telegram_file_id FROM category_media") is not None

        await _wait_until_ready(materialized, "storage materialization")
        file_id = await storage_database.fetchval("SELECT telegram_file_id FROM category_media")
        storage_requests = await fake_yandex_server.requests()
        await telegram.reset()
        await fake_statsd_server.reset()
        await telegram.push_inline_query(query="storage", query_id="storage-ready")
        answer = await telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"][0], has_entries(photo_file_id=file_id))
        await storage.wait_for_log('"scenario":"catalog_only"')
        assert_that(await fake_yandex_server.requests(), equal_to(storage_requests))
        assert_that(await _dependency_counts(fake_statsd_server), has_entries({"storage.calls": 0, "yandex.calls": 0}))
        assert_that(await telegram.requests(method="sendPhoto"), empty())


async def test_storage_url_batch_keeps_successful_media_when_one_lookup_fails(
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
    start_storage_bot: Callable[..., AbstractAsyncContextManager[StorageBot]],
) -> None:
    async with start_storage_bot("first.png", "second.png") as storage:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{fake_yandex_server.base_url}/test/download",
                json={"name": "second.png", "url_status": 503},
            ) as response,
        ):
            response.raise_for_status()

        await fake_statsd_server.reset()
        await storage.bot.telegram.push_inline_query(query="storage", query_id="storage-partial")
        answer = await storage.bot.telegram.wait_for_request("answerInlineQuery")
        assert_that(answer["payload"]["results"], has_length(1))
        await storage.wait_for_log('"scenario":"pending_only"')
        counters = await _dependency_counts(fake_statsd_server)
        assert_that(counters, has_entries({"storage.calls": 2, "yandex.calls": 2, "s3.calls": 0}))
        line = await storage.wait_for_log("Media download URL lookup failed")
        assert "http" not in line and "functional-test-yandex-token" not in line


async def _dependency_counts(statsd: FakeStatsDServer) -> dict[str, int]:
    return {
        metric["name"].split("inline.dependencies.", 1)[1]: metric["value"]
        for metric in await statsd.metrics()
        if "inline.dependencies." in metric["name"]
    }


@pytest.mark.parametrize("target_name", ["first.png", "renamed.png"])
async def test_identical_content_reuses_telegram_id_after_storage_namespace_switch(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    fake_yandex_server: FakeYandexServer,
    start_functional_bot_process: FunctionalBotStarter,
    storage_database: asyncpg.Connection,
    target_name: str,
) -> None:
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    digest = sha256(b"identical original bytes").hexdigest()
    await fake_yandex_server.configure_directory("storage", images=[{"name": "first.png", "sha256": digest}])
    await fake_yandex_server.configure_download(name="first.png", content=b"identical original bytes")
    async with start_functional_bot_process(capture_output=True) as process:
        source = StorageBot(process)
        await source.wait_for_log("Finished media catalog sync")
        await process.telegram.push_message(text="/storage")
        await process.telegram.wait_for_request("editMessageMedia")

        async def cached() -> None:
            assert await storage_database.fetchval("SELECT count(*) FROM media_content_cache") == 1

        await _wait_until_ready(cached, "content cache")
        original = await storage_database.fetchrow("SELECT * FROM category_media")
        assert original is not None
        await storage_database.execute(
            "INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias) "
            "VALUES ($1, 0, 'manual', 'manual')",
            original["id"],
        )
        await storage_database.execute(
            "INSERT INTO media_alias_enrichment_jobs(media_id, source_revision) VALUES ($1, $2)",
            original["id"],
            original["source_revision"],
        )

    async with (
        aiohttp.ClientSession() as session,
        session.post(f"{fake_yandex_server.base_url}/test/source", json={"resource_id": "another-root"}) as response,
    ):
        response.raise_for_status()
    await fake_yandex_server.configure_directory("storage", images=[{"name": target_name, "sha256": digest}])
    await fake_yandex_server.configure_download(name=target_name, content=b"identical original bytes")
    try:
        async with start_functional_bot_process(capture_output=True) as process:
            target = StorageBot(process)
            await target.wait_for_log("Finished media catalog sync")
            current = await storage_database.fetchrow(
                "SELECT * FROM category_media WHERE source_path = $1", f"storage/{target_name}"
            )
            assert current is not None
            assert current["source_namespace"] != original["source_namespace"]
            assert_that(current["telegram_file_id"], equal_to(original["telegram_file_id"]))
            requests_before = await fake_yandex_server.requests()
            await process.telegram.push_inline_query(query="storage")
            answer = await process.telegram.wait_for_request("answerInlineQuery")
            assert_that(answer["payload"]["results"], has_length(1))
            assert_that(answer["payload"]["results"][0], has_entries(photo_file_id=original["telegram_file_id"]))
            assert_that(await fake_yandex_server.requests(), equal_to(requests_before))
            assert await storage_database.fetchval("SELECT status::text FROM media_alias_enrichment_jobs") == "obsolete"
            aliases = await storage_database.fetchval(
                "SELECT count(*) FROM media_search_aliases WHERE media_id=$1", current["id"]
            )
            history = await storage_database.fetchval(
                "SELECT count(*) FROM user_media_cycle_entries WHERE media_id=$1", current["id"]
            )
            assert aliases == history == int(target_name == "first.png")
    finally:
        await storage_database.execute(
            "UPDATE media_storage_state SET source_namespace=$1", original["source_namespace"]
        )
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{fake_yandex_server.base_url}/test/source", json={"resource_id": "functional-root"}
            ) as response,
        ):
            response.raise_for_status()


async def test_failed_snapshot_of_new_source_hides_old_ready_and_preserves_persisted_catalog(
    start_storage_bot: Callable[..., AbstractAsyncContextManager[StorageBot]],
    start_functional_bot_process: FunctionalBotStarter,
    fake_yandex_server: FakeYandexServer,
    storage_database: asyncpg.Connection,
) -> None:
    async with start_storage_bot("first.png") as storage:
        await storage.bot.telegram.push_message(text="/storage")
        await storage.bot.telegram.wait_for_request("editMessageMedia")

        async def ready() -> None:
            assert await storage_database.fetchval("SELECT telegram_file_id FROM category_media") is not None

        await _wait_until_ready(ready, "ready original")
        original = dict(await storage_database.fetchrow("SELECT * FROM category_media"))

    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"{fake_yandex_server.base_url}/test/source", json={"resource_id": "new-unavailable-root"}
        ) as response,
    ):
        response.raise_for_status()
    await fake_yandex_server.configure_directory("storage", fail=True)
    try:
        async with start_functional_bot_process(capture_output=True) as process:
            target = StorageBot(process)
            await target.wait_for_log("Finished media catalog sync")
            await process.telegram.push_inline_query(query="storage")
            answer = await process.telegram.wait_for_request("answerInlineQuery")
            assert_that(answer["payload"]["results"], empty())
            assert_that(dict(await storage_database.fetchrow("SELECT * FROM category_media")), equal_to(original))
    finally:
        await storage_database.execute(
            "UPDATE media_storage_state SET source_namespace=$1", original["source_namespace"]
        )


@pytest.mark.parametrize(
    "target_digest,target_mime",
    [(sha256(b"different bytes").hexdigest(), "image/png"), (sha256(b"old bytes").hexdigest(), "image/gif")],
)
async def test_storage_switch_does_not_reuse_materialization_for_different_bytes_or_telegram_type(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    fake_yandex_server: FakeYandexServer,
    start_functional_bot_process: FunctionalBotStarter,
    storage_database: asyncpg.Connection,
    target_digest: str,
    target_mime: str,
) -> None:
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    await fake_yandex_server.configure_directory(
        "storage", images=[{"name": "first.png", "sha256": sha256(b"old bytes").hexdigest()}]
    )
    async with start_functional_bot_process(capture_output=True) as process:
        source = StorageBot(process)
        await source.wait_for_log("Finished media catalog sync")
        await process.telegram.push_message(text="/storage")
        await process.telegram.wait_for_request("editMessageMedia")

        async def cached() -> None:
            assert await storage_database.fetchval("SELECT count(*) FROM media_content_cache") == 1

        await _wait_until_ready(cached, "source content mapping")
        namespace = await storage_database.fetchval("SELECT source_namespace FROM media_storage_state")
        await storage_database.execute(
            "INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias) "
            "SELECT id, 0, 'old alias', 'old alias' FROM category_media"
        )
    async with (
        aiohttp.ClientSession() as session,
        session.post(f"{fake_yandex_server.base_url}/test/source", json={"resource_id": "different-root"}) as response,
    ):
        response.raise_for_status()
    await fake_yandex_server.configure_directory(
        "storage", images=[{"name": "first.png", "sha256": target_digest, "mime_type": target_mime}]
    )
    try:
        async with start_functional_bot_process(capture_output=True) as process:
            await StorageBot(process).wait_for_log("Finished media catalog sync")
            assert await storage_database.fetchval("SELECT status FROM category_media") == "pending"
            assert await storage_database.fetchval("SELECT count(*) FROM media_search_aliases") == 0
            assert await storage_database.fetchval("SELECT count(*) FROM user_media_cycle_entries") == 0
    finally:
        await storage_database.execute("UPDATE media_storage_state SET source_namespace=$1", namespace)


async def test_single_media_without_provider_hash_is_identified_by_downloaded_bytes(
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    fake_yandex_server: FakeYandexServer,
    start_functional_bot_process: FunctionalBotStarter,
    storage_database: asyncpg.Connection,
) -> None:
    await reset_dependency_state((FunctionalSubscriptionType(1, "/storage", None, "storage"),))
    content = b"original bytes without a provider SHA-256"
    await fake_yandex_server.configure_directory(
        "storage", images=[{"name": "first.png", "sha256": None, "size": len(content)}]
    )
    await fake_yandex_server.configure_download(name="first.png", content=content)
    async with start_functional_bot_process(capture_output=True) as process:
        await StorageBot(process).wait_for_log("Finished media catalog sync")
        assert (
            await storage_database.fetchval("SELECT content_sha256 FROM category_media") == sha256(content).hexdigest()
        )
        requests = await fake_yandex_server.requests()
        assert len([request for request in requests if request["method"] == "download"]) == 1
        assert len([request for request in requests if request["method"] == "resources/metadata"]) == 2


@pytest.mark.parametrize("known_digest", [True, False])
async def test_invalid_telegram_id_is_removed_from_shared_content_cache_before_recovery(
    start_storage_bot: Callable[..., AbstractAsyncContextManager[StorageBot]],
    storage_database: asyncpg.Connection,
    known_digest: bool,
) -> None:
    async with start_storage_bot("first.png") as storage:
        await storage.bot.telegram.push_message(text="/storage")
        await storage.bot.telegram.wait_for_request("editMessageMedia")

        async def cached() -> None:
            assert await storage_database.fetchval("SELECT count(*) FROM media_content_cache") == 1

        await _wait_until_ready(cached, "initial cached content")
        await storage_database.execute("""
            UPDATE category_media SET telegram_file_id='rejected-cache';
            UPDATE media_content_cache SET telegram_file_id='rejected-cache';
        """)
        if not known_digest:
            await storage_database.execute("UPDATE category_media SET content_sha256=NULL")
        await storage.bot.telegram.reset()
        await storage.bot.telegram.set_invalid_file_ids("rejected-cache")
        await storage.bot.telegram.push_message(text="/storage")
        await storage.bot.telegram.wait_for_requests("editMessageMedia", count=2)

        async def recovered() -> None:
            assert await storage_database.fetchval("SELECT telegram_file_id FROM category_media") not in (
                None,
                "rejected-cache",
            )
            assert await storage_database.fetchval("SELECT count(*) FROM media_content_cache") == int(known_digest)

        await _wait_until_ready(recovered, "recovered content mapping")
        assert await storage_database.fetchval("SELECT count(*) FROM media_content_cache") == int(known_digest)
        sent = await storage.bot.telegram.requests(method="editMessageMedia")
        assert sent[0]["payload"]["media"]["media"] == "rejected-cache"
        assert sent[1]["payload"]["media"]["media"].startswith("http")
