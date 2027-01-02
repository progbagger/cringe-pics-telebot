import asyncio
from asyncio import subprocess
from collections.abc import Awaitable, Callable
from datetime import time

import pytest
from hamcrest import assert_that, contains_string, equal_to, has_entries

from tests.functional.conftest import (
    FakeTelegramServer,
    FakeYandexServer,
    FunctionalBotStarter,
    FunctionalSubscriptionType,
)

_SYNC_CALLBACK = "admin_panel:synchronize_media"
_BUSY_TEXT = "Синхронизация уже идёт"


@pytest.mark.parametrize("paused_stage", ["media", "profiles"])
async def test_manual_request_opens_and_reuses_status_for_automatic_run(
    paused_stage: str,
    start_functional_bot_process: FunctionalBotStarter,
    fake_yandex_server: FakeYandexServer,
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    set_functional_administrator: Callable[..., Awaitable[None]],
    seed_birthday_sync_users: Callable[
        [list[tuple[int, int, bool, tuple[int, int] | None, str | None]]], Awaitable[None]
    ],
) -> None:
    # arrange
    await reset_dependency_state((FunctionalSubscriptionType(1, "/media", time(10), "media"),))
    await seed_birthday_sync_users([(42, 0, True, None, None)])
    await set_functional_administrator(user_id=42)
    if paused_stage == "media":
        await fake_yandex_server.configure_directory(
            "media",
            images=[
                {"name": "first.mp4", "mime_type": "video/mp4", "size": 5},
                {"name": "second.mp4", "mime_type": "video/mp4", "size": 6},
            ],
        )
        await fake_yandex_server.configure_download(
            name="first.mp4", content=b"first", content_type="video/mp4", block=True
        )
        await fake_yandex_server.configure_download(name="second.mp4", content=b"second", content_type="video/mp4")
    else:
        await fake_yandex_server.configure_directory("media", images=[])

    async with start_functional_bot_process(block_get_chat=True) as running:
        telegram = running.telegram
        try:
            if paused_stage == "media":
                await fake_yandex_server.wait_for_download("first.mp4")
                heading = "Синхронизация медиа — этап 1 из 2 — в процессе"
            else:
                await telegram.wait_for_requests("getChat", active=1)
                heading = "Синхронизация профилей — этап 2 из 2 — в процессе"

            assert_that(await telegram.requests(method="sendMessage"), equal_to([]))

            # act
            await telegram.push_callback_query(data=_SYNC_CALLBACK, message_id=801)
            await telegram.push_callback_query(data=_SYNC_CALLBACK, message_id=802)

            # assert
            await telegram.wait_for_requests("sendMessage", count=3)
            status, first_reply, second_reply = await telegram.requests(method="sendMessage")
            assert_that(status["payload"], has_entries(chat_id=42, text=contains_string(heading)))
            status_id = status["response"]["result"]["message_id"]
            for reply in (first_reply, second_reply):
                assert_that(
                    reply["payload"],
                    has_entries(text=_BUSY_TEXT, reply_parameters=has_entries(message_id=status_id)),
                )

            if paused_stage == "media":
                await fake_yandex_server.release_download("first.mp4")
                await telegram.wait_for_requests("getChat", active=1)
                progress = await telegram.wait_for_request(
                    "editMessageText",
                    predicate=lambda request: (
                        request["payload"].get("message_id") == status_id
                        and "Синхронизация профилей — этап 2 из 2 — в процессе" in request["payload"].get("text", "")
                    ),
                )
                assert_that(progress["payload"]["text"], contains_string("Скачано для поиска дубликатов: 2 из 2"))
        finally:
            if paused_stage == "media":
                await fake_yandex_server.release_download("first.mp4")
            await telegram.release_method("getChat")

        await _wait_for_summary(telegram, status_id)
        assert_that(await telegram.get_chat_stats(), equal_to({"count": 1, "active": 0, "max_active": 1}))
        assert_that(await _listed_paths(fake_yandex_server), equal_to(["app:/media"]))

        await telegram.push_callback_query(data=_SYNC_CALLBACK, message_id=803)
        await _wait_for_summary(telegram, 803)


async def test_automatic_start_skips_both_stages_while_manual_profiles_are_running(
    bot_process: subprocess.Process,
    start_functional_bot_process: FunctionalBotStarter,
    fake_telegram_server: FakeTelegramServer,
    fake_yandex_server: FakeYandexServer,
    reset_functional_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    set_functional_administrator: Callable[..., Awaitable[None]],
    seed_birthday_sync_users: Callable[
        [list[tuple[int, int, bool, tuple[int, int] | None, str | None]]], Awaitable[None]
    ],
) -> None:
    # arrange
    await reset_functional_state((FunctionalSubscriptionType(1, "/media", time(10), "media"),))
    await fake_yandex_server.configure_directory("media", images=[])
    await seed_birthday_sync_users([(42, 0, True, None, None)])
    await set_functional_administrator(user_id=42)
    await fake_telegram_server.block_method("getChat")

    try:
        await fake_telegram_server.push_callback_query(data=_SYNC_CALLBACK, message_id=804)
        await fake_telegram_server.wait_for_requests("getChat", active=1)
        media_paths = await _listed_paths(fake_yandex_server)

        # act
        async with start_functional_bot_process(capture_output=True) as running:
            assert running.process.stdout is not None
            async with asyncio.timeout(10):
                await running.process.stdout.readuntil(b"Skipped scheduled data sync because another run is active")

            # assert
            assert_that(await _listed_paths(fake_yandex_server), equal_to(media_paths))
            assert_that(await running.telegram.requests(method="getChat"), equal_to([]))
    finally:
        await fake_telegram_server.release_method("getChat")

    await _wait_for_summary(fake_telegram_server, 804)


async def _wait_for_summary(telegram: FakeTelegramServer, message_id: int) -> None:
    await telegram.wait_for_request(
        "editMessageText",
        predicate=lambda request: (
            request["payload"].get("message_id") == message_id
            and "Синхронизация профилей завершена</b>" in request["payload"].get("text", "")
        ),
    )


async def _listed_paths(yandex: FakeYandexServer) -> list[str]:
    return [request["params"]["path"] for request in await yandex.requests() if request["method"] == "resources"]
