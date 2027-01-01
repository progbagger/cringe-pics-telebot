import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import timedelta
from time import monotonic

from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import Message

from cringe_pics_telebot.bot.media import (
    MediaDeliveryReceipt,
    get_message_content_type,
    get_message_media_file_ids,
)
from cringe_pics_telebot.repositories import redis as cache
from cringe_pics_telebot.repositories.media_storage import download_file, get_download_urls
from cringe_pics_telebot.repositories.postgres import (
    CategoryMedia,
    TelegramMediaType,
    get_category_media,
    invalidate_category_media_file_id,
    materialize_category_media,
    transaction,
)
from cringe_pics_telebot.repositories.postgres.entities.category_media import MediaMaterialization
from cringe_pics_telebot.repositories.postgres.media_storage import (
    cache_content_materialization,
)
from cringe_pics_telebot.services.random_image import CachedMedia, DeliverableMedia, LinkedMedia, UploadMedia

logger = logging.getLogger(__name__)

MATERIALIZATION_LEASE_TTL = timedelta(seconds=30)
MATERIALIZATION_WAIT_TIMEOUT = timedelta(seconds=30)
MATERIALIZATION_POLL_INTERVAL = 0.1
FALLBACK_DOWNLOAD_TIMEOUT = timedelta(seconds=15)
FALLBACK_UPLOAD_TIMEOUT = timedelta(seconds=60)
MAX_TELEGRAM_PHOTO_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TELEGRAM_ANIMATION_OR_VIDEO_UPLOAD_BYTES = 50 * 1024 * 1024

URL_FETCH_REJECTIONS = (
    "failed to get http url content",
    "wrong type of the web page content",
    "webpage_curl_failed",
)

type MediaSender = Callable[[DeliverableMedia], Awaitable[MediaDeliveryReceipt]]
type Sleep = Callable[[float], Awaitable[None]]
type Clock = Callable[[], float]


async def deliver_category_media(
    media: CategoryMedia,
    *,
    send: MediaSender,
    lease_ttl: timedelta = MATERIALIZATION_LEASE_TTL,
    wait_timeout: timedelta = MATERIALIZATION_WAIT_TIMEOUT,
    poll_interval: float = MATERIALIZATION_POLL_INTERVAL,
    sleep: Sleep = asyncio.sleep,
    clock: Clock = monotonic,
) -> Message:
    if lease_ttl.total_seconds() <= 0 or wait_timeout.total_seconds() <= 0 or poll_interval <= 0:
        raise ValueError("Media materialization timings must be positive")

    current = media
    recovered_invalid_file_id = False
    deadline = clock() + wait_timeout.total_seconds()
    while True:
        _ensure_same_active_revision(current, expected=media)
        if current.telegram_file_id is not None:
            try:
                receipt = await send(_cached_media(current))
                return receipt.message
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if recovered_invalid_file_id or not _is_invalid_file_id_error(error):
                    if is_media_rejection(error):
                        raise MediaCandidateError(type(error).__name__) from None
                    raise
                async with transaction():
                    invalidated = await invalidate_category_media_file_id(
                        media_id=current.id,
                        telegram_file_id=current.telegram_file_id,
                    )
                current = invalidated or await _get_current_media(current.id)
                recovered_invalid_file_id = True
                continue

        lease_token = secrets.token_urlsafe(24)
        acquired = await cache.set_if_absent(
            key=_materialization_lease_key(current),
            value=lease_token,
            cls=str,
            ttl=lease_ttl,
        )
        if acquired:
            return await _materialize_as_lease_owner(current, send=send, lease_token=lease_token)

        remaining = deadline - clock()
        if remaining <= 0:
            raise MediaMaterializationTimeout(current.id)
        await sleep(min(poll_interval, remaining))
        current = await _get_current_media(current.id)


async def _materialize_as_lease_owner(
    media: CategoryMedia,
    *,
    send: MediaSender,
    lease_token: str,
) -> Message:
    lease_key = _materialization_lease_key(media)
    try:
        try:
            download_url, *_ = await get_download_urls([media.source_path])
        except Exception as error:
            raise MediaDownloadUrlError(type(error).__name__) from None
        if download_url is None:
            raise MediaDownloadUrlError("MediaDownloadUrlError")
        try:
            receipt = await _send_url_or_upload(media, download_url, send=send, lease_key=lease_key, token=lease_token)
        except TelegramBadRequest as error:
            if is_media_rejection(error):
                raise MediaCandidateError(type(error).__name__) from None
            raise

        await _materialize_delivered_media(media, receipt=receipt)
        return receipt.message
    finally:
        try:
            await cache.delete_if_value(key=lease_key, value=lease_token, cls=str)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to release media materialization lease for media %d", media.id)


