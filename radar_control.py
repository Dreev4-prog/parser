"""Shared on/off switch for DT Radar across the bot and Railway workers."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from db import SessionLocal
from models import AppSetting

SETTING_KEY = "dt_radar_enabled"
POLL_SECONDS = 5.0
log = logging.getLogger(__name__)
_enabled = False
_checked_at = float("-inf")
_lock = asyncio.Lock()
_changed = asyncio.Event()


async def radar_enabled() -> bool:
    global _enabled, _checked_at
    if time.monotonic() - _checked_at < POLL_SECONDS:
        return _enabled
    async with _lock:
        if time.monotonic() - _checked_at < POLL_SECONDS:
            return _enabled
        try:
            async with asyncio.timeout(POLL_SECONDS), SessionLocal() as session:
                setting = await session.get(AppSetting, SETTING_KEY)
            _enabled = setting is not None and setting.value == "1"
        except Exception:
            log.warning("Could not read DT Radar switch", exc_info=True)
            _enabled = False
        _checked_at = time.monotonic()
        return _enabled


async def set_radar_enabled(enabled: bool) -> None:
    global _enabled, _checked_at
    async with _lock, SessionLocal() as session:
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        values = {"value": "1" if enabled else "0", "updated_at": datetime.utcnow()}
        await session.execute(insert(AppSetting).values(key=SETTING_KEY, **values).on_conflict_do_update(
            index_elements=[AppSetting.key], set_=values,
        ))
        await session.commit()
        _enabled = enabled
        _checked_at = time.monotonic()
        _changed.set()


async def run_radar_when_enabled(work: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Own and cancel the Radar tasks when their shared switch is turned off."""
    task = None
    try:
        while True:
            _changed.clear()
            if await radar_enabled():
                if task is not None and task.done():
                    try:
                        task.result()
                    except Exception:
                        log.exception("DT Radar background tasks failed")
                    task = None
                if task is None:
                    task = asyncio.create_task(work(), name="dt-radar-active")
            elif task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                task = None
            try:
                await asyncio.wait_for(_changed.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
