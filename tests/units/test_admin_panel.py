import asyncio
import logging
from contextlib import nullcontext
from unittest.mock import AsyncMock

import pytest

from cringe_pics_telebot.bot import admin_panel
from cringe_pics_telebot.bot.admin_panel import _birthday_sync_summary_text, _media_sync_summary_text
from cringe_pics_telebot.services.birthday_sync import BirthdaySyncSummary
from cringe_pics_telebot.services.media_sync import MediaSyncSummary


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (
            MediaSyncSummary(
                acquired=True,
                categories=2,
                discovered=3,
                created=2,
                changed=1,
                reactivated=1,
                deactivated=1,
                alias_enrichment_queued=2,
                duplicate_groups=2,
                duplicates_moved=3,
                duplicate_move_failed=1,
            ),
            "<b>Синхронизация медиа завершена</b>\n\n"
            "Обработано категорий: <b>2</b>\n"
            "Категорий с ошибками: <b>0</b>\n"
            "Найдено медиа: <b>3</b>\n"
            "Создано записей: <b>2</b>\n"
            "Изменено записей: <b>1</b>\n"
            "Повторно активировано медиа: <b>1</b>\n"
            "Деактивировано отсутствующее медиа: <b>1</b>\n"
            "Найдено групп дубликатов: <b>2</b>\n"
            "Перемещено дубликатов: <b>3</b>\n"
            "Ошибок перемещения дубликатов: <b>1</b>\n"
            "Поставлено заданий на алиасы: <b>2</b>",
        ),
        (
            MediaSyncSummary(acquired=True, categories=1, failed=1, discovered=2, created=1),
            "<b>Синхронизация медиа завершена частично</b>\n\n"
            "Обработано категорий: <b>1</b>\n"
            "Категорий с ошибками: <b>1</b>\n"
            "Найдено медиа: <b>2</b>\n"
            "Создано записей: <b>1</b>\n"
            "Изменено записей: <b>0</b>\n"
            "Повторно активировано медиа: <b>0</b>\n"
            "Деактивировано отсутствующее медиа: <b>0</b>\n"
            "Найдено групп дубликатов: <b>0</b>\n"
            "Перемещено дубликатов: <b>0</b>\n"
            "Ошибок перемещения дубликатов: <b>0</b>\n"
            "Поставлено заданий на алиасы: <b>0</b>",
        ),
        (
            MediaSyncSummary(acquired=False),
            "<b>Синхронизация медиа уже выполняется</b>\n\nНовый запуск не начат.",
        ),
    ],
    ids=("success", "partial", "occupied"),
)
def test_media_sync_summary_text(summary: MediaSyncSummary, expected: str) -> None:
    assert _media_sync_summary_text(summary) == expected


@pytest.mark.parametrize(
    ("summary", "expected_heading"),
    [
        (BirthdaySyncSummary(acquired=False), "Синхронизация профилей уже выполняется"),
        (
            BirthdaySyncSummary(acquired=True, completed=True, considered=2, unchanged=1, missing=1),
            "Синхронизация профилей завершена",
        ),
        (
            BirthdaySyncSummary(acquired=True, completed=False, considered=2, failed=1),
            "Синхронизация профилей завершена частично",
        ),
    ],
)
def test_birthday_sync_summary_text(summary: BirthdaySyncSummary, expected_heading: str) -> None:
    assert expected_heading in _birthday_sync_summary_text(summary)


async def test_manual_media_sync_logs_unexpected_error_and_shows_safe_message(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = AsyncMock()
    synchronize = AsyncMock(side_effect=RuntimeError("sensitive details"))
    monkeypatch.setattr(admin_panel, "synchronize_bot_data", synchronize)
    monkeypatch.setattr(admin_panel, "claim_manual_sync", lambda **_: nullcontext())

    with caplog.at_level(logging.ERROR, logger=admin_panel.__name__):
        await admin_panel._synchronize_media(message)

    synchronize.assert_awaited_once()
    assert message.edit_text.await_args_list[-1].args[0] == (
        "<b>Не удалось запустить синхронизацию данных</b>\n\nПопробуйте повторить позже."
    )
    assert any(record.exc_info is not None for record in caplog.records)


async def test_manual_media_sync_propagates_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    message = AsyncMock()
    synchronize = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(admin_panel, "synchronize_bot_data", synchronize)
    monkeypatch.setattr(admin_panel, "claim_manual_sync", lambda **_: nullcontext())

    with pytest.raises(asyncio.CancelledError):
        await admin_panel._synchronize_media(message)

    synchronize.assert_awaited_once()
    assert all(call.kwargs.get("reply_markup") is None for call in message.edit_text.await_args_list)
