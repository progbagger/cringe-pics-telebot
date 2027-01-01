import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InaccessibleMessage, Message, ReplyParameters

from cringe_pics_telebot.repositories.redis.data_sync_status import DataSyncChat
from cringe_pics_telebot.services.data_sync_lease import wait_for_status_message
from cringe_pics_telebot.services.media_alias_enrichment_settings import MediaAliasEnrichmentSettings

from .admin_access import IsAdministrator
from .admin_keyboards import create_admin_media_sync_keyboard, create_admin_panel_keyboard
from .admin_panel_callback_data import AdminPanelAction, AdminPanelCallbackData
from .admin_sync_status import SYNC_ERROR_TEXT, edit_sync_message, synchronize_with_status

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
    bot = message.bot
    if bot is None:
        raise RuntimeError("Message is not bound to a bot")

    chat = DataSyncChat(message.chat.id, message.message_thread_id if message.is_topic_message else None)
    try:
        active_token = await synchronize_with_status(
            bot,
            origin=(chat, message.message_id),
            alias_enrichment_settings=alias_enrichment_settings,
        )
    except Exception:
        logger.exception("Failed to manually synchronize bot data")
        await edit_sync_message(
            bot,
            chat.chat_id,
            message.message_id,
            SYNC_ERROR_TEXT,
            reply_markup=create_admin_media_sync_keyboard(),
        )
        return

    if active_token is not None:
        try:
            status_id = await wait_for_status_message(active_token, chat)
        except Exception:
            logger.exception("Failed to find the running data sync status message")
            status_id = None

        reply = ReplyParameters(message_id=status_id, allow_sending_without_reply=True) if status_id else None
        await message.answer("Синхронизация уже идёт", reply_parameters=reply)


def _callback_message(callback: CallbackQuery) -> Message | None:
    if callback.message is None or isinstance(callback.message, InaccessibleMessage):
        return None
    return callback.message
