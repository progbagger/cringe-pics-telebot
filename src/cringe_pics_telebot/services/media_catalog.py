from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from cringe_pics_telebot.repositories.postgres.category_media import (
    deactivate_category_media_missing_from_snapshot,
    get_category_media_by_subscription_types,
    replace_media_search_aliases,
    upsert_category_media_snapshot,
)
from cringe_pics_telebot.repositories.postgres.connection import transaction
from cringe_pics_telebot.repositories.postgres.entities.category_media import (
    CategoryMedia,
    CategoryMediaReconcileResult,
    CategoryMediaSource,
    MediaMaterialization,
)
from cringe_pics_telebot.repositories.postgres.media_alias_enrichment import (
    enqueue_media_alias_enrichment_jobs,
    obsolete_media_alias_enrichment_jobs,
    obsolete_other_storage_jobs,
)
from cringe_pics_telebot.repositories.postgres.media_cycles import (
    clear_media_cycle_last_media,
    delete_media_cycle_entries_for_media,
)
from cringe_pics_telebot.repositories.postgres.media_storage import (
    get_active_namespace,
    get_content_materializations,
    set_active_namespace,
)

from .media_alias_enrichment_settings import MediaAliasEnrichmentSettings


async def reconcile_category_media_snapshot(
    *,
    subscription_type_id: int,
    sources: Sequence[CategoryMediaSource],
    seen_at: datetime | None = None,
    alias_enrichment_settings: MediaAliasEnrichmentSettings | None = None,
) -> CategoryMediaReconcileResult:
    sources_by_path = {source.source_path: source for source in sources}
    unique_sources = tuple(sources_by_path.values())
    source_paths = set(sources_by_path)
    now = seen_at or datetime.now(UTC)

    async with transaction():
        existing = await get_category_media_by_subscription_types(
            [subscription_type_id],
            active_only=False,
            with_for_update=True,
            include_other_sources=True,
        )
        namespace = await get_active_namespace()
        existing_by_path = {media.source_path: media for media in existing}
        unique_sources = tuple(
            replace(source, content_sha256=old.content_sha256)
            if (old := existing_by_path.get(source.source_path)) is not None
            and old.source_namespace == namespace
            and old.source_revision == source.source_revision
            and source.content_sha256 is None
            else source
            for source in unique_sources
        )
        cached = await get_content_materializations(
            {source.content_sha256 for source in unique_sources if source.content_sha256}
        )
        materializations: dict[str, MediaMaterialization] = {}
        switched_ids: list[int] = []
        for source in unique_sources:
            old = existing_by_path.get(source.source_path)
            same_content = (
                old is not None and source.content_sha256 is not None and old.content_sha256 == source.content_sha256
            )
            same_source_revision = (
                old is not None and old.source_namespace == namespace and old.source_revision == source.source_revision
            )
            same_type = old is not None and old.telegram_media_type == source.telegram_media_type
            if old is not None and old.source_namespace != namespace:
                switched_ids.append(old.id)
                if not same_content or not same_type:
                    await replace_media_search_aliases(old.id, ())
                    await delete_media_cycle_entries_for_media(old.id)
                    await clear_media_cycle_last_media(old.id)
            if (
                (same_content or same_source_revision)
                and same_type
                and old is not None
                and old.telegram_file_id is not None
            ):
                assert old.telegram_file_unique_id is not None and old.materialized_at is not None
                materializations[source.source_path] = MediaMaterialization(
                    old.telegram_file_id,
                    old.telegram_file_unique_id,
                    old.materialized_at,
                )
            elif (
                source.content_sha256
                and (value := cached.get((source.content_sha256, source.telegram_media_type))) is not None
            ):
                materializations[source.source_path] = value
        await obsolete_media_alias_enrichment_jobs(media_ids=switched_ids, now=now)
        await upsert_category_media_snapshot(
            subscription_type_id=subscription_type_id,
            sources=unique_sources,
            materializations=materializations,
            seen_at=now,
        )
        deactivated = await deactivate_category_media_missing_from_snapshot(
            subscription_type_id=subscription_type_id,
            source_paths=source_paths,
            seen_at=now,
        )

        alias_enrichment_queued = 0
        if alias_enrichment_settings is not None and alias_enrichment_settings.enabled:
            model = alias_enrichment_settings.ollama_model
            prompt_sha256 = alias_enrichment_settings.prompt_sha256
            if model is None or prompt_sha256 is None:
                raise ValueError("Enabled media alias enrichment settings require a model and prompt")

            alias_enrichment_queued = await enqueue_media_alias_enrichment_jobs(
                subscription_type_id=subscription_type_id,
                model=model,
                prompt_sha256=prompt_sha256,
                enqueued_at=now,
            )

    existing_by_path = {media.source_path: media for media in existing}
    created = sum(source.source_path not in existing_by_path for source in unique_sources)
    changed = sum(
        _source_changed(existing_by_path[source.source_path], source, namespace)
        for source in unique_sources
        if source.source_path in existing_by_path
    )
    reactivated = sum(
        not existing_by_path[source.source_path].is_active
        for source in unique_sources
        if source.source_path in existing_by_path
    )
    unchanged = sum(
        existing_by_path[source.source_path].is_active
        and not _source_changed(existing_by_path[source.source_path], source, namespace)
        for source in unique_sources
        if source.source_path in existing_by_path
    )
    return CategoryMediaReconcileResult(
        discovered=len(unique_sources),
        created=created,
        changed=changed,
        reactivated=reactivated,
        deactivated=deactivated,
        unchanged=unchanged,
        alias_enrichment_queued=alias_enrichment_queued,
    )


def _source_changed(media: CategoryMedia, source: CategoryMediaSource, namespace: str) -> bool:
    return (
        media.source_namespace != namespace
        or media.source_revision != source.source_revision
        or media.name != source.name
        or media.mime_type != source.mime_type
        or media.telegram_media_type != source.telegram_media_type
    )


async def activate_media_storage(namespace: str) -> None:
    async with transaction():
        await set_active_namespace(namespace)
        await obsolete_other_storage_jobs(now=datetime.now(UTC))
