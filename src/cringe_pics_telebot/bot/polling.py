import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import timedelta
from functools import partial
from time import monotonic

from cringe_pics_telebot.bot.admin_sync_status import synchronize_with_status
from cringe_pics_telebot.bot.bot import create_bot, dp
from cringe_pics_telebot.helpers.metrics import configured_metrics
from cringe_pics_telebot.repositories.media_storage import connected_storage, get_namespace
from cringe_pics_telebot.repositories.media_storage.settings import load_media_storage_settings, storage_factory
from cringe_pics_telebot.repositories.ollama import OllamaClient
from cringe_pics_telebot.repositories.postgres import connect as connect_postgres
from cringe_pics_telebot.repositories.redis import connect as connect_redis
from cringe_pics_telebot.services.admin_broadcasts import DEFAULT_CHECK_INTERVAL as ADMIN_BROADCAST_CHECK_INTERVAL
from cringe_pics_telebot.services.admin_broadcasts import run_admin_broadcasts
from cringe_pics_telebot.services.data_sync import run_data_sync
from cringe_pics_telebot.services.media_alias_enrichment import run_media_alias_enrichment
from cringe_pics_telebot.services.media_alias_enrichment_settings import load_media_alias_enrichment_settings
from cringe_pics_telebot.services.media_catalog import activate_media_storage
from cringe_pics_telebot.services.media_delivery_settings import load_media_delivery_max_retries
from cringe_pics_telebot.services.media_sync import DEFAULT_SYNC_INTERVAL
from cringe_pics_telebot.services.subscription_broadcasts import (
    DEFAULT_CHECK_INTERVAL,
    TimeProvider,
    run_subscription_broadcasts,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@asynccontextmanager
async def _connect_postgres() -> AsyncGenerator:
    logger.info("Connecting to the database...")
    username = os.environ.get("POSTGRES_USER", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    host = os.environ.get("POSTGRES_HOST", "0.0.0.0")
    port = int(os.environ.get("POSTGRES_PORT", "5432"))
    database = os.environ.get("POSTGRES_DB", "postgres")
    async with connect_postgres(
        username=username,
        password=password,
        database=database,
        port=port,
        host=host,
    ):
        logger.info("Connected to the database!")

        yield


@asynccontextmanager
async def _connect_redis() -> AsyncGenerator:
    logger.info("Connecting to Redis...")
    username = os.environ.get("REDIS_USERNAME", "default")
    password = os.environ.get("REDIS_PASSWORD", "redis")
    host = os.environ.get("REDIS_HOST", "0.0.0.0")
    port = int(os.environ.get("REDIS_PORT", "6379"))

    async with connect_redis(username=username, password=password, host=host, port=port):
        logger.info("Connected to Redis!")
        yield


async def start_polling(
    *,
    subscription_broadcast_now: TimeProvider | None = None,
    admin_broadcast_now: TimeProvider | None = None,
    main_keyboard_clock: Callable[[], float] = monotonic,
) -> None:
    storage_settings = load_media_storage_settings()
    media_delivery_max_retries = load_media_delivery_max_retries()
    enrichment_settings = await load_media_alias_enrichment_settings()
    connectors = (_connect_postgres, _connect_redis)
    async with AsyncExitStack() as stack:
        stack.enter_context(configured_metrics())
        for connector in connectors:
            await stack.enter_async_context(connector())

        await stack.enter_async_context(
            connected_storage(factory=storage_factory(storage_settings), provider=storage_settings.provider)
        )

        await activate_media_storage(await get_namespace())

        logger.info("Polling...")
        try:
            bot = create_bot(
                os.environ["TELEGRAM_BOT_TOKEN"],
                api_base_url=os.environ.get("TELEGRAM_API_BASE_URL"),
                proxy_url=os.environ.get("TELEGRAM_PROXY_URL") or None,
                main_keyboard_clock=main_keyboard_clock,
            )
        except KeyError:
            logger.exception("Failed to get Telegram bot token")
            raise
        subscription_broadcast_interval = float(
            os.environ.get("SUBSCRIPTION_BROADCAST_INTERVAL_SECONDS", DEFAULT_CHECK_INTERVAL.total_seconds())
        )
        admin_broadcast_interval = float(
            os.environ.get(
                "ADMIN_BROADCAST_INTERVAL_SECONDS",
                ADMIN_BROADCAST_CHECK_INTERVAL.total_seconds(),
            )
        )
        media_sync_interval = float(
            os.environ.get("MEDIA_SYNC_INTERVAL_SECONDS", DEFAULT_SYNC_INTERVAL.total_seconds())
        )

        ollama: OllamaClient | None = None
        if enrichment_settings.enabled:
            assert enrichment_settings.ollama_base_url is not None
            ollama = await stack.enter_async_context(
                OllamaClient(
                    base_url=enrichment_settings.ollama_base_url,
                    request_timeout=enrichment_settings.ollama_request_timeout,
                    api_key=enrichment_settings.ollama_api_key,
                )
            )

        background_tasks = [
            asyncio.create_task(
                run_subscription_broadcasts(
                    bot,
                    interval=timedelta(seconds=subscription_broadcast_interval),
                    now=subscription_broadcast_now,
                    media_delivery_max_retries=media_delivery_max_retries,
                )
            ),
            asyncio.create_task(
                run_admin_broadcasts(
                    bot,
                    interval=timedelta(seconds=admin_broadcast_interval),
                    now=admin_broadcast_now,
                )
            ),
            asyncio.create_task(
                run_data_sync(
                    partial(synchronize_with_status, bot, alias_enrichment_settings=enrichment_settings),
                    interval=timedelta(seconds=media_sync_interval),
                )
            ),
        ]
        if ollama is not None:
            background_tasks.append(
                asyncio.create_task(run_media_alias_enrichment(ollama=ollama, settings=enrichment_settings))
            )

        try:
            await dp.start_polling(
                bot,
                alias_enrichment_settings=enrichment_settings,
                media_delivery_max_retries=media_delivery_max_retries,
            )
        finally:
            for background_task in background_tasks:
                background_task.cancel()
            for background_task in background_tasks:
                with suppress(asyncio.CancelledError):
                    await background_task
