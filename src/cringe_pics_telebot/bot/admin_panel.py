import asyncio
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InaccessibleMessage, Message, ReplyParameters

from cringe_pics_telebot.services.birthday_sync import BirthdaySyncSummary
from cringe_pics_telebot.services.data_sync import DataSyncSummary, synchronize_bot_data
from cringe_pics_telebot.services.manual_data_sync import claim_manual_sync
from cringe_pics_telebot.services.media_alias_enrichment_settings import MediaAliasEnrichmentSettings
from cringe_pics_telebot.services.media_sync import MediaSyncSummary

from .admin_access import IsAdministrator
from .admin_keyboards import create_admin_media_sync_keyboard, create_admin_panel_keyboard
from .admin_panel_callback_data import AdminPanelAction, AdminPanelCallbackData
from .admin_sync_status import AdminSyncStatus, edit_sync_message

ADMIN_PANEL_BUTTON = "Админ-панель"

logger = logging.getLogger(__name__)

router = Router(name="admin_panel")
router.message.filter(IsAdministrator())
router.callback_query.filter(IsAdministrator())


@router.message(Command("admin"))
@router.message(F.text == ADMIN_PANEL_BUTTON)
async def show_admin_panel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "<b>Админ-панель</b>\n\nВыберите действие.",
        reply_markup=create_admin_panel_keyboard(),
    )


@router.callback_query(AdminPanelCallbackData.filter())
async def handle_admin_panel_callback(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    alias_enrichment_settings: MediaAliasEnrichmentSettings | None = None,
) -> None:
    message = _callback_message(callback)
    if message is None or callback.data is None:
        await callback.answer("Сообщение панели недоступно.", show_alert=True)
        return

    callback_data = AdminPanelCallbackData.unpack(callback.data)
    match callback_data.action:
        case AdminPanelAction.panel:
            await state.clear()
            await message.edit_text(
                "<b>Админ-панель</b>\n\nВыберите действие.",
                reply_markup=create_admin_panel_keyboard(),
            )
            await callback.answer()
        case AdminPanelAction.synchronize_media:
            await callback.answer()
            await state.clear()
            await _synchronize_media(message, alias_enrichment_settings=alias_enrichment_settings)


async def _synchronize_media(
    message: Message,
    *,
    alias_enrichment_settings: MediaAliasEnrichmentSettings | None = None,
) -> None:
    try:
        async with claim_manual_sync(chat_id=message.chat.id, message_id=message.message_id) as active_status:
            if active_status is None:
                summary = await _run_manual_sync(message, alias_enrichment_settings=alias_enrichment_settings)
                result_text = _data_sync_summary_text(summary)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Failed to manually synchronize bot data")
        result_text = "<b>Не удалось запустить синхронизацию данных</b>\n\nПопробуйте повторить позже."
    else:
        if active_status is not None:
            reply_parameters = None
            if active_status.chat_id == message.chat.id:
                reply_parameters = ReplyParameters(
                    message_id=active_status.message_id,
                    allow_sending_without_reply=True,
                )
            await message.answer("Синхронизация уже идёт", reply_parameters=reply_parameters)
            return

    await edit_sync_message(
        message,
        result_text,
        reply_markup=create_admin_media_sync_keyboard(),
    )


async def _run_manual_sync(
    message: Message,
    *,
    alias_enrichment_settings: MediaAliasEnrichmentSettings | None,
) -> DataSyncSummary:
    bot = message.bot
    if bot is None:
        raise RuntimeError("Message is not bound to a bot")

    status = AdminSyncStatus(message)
    publisher = asyncio.create_task(status.publish())
    try:
        return await synchronize_bot_data(
            bot,
            alias_enrichment_settings=alias_enrichment_settings,
            report_media_progress=status.report_media,
            report_profiles_start=status.start_profiles,
        )
    finally:
        status.stop()
        await publisher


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


def _callback_message(callback: CallbackQuery) -> Message | None:
    if callback.message is None or isinstance(callback.message, InaccessibleMessage):
        return None
    return callback.message
