import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import bot as ui
import commerce
from i18n import translate_text
from models import (
    Base, BotUser, ReferralInvite, ReferralScanCampaign, ReferralScanInvite,
    ScanListing, UserScan, UserSettings,
)


class CampaignClock(datetime):
    now = datetime(2026, 11, 16, 12)

    @classmethod
    def utcnow(cls):
        return cls.now


@asynccontextmanager
async def campaign_database(monkeypatch):
    tables = (
        commerce.AppSetting, BotUser, ReferralInvite, ReferralScanCampaign, ReferralScanInvite,
        ScanListing, UserScan, UserSettings,
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in tables])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(CampaignClock, "now", datetime(2026, 11, 16, 12))
    monkeypatch.setattr(commerce, "datetime", CampaignClock)
    monkeypatch.setattr(commerce, "SessionLocal", sessions)
    for name in ("_activity_guard", "_referral_campaign_lock", "_referral_settlement_lock"):
        monkeypatch.setattr(commerce, name, asyncio.Lock())
    monkeypatch.setattr(commerce, "_activity_write_cache", {})
    monkeypatch.setattr(commerce, "_access_cache", {})
    monkeypatch.setattr(commerce, "_banned_users", set())
    try:
        yield sessions
    finally:
        await engine.dispose()


async def join(user_id, inviter=None):
    await commerce.touch_user(SimpleNamespace(id=user_id), force=True, referral_referrer_id=inviter)


async def save_scan(sessions, user_id, *, status="done", confirmed=True, finished_at=None):
    async with sessions() as session:
        session.add(UserScan(
            job_uid=uuid4().hex, user_id=user_id, title="Trial scan",
            created_at=CampaignClock.now, finished_at=finished_at or CampaignClock.now,
            status=status, target_complete=confirmed, result_count=0,
        ))
        await session.commit()


def test_repeated_and_partial_scans_do_not_award_a_bonus_twice(monkeypatch):
    async def scenario():
        async with campaign_database(monkeypatch) as sessions:
            assert not (await commerce.referral_scan_campaign_stats()).active
            await join(1)
            await join(99)
            access_until = await commerce.grant_access_days(1, 10)
            assert await commerce.start_referral_scan_campaign()
            assert not await commerce.start_referral_scan_campaign()
            for uid in (2, 3, 4, 5):
                await join(uid, 1)
            await join(99, 1)
            await join(1, 1)
            await join(2, 99)
            assert (await commerce.referral_scan_campaign_stats(1)).invited == 4
            assert (await commerce.referral_scan_campaign_stats(99)).invited == 0
            assert await commerce.settle_referral_scan_campaign() == []
            assert commerce.cached_access_until(1) == access_until

            await save_scan(sessions, 2)
            await save_scan(sessions, 2)
            await save_scan(sessions, 3, status="partial", confirmed=False)
            await save_scan(sessions, 3, status="cancelled")
            await save_scan(sessions, 4, confirmed=False)
            assert await commerce.settle_referral_scan_campaign() == []
            assert (await commerce.referral_scan_campaign_stats(1)).qualified == 1

            await save_scan(sessions, 3)
            await save_scan(sessions, 4)
            await save_scan(sessions, 5)
            results = await asyncio.gather(*(commerce.settle_referral_scan_campaign() for _ in range(2)))
            expected = access_until + timedelta(days=3)
            assert [reward for batch in results for reward in batch] == [(1, expected)]
            assert await commerce.settle_referral_scan_campaign() == []
            assert (await commerce.get_user(1)).access_until == expected
            assert commerce.cached_access_until(1) == expected
            assert (await commerce.referral_scan_campaign_stats(1)).bonuses == 1
            assert (await commerce.referral_user_stats(1))["days_earned"] == 0

    asyncio.run(scenario())


