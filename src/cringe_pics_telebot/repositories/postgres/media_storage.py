from collections.abc import Collection

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.sql.selectable import ScalarSelect

from .connection import get_connection
from .entities.category_media import MediaMaterialization, TelegramMediaType
from .tables import media_content_cache, media_storage_state


def active_namespace() -> ScalarSelect[str]:
    return select(media_storage_state.c.source_namespace).where(media_storage_state.c.id == 1).scalar_subquery()


async def get_active_namespace() -> str:
    async with get_connection() as conn:
        return (await conn.execute(select(active_namespace()))).scalar_one()


async def set_active_namespace(namespace: str) -> None:
    async with get_connection() as conn:
        await conn.execute(
            update(media_storage_state).where(media_storage_state.c.id == 1).values(source_namespace=namespace)
        )


async def get_content_materializations(
    digests: Collection[str],
) -> dict[tuple[str, TelegramMediaType], MediaMaterialization]:
    if not digests:
        return {}
    async with get_connection() as conn:
        rows = (
            await conn.execute(select(media_content_cache).where(media_content_cache.c.content_sha256.in_(digests)))
        ).all()
    return {
        (row.content_sha256, TelegramMediaType(row.telegram_media_type)): MediaMaterialization(
            telegram_file_id=row.telegram_file_id,
            telegram_file_unique_id=row.telegram_file_unique_id,
            materialized_at=row.materialized_at,
        )
        for row in rows
    }


async def cache_content_materialization(
    *,
    digest: str,
    media_type: TelegramMediaType,
    value: MediaMaterialization,
    media_id: int,
) -> None:
    statement = insert(media_content_cache).values(
        content_sha256=digest,
        telegram_media_type=media_type,
        telegram_file_id=value.telegram_file_id,
        telegram_file_unique_id=value.telegram_file_unique_id,
        materialized_at=value.materialized_at,
        origin_media_id=media_id,
    )
    async with get_connection() as conn:
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=[media_content_cache.c.content_sha256, media_content_cache.c.telegram_media_type],
                set_={
                    key: statement.excluded[key]
                    for key in ("telegram_file_id", "telegram_file_unique_id", "materialized_at", "origin_media_id")
                },
            )
        )
