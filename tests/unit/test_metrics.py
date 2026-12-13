"""Regression tests for batching local platform counters."""

import asyncio
from collections import Counter
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import event, select

from astrbot.core.db.po import PlatformStat
from astrbot.core.utils import metrics
from astrbot.core.utils.metrics import Metric


@pytest_asyncio.fixture(autouse=True)
async def isolate_metrics(monkeypatch, temp_db):
    """Keep platform writes and network uploads isolated for each test."""
    monkeypatch.delenv("ASTRBOT_DISABLE_METRICS", raising=False)
    monkeypatch.setattr(metrics, "db_helper", temp_db)
    monkeypatch.setattr(Metric, "_pending_platform_stats", Counter())
    monkeypatch.setattr(Metric, "_platform_writer", None)
    monkeypatch.setattr(Metric, "_platform_lock", asyncio.Lock())
    monkeypatch.setattr(Metric, "_pending_metrics", {})
    monkeypatch.setattr(Metric, "_has_uploaded_once", False)
    monkeypatch.setattr(Metric, "_flush_task", None)
    monkeypatch.setattr(Metric, "_post_metrics", AsyncMock())
    yield
    for task in (Metric._platform_writer, Metric._flush_task):
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_platform_counts_share_one_commit_across_hours_and_adapters(
    temp_db, monkeypatch
):
    first = datetime(2026, 1, 1, 12)
    second = datetime(2026, 1, 1, 13)
    clock = Mock()
    monkeypatch.setattr(metrics, "datetime", clock)
    clock.now.return_value = first.replace(minute=59, second=59)
    await temp_db.insert_platform_stats("a", "unknown", 5, first)
    commit = Mock()
    event.listen(temp_db.engine.sync_engine, "commit", commit)

    await asyncio.gather(
        *(Metric.upload(adapter_name="a", msg_event_tick=1) for _ in range(100))
    )
    await Metric.upload(adapter_name="a", adapter_type="webchat")
    clock.now.return_value = second
    await Metric.upload(adapter_name="a")
    await Metric.upload(adapter_name="b")
    assert commit.call_count == 0
    Metric._post_metrics.assert_awaited_once_with(
        {"adapter_name": "a", "msg_event_tick": 1}
    )

    await asyncio.gather(Metric.flush_platform_stats(), Metric.flush_platform_stats())
    await Metric.flush_platform_stats()
    assert commit.call_count == 1
    assert Metric._platform_writer is None
    async with temp_db.get_db() as session:
        rows = (await session.execute(select(PlatformStat))).scalars()
        assert {
            (r.timestamp, r.platform_id, r.platform_type): r.count for r in rows
        } == {
            (first, "a", "unknown"): 105,
            (first, "a", "webchat"): 1,
            (second, "a", "unknown"): 1,
            (second, "b", "unknown"): 1,
        }


@pytest.mark.asyncio
async def test_periodic_retry_preserves_arrivals_during_writes(temp_db, monkeypatch):
    monkeypatch.setattr(Metric, "_platform_interval_seconds", 0.01)
    attempts = []

    async def write(batch):
        attempts.append(sum(batch.values()))
        if len(attempts) <= 2:
            await Metric.upload(adapter_name="a")
        if len(attempts) == 1:
            raise OSError("Transient database failure")

    monkeypatch.setattr(temp_db, "insert_platform_stats_batch", write)
    await Metric.upload(adapter_name="a")
    await asyncio.wait_for(Metric._platform_writer, timeout=2)
    assert attempts == [1, 2, 1]
    assert not Metric._pending_platform_stats


@pytest.mark.asyncio
async def test_manual_flush_leaves_new_arrivals_for_the_next_batch(
    temp_db, monkeypatch
):
    async def write(batch):
        assert sum(batch.values()) == 1
        await Metric.upload(adapter_name="a")

    monkeypatch.setattr(temp_db, "insert_platform_stats_batch", write)
    await Metric.upload(adapter_name="a")
    await asyncio.wait_for(Metric.flush_platform_stats(), timeout=2)
    assert Metric._pending_platform_stats.total() == 1
    assert not Metric._platform_writer.done()


@pytest.mark.asyncio
async def test_final_flush_waits_for_scheduled_upload_and_can_retry(
    temp_db, monkeypatch
):
    write = AsyncMock(side_effect=[OSError("Busy"), None])
    monkeypatch.setattr(temp_db, "insert_platform_stats_batch", write)
    scheduled = asyncio.create_task(Metric.upload(adapter_name="a"))
    with pytest.raises(OSError, match="Busy"):
        await Metric.flush_platform_stats()
    await scheduled
    await Metric.flush_platform_stats()
    assert write.await_count == 2
    assert write.await_args_list[0] == write.await_args_list[1]
    assert not Metric._pending_platform_stats


@pytest.mark.asyncio
async def test_disabled_or_unrelated_metrics_do_not_schedule_local_writes(monkeypatch):
    await Metric.upload(llm_tick=1)
    monkeypatch.setenv("ASTRBOT_DISABLE_METRICS", "1")
    await Metric.upload(adapter_name="a")
    await Metric.flush_platform_stats()
    Metric._post_metrics.assert_awaited_once_with({"llm_tick": 1})
    assert Metric._platform_writer is None