async def _send_url_or_upload(
    media: CategoryMedia, download_url: str, *, send: MediaSender, lease_key: str, token: str
) -> MediaDeliveryReceipt:
    try:
        return await send(_linked_media(media, download_url))
    except TelegramBadRequest as error:
        if not any(reason in error.message.casefold() for reason in URL_FETCH_REJECTIONS):
            raise

    await _refresh_upload_lease(media.id, lease_key=lease_key, token=token, timeout=FALLBACK_DOWNLOAD_TIMEOUT)
    logger.info("Telegram could not fetch media URL; uploading file media_id=%d", media.id)
    max_bytes = (
        MAX_TELEGRAM_PHOTO_UPLOAD_BYTES
        if media.telegram_media_type is TelegramMediaType.photo
        else MAX_TELEGRAM_ANIMATION_OR_VIDEO_UPLOAD_BYTES
    )
    try:
        downloaded = await download_file(
            path=media.source_path,
            expected_revision=media.source_revision,
            max_bytes=max_bytes,
            timeout=FALLBACK_DOWNLOAD_TIMEOUT,
        )
    except Exception as error:
        raise MediaCandidateError(type(error).__name__) from None
    if not downloaded.content:
        raise MediaCandidateError("EmptyMediaDownload")

    _ensure_same_active_revision(await _get_current_media(media.id), expected=media)
    await _refresh_upload_lease(media.id, lease_key=lease_key, token=token, timeout=FALLBACK_UPLOAD_TIMEOUT)
    upload = UploadMedia(
        name=media.name,
        mime_type=media.mime_type,
        path=media.source_path,
        source_revision=media.source_revision,
        content=downloaded.content,
    )
    try:
        async with asyncio.timeout(FALLBACK_UPLOAD_TIMEOUT.total_seconds()):
            return await send(upload)
    except TelegramEntityTooLarge as error:
        raise MediaCandidateError(type(error).__name__) from None


async def _refresh_upload_lease(media_id: int, *, lease_key: str, token: str, timeout: timedelta) -> None:
    refreshed = await cache.refresh_if_value(
        key=lease_key, value=token, cls=str, ttl=timeout + MATERIALIZATION_LEASE_TTL
    )
    if not refreshed:
        raise MediaMaterializationTimeout(media_id)


async def _materialize_delivered_media(media: CategoryMedia, *, receipt: MediaDeliveryReceipt) -> None:
    try:
        telegram_file_id, telegram_file_unique_id = get_message_media_file_ids(
            receipt.message,
            expected_type=media.telegram_media_type,
        )
        async with transaction():
            materialized = await materialize_category_media(
                media_id=media.id,
                source_revision=media.source_revision,
                telegram_file_id=telegram_file_id,
                telegram_file_unique_id=telegram_file_unique_id,
            )
            if materialized is not None and materialized.content_sha256 is not None:
                assert materialized.materialized_at is not None
                await cache_content_materialization(
                    digest=materialized.content_sha256,
                    media_type=materialized.telegram_media_type,
                    value=MediaMaterialization(telegram_file_id, telegram_file_unique_id, materialized.materialized_at),
                    media_id=materialized.id,
                )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        fields = ",".join(_present_media_fields(receipt.message)) or "none"
        logger.error(
            "Failed to materialize delivered media media_id=%d source_path=%s expected_media_type=%s "
            "bot_api_method=%s message_id=%d content_type=%s present_media_fields=%s error_type=%s",
            media.id,
            media.source_path,
            media.telegram_media_type.value,
            receipt.bot_api_method,
            receipt.message.message_id,
            get_message_content_type(receipt.message),
            fields,
            type(error).__name__,
        )


def _present_media_fields(message: Message) -> tuple[str, ...]:
    return tuple(field for field in ("photo", "animation", "video", "document") if getattr(message, field) is not None)


async def _get_current_media(media_id: int) -> CategoryMedia:
    current = await get_category_media(media_id)
    if current is None:
        raise MediaUnavailableError(media_id)
    return current


def _ensure_same_active_revision(current: CategoryMedia, *, expected: CategoryMedia) -> None:
    if (
        not current.is_active
        or current.source_revision != expected.source_revision
        or current.source_namespace != expected.source_namespace
    ):
        raise MediaUnavailableError(current.id)


def _materialization_lease_key(media: CategoryMedia) -> str:
    return f"media-materialization:{media.source_namespace}:{media.id}:{media.source_revision}"


def _cached_media(media: CategoryMedia) -> CachedMedia:
    assert media.telegram_file_id is not None
    return CachedMedia(
        name=media.name,
        mime_type=media.mime_type,
        path=media.source_path,
        source_revision=media.source_revision,
        id=media.telegram_file_id,
    )


def _linked_media(media: CategoryMedia, url: str) -> LinkedMedia:
    return LinkedMedia(
        name=media.name,
        mime_type=media.mime_type,
        path=media.source_path,
        source_revision=media.source_revision,
        url=url,
    )


def _is_invalid_file_id_error(error: Exception) -> bool:
    if not isinstance(error, TelegramBadRequest):
        return False
    message = error.message.casefold()
    return "wrong file identifier" in message or "wrong remote file identifier" in message


def is_media_rejection(error: Exception) -> bool:
    if not isinstance(error, TelegramBadRequest):
        return False
    message = error.message.casefold()
    return any(
        reason in message
        for reason in (
            "wrong file identifier",
            "wrong remote file identifier",
            *URL_FETCH_REJECTIONS,
            "image_process_failed",
            "photo_invalid_dimensions",
            "video_content_type_invalid",
            "failed to process video",
            "file is too big",
        )
    )


class MediaDeliveryError(RuntimeError): ...


class MediaUnavailableError(MediaDeliveryError): ...


class MediaCandidateError(MediaDeliveryError):
    """A failure before a successful send which replacing the candidate may fix."""

    def __init__(self, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(error_type)


class MediaDownloadUrlError(MediaCandidateError): ...


class MediaMaterializationTimeout(MediaDeliveryError): ...
