import asyncio
import logging
from contextlib import suppress
from html import escape

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from cringe_pics_telebot.repositories.redis.data_sync_status import (
    DataSyncChat,
    list_status_messages,
    save_status_message,
)
from cringe_pics_telebot.services.birthday_sync import BirthdaySyncSummary
from cringe_pics_telebot.services.data_sync import DataSyncSummary, synchronize_bot_data
from cringe_pics_telebot.services.data_sync_lease import claim_data_sync
from cringe_pics_telebot.services.media_alias_enrichment_settings import MediaAliasEnrichmentSettings
from cringe_pics_telebot.services.media_sync import MediaSyncSummary
from cringe_pics_telebot.services.media_sync_progress import MediaSyncOperation, MediaSyncProgress

from .admin_keyboards import create_admin_media_sync_keyboard

logger = logging.getLogger(__name__)

SYNC_ERROR_TEXT = "<b>Не удалось запустить синхронизацию данных</b>\n\nПопробуйте повторить позже."

_EDIT_INTERVAL = 1.0
_EDIT_TIMEOUT = 3.0

_OPERATION_LABELS = {
    MediaSyncOperation.list_files: "чтение папки",
    MediaSyncOperation.download: "скачивание для поиска дубликатов",
    MediaSyncOperation.analyze: "анализ дубликатов",
    MediaSyncOperation.move_duplicates: "перемещение дубликатов",
    MediaSyncOperation.identify_content: "определение содержимого файлов",
    MediaSyncOperation.save_catalog: "сохранение каталога",
}

_COUNT_LABELS = {
    MediaSyncOperation.download: "Скачано для поиска дубликатов",
    MediaSyncOperation.move_duplicates: "Обработано дубликатов для перемещения",
    MediaSyncOperation.identify_content: "Рассмотрено для определения содержимого",
}


async def synchronize_with_status(
    bot: Bot,
    *,
    alias_enrichment_settings: MediaAliasEnrichmentSettings | None = None,
    origin: tuple[DataSyncChat, int] | None = None,
) -> str | None:
    status = None
    try:
        async with claim_data_sync() as claim:
            if not claim.acquired:
                if origin is None:
                    logger.info("Skipped scheduled data sync because another run is active")
                return claim.token

            status = _AdminSyncStatus(bot, claim.token, origin)
            if origin is not None:
                chat, message_id = origin
                await _register_status_message(claim.token, chat, message_id)

            publisher = asyncio.create_task(status.publish())
            try:
                summary = await synchronize_bot_data(
                    bot,
                    alias_enrichment_settings=alias_enrichment_settings,
                    report_media_progress=status.report_media,
                    report_profiles_start=status.start_profiles,
                )
                result_text = _data_sync_summary_text(summary)
            finally:
                status.stop()
                await publisher
    except Exception:
        if status is None:
            raise
        logger.exception("Failed to synchronize bot data")
        result_text = SYNC_ERROR_TEXT

    await status.publish_text(result_text, reply_markup=create_admin_media_sync_keyboard())
    return None


class _AdminSyncStatus:
    def __init__(self, bot: Bot, token: str, origin: tuple[DataSyncChat, int] | None) -> None:
        self._bot = bot
        self._token = token
        self._messages: dict[DataSyncChat, int] = {}
        if origin is not None:
            chat, message_id = origin
            self._messages[chat] = message_id
        self._last_text: dict[DataSyncChat, str] = {}
        self._media: MediaSyncProgress | None = None
        self._media_summary: MediaSyncSummary | None = None
        self._profiles_started = False
        self._stopped = asyncio.Event()

    def report_media(self, progress: MediaSyncProgress) -> None:
        self._media = progress

    def start_profiles(self, media_summary: MediaSyncSummary | None) -> None:
        self._profiles_started = True
        self._media_summary = media_summary

    def stop(self) -> None:
        self._stopped.set()

    async def publish(self) -> None:
        while not self._stopped.is_set():
            await self.publish_text(self._text())
            with suppress(TimeoutError):
                async with asyncio.timeout(_EDIT_INTERVAL):
                    await self._stopped.wait()

    async def publish_text(self, text: str, *, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        try:
            async with asyncio.timeout(_EDIT_TIMEOUT):
                targets = await list_status_messages(self._token)
        except Exception:
            logger.exception("Failed to load data sync status messages")
            targets = {}

        for chat in self._messages:
            targets.setdefault(chat, 0)

        await asyncio.gather(
            *(self._publish_to_chat(chat, message_id, text, reply_markup) for chat, message_id in targets.items())
        )

    async def _publish_to_chat(
        self,
        chat: DataSyncChat,
        registered_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None,
    ) -> None:
        message_id = registered_id or self._messages.get(chat)
        if message_id is None:
            try:
                async with asyncio.timeout(_EDIT_TIMEOUT):
                    sent = await self._bot.send_message(
                        chat.chat_id,
                        text,
                        message_thread_id=chat.thread_id,
                        reply_markup=reply_markup,
                    )
            except Exception:
                return
            message_id = sent.message_id
            self._last_text[chat] = text

        self._messages[chat] = message_id
        if not registered_id:
            await _register_status_message(self._token, chat, message_id)

        if self._last_text.get(chat) == text:
            return
        if await edit_sync_message(self._bot, chat.chat_id, message_id, text, reply_markup=reply_markup):
            self._last_text[chat] = text

    def _text(self) -> str:
        lines = [f"<b>Синхронизация медиа — этап 1 из 2 — {self._media_state()}</b>"]
        media = self._media
        if media is not None:
            lines.append(f"Обработано категорий: {media.categories_processed} из {media.categories_total}")
            if not self._profiles_started and media.category_name is not None and media.operation is not None:
                lines.append(f"Сейчас: «{escape(media.category_name)}» · {_OPERATION_LABELS[media.operation]}")
            for operation, count in media.counts:
                lines.append(f"{_COUNT_LABELS[operation]}: {count.processed} из {count.total}")
        elif not self._profiles_started:
            lines.append("Подготовка…")

        if self._profiles_started:
            lines.extend(("", "<b>Синхронизация профилей — этап 2 из 2 — в процессе</b>"))

        return "\n".join(lines)

    def _media_state(self) -> str:
        if not self._profiles_started:
            return "в процессе"
        if self._media_summary is None:
            return "ошибка"
        if not self._media_summary.acquired:
            return "уже выполняется"
        if self._media_summary.failed:
            return "завершено частично"
        return "завершено"


async def edit_sync_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    try:
        async with asyncio.timeout(_EDIT_TIMEOUT):
            await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)
    except Exception:
        return False
    return True


