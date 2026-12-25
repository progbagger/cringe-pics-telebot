import asyncio
import logging
from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from hamcrest import assert_that, equal_to, has_length, has_properties, is_, same_instance

from cringe_pics_telebot.repositories.media_storage import Image
from cringe_pics_telebot.repositories.postgres import (
    CategoryMediaReconcileResult,
    SubscriptionType,
    TelegramMediaType,
)
from cringe_pics_telebot.services import media_sync
from cringe_pics_telebot.services.media_deduplication import MediaDeduplicationResult


async def test_runner_synchronizes_immediately_then_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    synchronize = AsyncMock()
    monkeypatch.setattr(media_sync, "synchronize_media_catalog", synchronize)

    async def cancel_during_sleep(seconds: float) -> None:
        assert_that(seconds, equal_to(43_200))
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await media_sync.run_media_sync(sleep=cancel_during_sleep)

    synchronize.assert_awaited_once_with(alias_enrichment_settings=None)


async def test_synchronization_isolates_category_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    categories = [_subscription_type(1, "/day", "day"), _subscription_type(2, "/broken", "broken")]
    monkeypatch.setattr(media_sync, "get_all_subscription_types", AsyncMock(return_value=categories))
    monkeypatch.setattr(media_sync.cache, "set_if_absent", AsyncMock(return_value=True))
    monkeypatch.setattr(media_sync.cache, "refresh_if_value", AsyncMock(return_value=True))
    delete_lease = AsyncMock(return_value=True)
    monkeypatch.setattr(media_sync.cache, "delete_if_value", delete_lease)

    async def list_images(directory: str):
        if directory == "broken":
            raise RuntimeError("listing failed")
        yield _image("day/image.gif", mime_type="image/gif")

    monkeypatch.setattr(media_sync, "list_dir", list_images)
    reconcile = AsyncMock(
        return_value=CategoryMediaReconcileResult(
            discovered=1,
            created=1,
            changed=0,
            reactivated=0,
            deactivated=0,
            unchanged=0,
            alias_enrichment_queued=2,
        )
    )
    monkeypatch.setattr(media_sync, "reconcile_category_media_snapshot", reconcile)

    result = await media_sync.synchronize_media_catalog()

    assert_that(result.acquired, is_(True))
    assert_that(result.categories, equal_to(1))
    assert_that(result.failed, equal_to(1))
    assert_that(result, has_properties(discovered=1, created=1, alias_enrichment_queued=2))
    assert_that(reconcile.await_args_list, has_length(1))
    source = reconcile.await_args_list[0].kwargs["sources"][0]
    assert_that(source.telegram_media_type, same_instance(TelegramMediaType.animation))
    delete_lease.assert_awaited_once()


async def test_lost_lease_does_not_publish_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        media_sync,
        "get_all_subscription_types",
        AsyncMock(return_value=[_subscription_type(1, "/day", "day")]),
    )
    monkeypatch.setattr(media_sync.cache, "set_if_absent", AsyncMock(return_value=True))
    monkeypatch.setattr(media_sync.cache, "refresh_if_value", AsyncMock(return_value=False))
    monkeypatch.setattr(media_sync.cache, "delete_if_value", AsyncMock(return_value=False))

    async def list_images(directory: str):
        yield _image(f"{directory}/image.png")

    monkeypatch.setattr(media_sync, "list_dir", list_images)
    reconcile = AsyncMock()
    monkeypatch.setattr(media_sync, "reconcile_category_media_snapshot", reconcile)

    result = await media_sync.synchronize_media_catalog()

    assert_that(result.acquired, is_(True))
    assert_that(result.categories, equal_to(0))
    assert_that(result.failed, equal_to(1))
    reconcile.assert_not_awaited()


