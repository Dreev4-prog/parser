import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from aiogram.types import CallbackQuery, Message, Update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import bot as ui
import promo_posts as promo
import radar_control as control
from models import AppSetting, PromoPost, PromoRun


def test_switch_persists_and_cancels_active_work(monkeypatch):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(AppSetting.__table__.create)
        monkeypatch.setattr(control, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(control, "_lock", asyncio.Lock())
        monkeypatch.setattr(control, "_changed", asyncio.Event())
        monkeypatch.setattr(control, "_checked_at", float("-inf"))
        monkeypatch.setattr(control, "POLL_SECONDS", 0.05)
        started = asyncio.Queue()
        stopped = asyncio.Queue()

        async def work():
            await started.put(True)
            try:
                await asyncio.Future()
            finally:
                await stopped.put(True)

        supervisor = asyncio.create_task(control.run_radar_when_enabled(work))
        try:
            assert not await control.radar_enabled()
            assert started.empty()
            await control.set_radar_enabled(True)
            await asyncio.wait_for(started.get(), 1)
            # Simulate a new process reading the persisted value.
            monkeypatch.setattr(control, "_checked_at", float("-inf"))
            assert await control.radar_enabled()
            await control.set_radar_enabled(False)
            await asyncio.wait_for(stopped.get(), 1)
            monkeypatch.setattr(control, "_checked_at", float("-inf"))
            assert not await control.radar_enabled()
            await control.set_radar_enabled(True)
            await asyncio.wait_for(started.get(), 1)
        finally:
            supervisor.cancel()
            await asyncio.gather(supervisor, return_exceptions=True)
            await engine.dispose()

    asyncio.run(scenario())


def test_disabled_radar_blocks_old_buttons_and_slash_command(monkeypatch):
    async def scenario():
        monkeypatch.setattr(ui, "radar_enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(ui, "get_user_language", AsyncMock(return_value="en"))
        monkeypatch.setattr(ui, "_radar_home_text", AsyncMock(side_effect=AssertionError("Radar query")))
        monkeypatch.setattr(ui, "ADMIN_IDS", set())
        client = ui.LocalizedBot("123:TEST")
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(client.session, "make_request", send)
        user = {"id": 123, "is_bot": False, "first_name": "Test"}
        source = {
            "message_id": 7, "date": datetime.now(timezone.utc),
            "chat": {"id": 123, "type": "private"},
        }
        old_menu = Message(**source, reply_markup=ui.main_keyboard())
        click = CallbackQuery(id="1", from_user=user, chat_instance="1", data="radar_home", message=old_menu)
        try:
            await ui.dp.feed_update(client, Update(update_id=1, callback_query=click))
            calls = [call.args[1] for call in send.await_args_list]
            assert isinstance(calls[0], AnswerCallbackQuery)
            assert calls[0].text == "DT Radar is turned off."
            assert isinstance(calls[1], EditMessageReplyMarkup)
            actions = [btn.callback_data for row in calls[1].reply_markup.inline_keyboard for btn in row]
            assert "radar_home" not in actions and "start_scan" in actions
            command = Message(**source, from_user=user, text="/radar")
            await ui.dp.feed_update(client, Update(update_id=2, message=command))
            assert isinstance(send.await_args.args[1], SendMessage)
            assert send.await_args.args[1].text == "DT Radar is turned off."
            ui._radar_home_text.assert_not_called()
            for access_active, trial_remaining in ((True, 0), (False, 2), (False, 0)):
                markup = ui.main_keyboard(access_active=access_active, trial_remaining=trial_remaining)
                await client.send_message(123, "menu", reply_markup=markup)
                actions = [
                    btn.callback_data for row in send.await_args.args[1].reply_markup.inline_keyboard for btn in row
                ]
                assert "radar_home" not in actions and "start_scan" in actions
            assert all(c.command != "radar" for c in ui.user_commands_for_language("en", radar_active=False))
            assert any(c.command == "radar" for c in ui.user_commands_for_language("en", radar_active=True))
        finally:
            await client.session.close()

    asyncio.run(scenario())


def test_only_admin_can_enable_radar_from_the_menu(monkeypatch):
    async def scenario():
        monkeypatch.setattr(ui, "ADMIN_IDS", {99})
        monkeypatch.setattr(ui, "radar_enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(ui, "get_user_language", AsyncMock(return_value="ru"))
        monkeypatch.setattr(ui, "touch_user", AsyncMock())
        monkeypatch.setattr(ui, "set_radar_enabled", AsyncMock())
        monkeypatch.setattr(ui, "setup_bot_commands", AsyncMock())
        monkeypatch.setattr(ui, "_show_admin_radar_control", AsyncMock())
        client = Bot("123:TEST")
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(client.session, "make_request", send)
        try:
            for uid in (12, 99):
                callback = CallbackQuery(
                    id=str(uid), from_user={"id": uid, "is_bot": False, "first_name": "Test"},
                    chat_instance=str(uid), data="adminradarcontrol:on",
                    message=Message(message_id=1, date=datetime.now(timezone.utc),
                                    chat={"id": uid, "type": "private"}, text="DT Radar"),
                )
                await ui.dp.feed_update(client, Update(update_id=uid, callback_query=callback))
                if uid == 12:
                    ui.set_radar_enabled.assert_not_called()
            ui.set_radar_enabled.assert_awaited_once_with(True)
            ui.setup_bot_commands.assert_awaited_once()
        finally:
            await client.session.close()

    monkeypatch.setattr(ui, "allowed", lambda _: True)
    asyncio.run(scenario())


def test_cancelling_autoscan_stops_the_inflight_category():
    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def category():
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        parent = asyncio.create_task(ui._radar_autoscan_run_category_controlled(category(), category_name="test"))
        await asyncio.wait_for(started.wait(), timeout=1)
        parent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await parent
        assert stopped.is_set()

    asyncio.run(scenario())


def test_disabling_radar_skips_its_promo_and_keeps_parser_promo(monkeypatch):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            for table in (AppSetting.__table__, PromoPost.__table__, PromoRun.__table__):
                await connection.run_sync(table.create)
        monkeypatch.setattr(promo, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
        try:
            base = datetime(2026, 11, 14, 7)
            await promo.initialize_promotions(base)
            await promo.create_due_runs(base.replace(hour=9), radar_active=False)
            assert await promo.claim_run("test", base.replace(hour=9)) is not None
            await promo.create_due_runs(base.replace(hour=14), radar_active=False)
            assert await promo.claim_run("test", base.replace(hour=14)) is None
            await promo.create_due_runs(base.replace(hour=14), radar_active=True)
            assert await promo.claim_run("test", base.replace(hour=14)) is not None
        finally:
            await engine.dispose()

    asyncio.run(scenario())