async def _register_status_message(token: str, chat: DataSyncChat, message_id: int) -> None:
    try:
        async with asyncio.timeout(_EDIT_TIMEOUT):
            await save_status_message(token, chat, message_id)
    except Exception:
        logger.exception("Failed to register data sync status message")


def _data_sync_summary_text(summary: DataSyncSummary) -> str:
    media_text = (
        _media_sync_summary_text(summary.media)
        if summary.media is not None
        else "<b>Синхронизация медиа не выполнена</b>\n\nЭтап завершился ошибкой."
    )
    profiles_text = (
        _birthday_sync_summary_text(summary.profiles)
        if summary.profiles is not None
        else "<b>Синхронизация профилей не выполнена</b>\n\nЭтап завершился ошибкой."
    )
    return f"{media_text}\n\n{profiles_text}"


def _media_sync_summary_text(summary: MediaSyncSummary) -> str:
    if not summary.acquired:
        return "<b>Синхронизация медиа уже выполняется</b>\n\nНовый запуск не начат."

    status = "завершена частично" if summary.failed else "завершена"
    return (
        f"<b>Синхронизация медиа {status}</b>\n\n"
        f"Обработано категорий: <b>{summary.categories}</b>\n"
        f"Категорий с ошибками: <b>{summary.failed}</b>\n"
        f"Найдено медиа: <b>{summary.discovered}</b>\n"
        f"Создано записей: <b>{summary.created}</b>\n"
        f"Изменено записей: <b>{summary.changed}</b>\n"
        f"Повторно активировано медиа: <b>{summary.reactivated}</b>\n"
        f"Деактивировано отсутствующее медиа: <b>{summary.deactivated}</b>\n"
        f"Найдено групп дубликатов: <b>{summary.duplicate_groups}</b>\n"
        f"Перемещено дубликатов: <b>{summary.duplicates_moved}</b>\n"
        f"Ошибок перемещения дубликатов: <b>{summary.duplicate_move_failed}</b>\n"
        f"Поставлено заданий на алиасы: <b>{summary.alias_enrichment_queued}</b>"
    )


def _birthday_sync_summary_text(summary: BirthdaySyncSummary) -> str:
    if not summary.acquired:
        return "<b>Синхронизация профилей уже выполняется</b>\n\nНовый запуск не начат."

    status = "завершена" if summary.completed and not summary.failed else "завершена частично"
    return (
        f"<b>Синхронизация профилей {status}</b>\n\n"
        f"Рассмотрено пользователей: <b>{summary.considered}</b>\n"
        f"Получено дат из Telegram: <b>{summary.telegram_birthdates}</b>\n"
        f"Создано дат: <b>{summary.created}</b>\n"
        f"Обновлено дат: <b>{summary.updated}</b>\n"
        f"Очищено дат: <b>{summary.cleared}</b>\n"
        f"Без изменений: <b>{summary.unchanged}</b>\n"
        f"Пропущено ручных значений: <b>{summary.manual_skipped}</b>\n"
        f"Профилей без даты: <b>{summary.missing}</b>\n"
        f"Пользователей с ошибками: <b>{summary.failed}</b>"
    )
