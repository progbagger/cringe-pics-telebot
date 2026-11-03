import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field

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
