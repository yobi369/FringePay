from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fringepay.persistence import Database, PaymentRepository


@pytest.mark.asyncio
async def test_worker_heartbeat_is_created_refreshed_and_marked_stopped(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'worker-heartbeat.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    started_at = datetime.now(UTC) - timedelta(minutes=1)

    await repository.record_worker_heartbeat(
        "worker-test-1", "test-host", 1234, started_at
    )
    first = await repository.latest_worker_heartbeat()

    assert first is not None
    assert first["worker_id"] == "worker-test-1"
    assert first["hostname"] == "test-host"
    assert first["process_id"] == 1234
    recorded_started_at = first["started_at"]
    if recorded_started_at.tzinfo is None:
        recorded_started_at = recorded_started_at.replace(tzinfo=UTC)
    assert recorded_started_at == started_at
    assert first["stopped_at"] is None

    await repository.record_worker_heartbeat(
        "worker-test-1", "test-host", 1234, started_at
    )
    refreshed = await repository.latest_worker_heartbeat()
    assert refreshed is not None
    assert refreshed["last_seen_at"] >= first["last_seen_at"]
    assert refreshed["stopped_at"] is None

    await repository.record_worker_heartbeat(
        "worker-test-1", "test-host", 1234, started_at, stopped=True
    )
    stopped = await repository.latest_worker_heartbeat()
    assert stopped is not None
    assert stopped["stopped_at"] is not None

    await repository.record_worker_heartbeat(
        "worker-test-1", "test-host", 1234, started_at
    )
    restarted = await repository.latest_worker_heartbeat()
    assert restarted is not None
    assert restarted["stopped_at"] is None
    await database.close()


@pytest.mark.asyncio
async def test_worker_heartbeat_can_be_absent_before_first_start(tmp_path: Path) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'no-worker.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)

    assert await repository.latest_worker_heartbeat() is None
    await database.close()
