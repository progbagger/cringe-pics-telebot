import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

from cringe_pics_telebot.repositories import redis as cache
from cringe_pics_telebot.repositories.redis.data_sync_status import (
    DATA_SYNC_LEASE_KEY,
    DataSyncChat,
    get_status_message,
    refresh_status_messages,
    request_status_message,
)

logger = logging.getLogger(__name__)

_LEASE_TTL = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class DataSyncClaim:
    token: str
    acquired: bool


@asynccontextmanager
async def claim_data_sync() -> AsyncIterator[DataSyncClaim]:
    token = secrets.token_urlsafe(24)
    loop = asyncio.get_running_loop()
    while True:
        expires_at = loop.time() + _LEASE_TTL.total_seconds()
        if await cache.set_if_absent(key=DATA_SYNC_LEASE_KEY, value=token, cls=str, ttl=_LEASE_TTL):
            break
        active = await cache.get(key=DATA_SYNC_LEASE_KEY, cls=str)
        if active is not None:
            yield DataSyncClaim(token=active, acquired=False)
            return

    try:
        async with asyncio.timeout_at(expires_at) as deadline:
            heartbeat = asyncio.create_task(_maintain_data_sync_lease(token, deadline))
            try:
                yield DataSyncClaim(token=token, acquired=True)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
    finally:
        try:
            await cache.delete_if_value(key=DATA_SYNC_LEASE_KEY, value=token, cls=str)
        except Exception:
            logger.exception("Failed to release data sync lease")


async def _maintain_data_sync_lease(token: str, deadline: asyncio.Timeout) -> None:
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(_LEASE_TTL.total_seconds() / 3)
        expires_at = loop.time() + _LEASE_TTL.total_seconds()
        try:
            refreshed = await cache.refresh_if_value(key=DATA_SYNC_LEASE_KEY, value=token, cls=str, ttl=_LEASE_TTL)
            if not refreshed:
                logger.warning("Lost data sync lease")
                deadline.reschedule(loop.time())
                return

            deadline.reschedule(expires_at)
            await refresh_status_messages(token)
        except Exception:
            logger.exception("Failed to refresh data sync lease or status messages")


async def wait_for_status_message(token: str, chat: DataSyncChat) -> int | None:
    try:
        async with asyncio.timeout(6):
            message_id = await request_status_message(token, chat)
            while message_id == 0:
                await asyncio.sleep(0.1)
                message_id = await get_status_message(token, chat)
            return message_id
    except TimeoutError:
        return None
