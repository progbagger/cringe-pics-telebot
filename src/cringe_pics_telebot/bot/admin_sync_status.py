import asyncio
from html import escape
from time import monotonic

from aiogram.types import InlineKeyboardMarkup, Message

from cringe_pics_telebot.services.media_sync import MediaSyncSummary
from cringe_pics_telebot.services.media_sync_progress import MediaSyncOperation, MediaSyncProgress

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


class AdminSyncStatus:
    def __init__(self, message: Message) -> None:
        self._message = message
        self._media: MediaSyncProgress | None = None
        self._media_summary: MediaSyncSummary | None = None
        self._profiles_started = False
        self._stopped = False
        self._changed = asyncio.Event()
        self._changed.set()

    def report_media(self, progress: MediaSyncProgress) -> None:
        self._media = progress
        self._changed.set()

    def start_profiles(self, media_summary: MediaSyncSummary | None) -> None:
        self._profiles_started = True
        self._media_summary = media_summary
        self._changed.set()

    def stop(self) -> None:
        self._stopped = True
        self._changed.set()

    async def publish(self) -> None:
        last_text = ""
        next_edit_at = monotonic()
        while not self._stopped:
            await self._changed.wait()
            delay = next_edit_at - monotonic()
            if delay > 0 and not self._stopped:
                await asyncio.sleep(delay)
            if self._stopped:
                return

            self._changed.clear()
            text = self._text()
            if text == last_text:
                continue

            next_edit_at = monotonic() + _EDIT_INTERVAL
            if await edit_sync_message(self._message, text):
                last_text = text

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
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    try:
        async with asyncio.timeout(_EDIT_TIMEOUT):
            await message.edit_text(text, reply_markup=reply_markup)
    except Exception:
        return False
    return True
