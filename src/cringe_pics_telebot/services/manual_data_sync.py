import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

from cringe_pics_telebot.helpers.serializers import make_serializer
from cringe_pics_telebot.repositories import redis as cache

logger = logging.getLogger(__name__)

MANUAL_SYNC_LEASE_KEY = "data-sync:manual"
MANUAL_SYNC_LEASE_TTL = timedelta(minutes=5)


@make_serializer
@dataclass(frozen=True, slots=True)
class ManualSyncStatus:
    chat_id: int
    message_id: int
    token: str


@asynccontextmanager
async def claim_manual_sync(*, chat_id: int, message_id: int) -> AsyncIterator[ManualSyncStatus | None]:
    """Yield the active status if busy, or hold the manual-run lease while yielding None."""
    status = ManualSyncStatus(chat_id=chat_id, message_id=message_id, token=secrets.token_urlsafe(24))
    while not await cache.set_if_absent(
        key=MANUAL_SYNC_LEASE_KEY,
        value=status,
        cls=ManualSyncStatus,
        ttl=MANUAL_SYNC_LEASE_TTL,
    ):
        active_status = await cache.get(key=MANUAL_SYNC_LEASE_KEY, cls=ManualSyncStatus)
        if active_status is not None:
            yield active_status
            return

    heartbeat = asyncio.create_task(_maintain_manual_sync_lease(status))
    try:
        yield None
    finally:
        heartbeat.cancel()
        try:
            await asyncio.gather(heartbeat, return_exceptions=True)
        finally:
            try:
                await cache.delete_if_value(key=MANUAL_SYNC_LEASE_KEY, value=status, cls=ManualSyncStatus)
            except Exception:
                logger.exception("Failed to release manual data sync lease")


async def _maintain_manual_sync_lease(status: ManualSyncStatus) -> None:
    refresh_interval = MANUAL_SYNC_LEASE_TTL.total_seconds() / 3
    while True:
        await asyncio.sleep(refresh_interval)
        try:
            refreshed = await cache.refresh_if_value(
                key=MANUAL_SYNC_LEASE_KEY,
                value=status,
                cls=ManualSyncStatus,
                ttl=MANUAL_SYNC_LEASE_TTL,
            )
        except Exception:
            logger.exception("Failed to refresh manual data sync lease")
            continue

        if not refreshed:
            logger.warning("Lost manual data sync lease")
            return
