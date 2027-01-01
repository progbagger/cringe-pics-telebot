import json
from dataclasses import dataclass

from .connection import get_connection

DATA_SYNC_LEASE_KEY = "data-sync:active"
_STATUS_TTL_SECONDS = 600


@dataclass(frozen=True, slots=True)
class DataSyncChat:
    chat_id: int
    thread_id: int | None = None

    @property
    def field(self) -> str:
        return f"{self.chat_id}:{self.thread_id or 0}"

    @classmethod
    def from_field(cls, field: bytes | str) -> DataSyncChat:
        chat_id, thread_id = (field.decode() if isinstance(field, bytes) else field).split(":", 1)
        return cls(chat_id=int(chat_id), thread_id=int(thread_id) or None)


def _status_key(token: str) -> str:
    return f"data-sync:status:{token}"


async def request_status_message(token: str, chat: DataSyncChat) -> int | None:
    async with get_connection() as conn:
        result = await conn.eval(
            """
            local message_id = redis.call('hget', KEYS[2], ARGV[2])
            if message_id then return message_id end
            if redis.call('get', KEYS[1]) ~= ARGV[1] then return false end
            redis.call('hset', KEYS[2], ARGV[2], 0)
            redis.call('expire', KEYS[2], ARGV[3])
            return 0
            """,
            2,
            DATA_SYNC_LEASE_KEY,
            _status_key(token),
            json.dumps(token),
            chat.field,
            _STATUS_TTL_SECONDS,
        )
    return int(result) if result is not None else None


async def get_status_message(token: str, chat: DataSyncChat) -> int | None:
    async with get_connection() as conn:
        message_id = await conn.hget(_status_key(token), chat.field)
    return int(message_id) if message_id is not None else None


async def list_status_messages(token: str) -> dict[DataSyncChat, int]:
    async with get_connection() as conn:
        statuses = await conn.hgetall(_status_key(token))
    return {DataSyncChat.from_field(field): int(message_id) for field, message_id in statuses.items()}


async def save_status_message(token: str, chat: DataSyncChat, message_id: int) -> None:
    key = _status_key(token)
    async with get_connection() as conn, conn.pipeline() as pipe:
        pipe.hset(key, chat.field, message_id)
        pipe.expire(key, _STATUS_TTL_SECONDS)
        await pipe.execute()


async def refresh_status_messages(token: str) -> None:
    async with get_connection() as conn:
        await conn.expire(_status_key(token), _STATUS_TTL_SECONDS)