async def test_synchronization_reports_deduplication_and_emits_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    image = _image("day/image.png")
    monkeypatch.setattr(
        media_sync,
        "get_all_subscription_types",
        AsyncMock(return_value=[_subscription_type(1, "/day", "day")]),
    )
    monkeypatch.setattr(media_sync.cache, "set_if_absent", AsyncMock(return_value=True))
    monkeypatch.setattr(media_sync.cache, "refresh_if_value", AsyncMock(return_value=True))
    monkeypatch.setattr(media_sync.cache, "delete_if_value", AsyncMock(return_value=True))

    async def list_images(directory: str):
        yield image

    monkeypatch.setattr(media_sync, "list_dir", list_images)
    deduplicate = AsyncMock(
        return_value=MediaDeduplicationResult(
            images=(image,),
            groups=2,
            moved=3,
            move_failed=1,
        )
    )
    monkeypatch.setattr(media_sync, "deduplicate_category_media", deduplicate)
    monkeypatch.setattr(
        media_sync,
        "reconcile_category_media_snapshot",
        AsyncMock(
            return_value=CategoryMediaReconcileResult(
                discovered=1,
                created=1,
                changed=0,
                reactivated=0,
                deactivated=0,
                unchanged=0,
                alias_enrichment_queued=0,
            )
        ),
    )
    metrics = Mock()
    monkeypatch.setattr(media_sync, "get_metrics_sink", Mock(return_value=metrics))

    result = await media_sync.synchronize_media_catalog()

    assert_that(
        result,
        has_properties(duplicate_groups=2, duplicates_moved=3, duplicate_move_failed=1),
    )
    deduplicate.assert_awaited_once()
    assert_that(
        [(metric.name, metric.value) for metric in metrics.emit.call_args.args[0]],
        equal_to(
            [
                ("media_deduplication.groups", 2),
                ("media_deduplication.moved", 3),
                ("media_deduplication.move_failed", 1),
            ]
        ),
    )


async def test_lease_heartbeat_refreshes_before_ttl_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_calls: asyncio.Queue[float] = asyncio.Queue()

    async def controlled_sleep(seconds: float) -> None:
        sleep_calls.put_nowait(seconds)

    ensure_lease = AsyncMock(side_effect=media_sync.MediaSyncLeaseLost)
    heartbeat = asyncio.create_task(
        media_sync._maintain_media_sync_lease(
            ensure_lease=ensure_lease,
            lease_ttl=timedelta(minutes=30),
            lease_sleep=controlled_sleep,
        )
    )

    assert await asyncio.wait_for(sleep_calls.get(), timeout=1) == 600
    await asyncio.wait_for(heartbeat, timeout=1)
    ensure_lease.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("mime_type", "size", "expected_media_type"),
    [
        ("image/png", None, TelegramMediaType.photo),
        ("image/jpeg", None, TelegramMediaType.photo),
        ("image/gif", None, TelegramMediaType.animation),
        ("video/mp4", media_sync.MAX_TELEGRAM_VIDEO_URL_SIZE_BYTES, TelegramMediaType.video),
    ],
)
def test_category_media_source_classifies_supported_media(
    mime_type: str,
    size: int | None,
    expected_media_type: TelegramMediaType,
) -> None:
    source = media_sync._category_media_source(_image("day/media", mime_type=mime_type, size=size))

    assert source is not None
    assert_that(source.mime_type, equal_to(mime_type))
    assert_that(source.telegram_media_type, same_instance(expected_media_type))


@pytest.mark.parametrize(
    ("mime_type", "size", "log_fragment"),
    [
        ("video/webm", 1, "unsupported media"),
        ("video/mp4", None, "unknown size"),
        ("video/mp4", media_sync.MAX_TELEGRAM_VIDEO_URL_SIZE_BYTES + 1, "exceeding Telegram HTTP URL limit"),
    ],
)
def test_category_media_source_skips_unsupported_video_with_diagnostic_log(
    mime_type: str,
    size: int | None,
    log_fragment: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        source = media_sync._category_media_source(_image("day/video", mime_type=mime_type, size=size))

    assert_that(source, equal_to(None))
    assert log_fragment in caplog.text
    assert "day/video" in caplog.text


@pytest.mark.parametrize("interval", [timedelta(0), timedelta(seconds=-1)])
async def test_runner_rejects_non_positive_interval(interval: timedelta) -> None:
    with pytest.raises(ValueError, match="positive"):
        await media_sync.run_media_sync(interval=interval)


def _subscription_type(subscription_type_id: int, name: str, directory: str) -> SubscriptionType:
    now = datetime(2026, 8, 19, tzinfo=UTC)
    return SubscriptionType(
        id=subscription_type_id,
        name=name,
        time=time(13),
        s3_directory_path=directory,
        search_aliases=(),
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _image(path: str, *, mime_type: str = "image/png", size: int | None = None) -> Image:
    return Image(
        name=path.rsplit("/", maxsplit=1)[-1],
        mime_type=mime_type,
        path=path,
        source_revision=f"sha256:{path}",
        size=size,
        content_sha256="a" * 64,
    )