def test_stop_preserves_existing_deadlines_and_legacy_invites(monkeypatch):
    async def scenario():
        async with campaign_database(monkeypatch) as sessions:
            await join(1)
            await join(2, 1)  # pending ordinary registration
            assert await commerce.start_referral_scan_campaign()
            first = await commerce.referral_scan_campaign_stats()
            assert first.ends_at == CampaignClock.now + timedelta(days=7)
            for uid in (3, 4, 5):
                await join(uid, 1)
            CampaignClock.now += timedelta(hours=1)
            assert await commerce.stop_referral_scan_campaign(first.id)
            await join(6, 1)  # ordinary registration completes that pair
            ordinary_until = CampaignClock.now + timedelta(days=1)
            assert commerce.cached_access_until(1) == ordinary_until
            assert not (await commerce.referral_scan_campaign_stats()).active
            assert (await commerce.referral_scan_campaign_stats()).invited == 3

            await save_scan(sessions, 3)
            await save_scan(sessions, 4)
            CampaignClock.now += timedelta(hours=48)
            await save_scan(sessions, 5)  # too late
            await save_scan(sessions, 6)  # ordinary invite
            expected = CampaignClock.now + timedelta(days=3)
            assert await commerce.settle_referral_scan_campaign() == [(1, expected)]
            last = await commerce.referral_scan_campaign_stats()
            assert (last.qualified, last.bonuses) == (2, 1)
            assert await commerce.start_referral_scan_campaign()
            assert not await commerce.stop_referral_scan_campaign(first.id)
            assert (await commerce.referral_scan_campaign_stats()).active
            assert (await commerce.referral_scan_campaign_stats()).invited == 0

    asyncio.run(scenario())


def test_admin_campaign_buttons_and_user_progress(monkeypatch):
    async def scenario():
        async with campaign_database(monkeypatch) as sessions:
            await join(1)
            monkeypatch.setattr(ui, "ADMIN_IDS", {999})
            monkeypatch.setattr(ui, "_edit_or_answer", AsyncMock())
            monkeypatch.setattr(ui, "get_user_language", AsyncMock(return_value="en"))
            callback = SimpleNamespace(
                data="adminreferral:scan:start", from_user=SimpleNamespace(id=1),
                answer=AsyncMock(), message=object(),
            )
            await ui.admin_referral_scan_campaign_handler(callback)
            assert not (await commerce.referral_scan_campaign_stats()).active

            callback.from_user.id = 999
            await ui.admin_referral_scan_campaign_handler(callback)
            admin_markup = ui._edit_or_answer.await_args.kwargs["reply_markup"]
            stop_action = admin_markup.inline_keyboard[1][0].callback_data
            assert stop_action.startswith("adminreferral:scan:stop:")
            await join(2, 1)
            await save_scan(sessions, 2)
            assert await commerce.settle_referral_scan_campaign() == []

            screen, keyboard = await ui._referral_screen(
                1, SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot")))
            )
            english = translate_text(screen, "en")
            assert "Completed their first scan: <b>1/2</b>" in english
            assert "within 48 hours of joining" in english
            assert "start%3Dref_1" in keyboard.inline_keyboard[0][0].url
            callback.data = stop_action
            await ui.admin_referral_scan_campaign_handler(callback)
            assert not (await commerce.referral_scan_campaign_stats()).active

    asyncio.run(scenario())


def test_saved_user_scan_finalization_drives_the_campaign(monkeypatch):
    async def scenario():
        async with campaign_database(monkeypatch) as sessions:
            monkeypatch.setattr(ui, "SessionLocal", sessions)
            monkeypatch.setattr(ui, "datetime", CampaignClock)
            monkeypatch.setattr(ui, "db_write_lock", asyncio.Lock())
            monkeypatch.setattr(ui, "_referral_scan_wakeup", asyncio.Event())
            monkeypatch.setattr(ui, "ensure_scan_observation_plan", AsyncMock())
            await join(1)
            await commerce.start_referral_scan_campaign()
            for uid in (2, 3):
                await join(uid, 1)
                async with sessions() as session:
                    scan = UserScan(
                        job_uid=uuid4().hex, user_id=uid, title="Trial",
                        created_at=CampaignClock.now,
                    )
                    session.add(scan)
                    await session.commit()
                job = SimpleNamespace(
                    scan_id=scan.id, user_id=uid, incomplete_categories=0,
                    completed_categories=1, category_keys=["test"], total_new=0,
                    scan_notes=[], incomplete_category_keys=set(), quality_scores=[],
                    quality_notes=[], matched_ids=set(), price_filter="any",
                )
                await ui.finalize_user_scan(job)
            assert ui._referral_scan_wakeup.is_set()
            assert await commerce.settle_referral_scan_campaign() == [(1, CampaignClock.now + timedelta(days=3))]

    asyncio.run(scenario())
