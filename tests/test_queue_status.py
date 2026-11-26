import asyncio
from pathlib import Path

from sqlalchemy import select

from fringepay.admin import queue_status
from fringepay.config import get_settings
from fringepay.domain import Money
from fringepay.persistence import (
    Database,
    PaymentRepository,
    ProviderDispatchOutboxRow,
)
from fringepay.service import CreatePayment


def test_queue_status_flags_unknown_provider_outcomes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'queue-alert.db'}"
    monkeypatch.setenv("FRINGEPAY_ENVIRONMENT", "development")
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    get_settings.cache_clear()

    async def seed_unknown_event() -> None:
        database = Database(database_url)
        await database.create_schema()
        repository = PaymentRepository(database)
        payment, _ = await repository.reserve(
            CreatePayment(Money(900, "KES"), "queue-alert-order"),
            "queue-alert-key",
        )
        async with database.sessions() as session:
            async with session.begin():
                event = await session.scalar(
                    select(ProviderDispatchOutboxRow).where(
                        ProviderDispatchOutboxRow.payment_id == payment.id
                    )
                )
                assert event is not None
                event.status = "unknown"
        await database.close()

    try:
        asyncio.run(seed_unknown_event())
        get_settings.cache_clear()
        exit_code = asyncio.run(queue_status())
        output = capsys.readouterr().out
        assert exit_code == 1
        assert "unknown: 1" in output
        assert "Queue status: attention_required" in output
    finally:
        get_settings.cache_clear()


def test_queue_status_is_clear_when_no_events_exist(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'queue-clear.db'}"
    monkeypatch.setenv("FRINGEPAY_ENVIRONMENT", "development")
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    get_settings.cache_clear()

    async def initialize_database() -> None:
        database = Database(database_url)
        await database.create_schema()
        await database.close()

    try:
        asyncio.run(initialize_database())
        get_settings.cache_clear()
        exit_code = asyncio.run(queue_status())
        output = capsys.readouterr().out
        assert exit_code == 0
        assert "Queue status: clear" in output
    finally:
        get_settings.cache_clear()
