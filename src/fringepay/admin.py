"""Administrative commands for tenant and API credential lifecycle."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from fringepay.config import get_settings
from fringepay.persistence import Database, PaymentRepository


async def create_tenant(name: str) -> None:
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        tenant_id, api_key = await repository.create_tenant(name)
        print(f"Tenant ID: {tenant_id}")
        print(f"API key (shown once): {api_key}")
        print("Store this key in a secret manager; it cannot be retrieved later.")
    finally:
        await database.close()


async def revoke_api_key(tenant_id: str, key_prefix: str) -> None:
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        revoked = await repository.revoke_api_key(tenant_id, key_prefix)
        if not revoked:
            raise SystemExit("No active credential matched that tenant and prefix.")
        print("API credential revoked.")
    finally:
        await database.close()


async def worker_status(stale_after_seconds: int = 45) -> int:
    """Report worker liveness for deployment health checks and operators."""
    if stale_after_seconds < 1:
        raise ValueError("stale-after-seconds must be positive")
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        heartbeat = await repository.latest_worker_heartbeat()
        if heartbeat is None:
            print("Worker status: missing (no heartbeat has been recorded)")
            return 1
        last_seen = heartbeat["last_seen_at"]
        if not isinstance(last_seen, datetime):
            raise RuntimeError("worker heartbeat timestamp is invalid")
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        stopped_at = heartbeat["stopped_at"]
        stale = last_seen < datetime.now(UTC) - timedelta(seconds=stale_after_seconds)
        if stopped_at is not None:
            status = "stopped"
        elif stale:
            status = "stale"
        else:
            status = "healthy"
        print(f"Worker status: {status}")
        print(f"Worker ID: {heartbeat['worker_id']}")
        print(f"Host: {heartbeat['hostname']}")
        print(f"PID: {heartbeat['process_id']}")
        print(f"Last heartbeat: {last_seen.isoformat()}")
        return 0 if status == "healthy" else 1
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="fringepay-admin")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-tenant")
    create.add_argument("--name", required=True)

    revoke = commands.add_parser("revoke-api-key")
    revoke.add_argument("--tenant-id", required=True)
    revoke.add_argument("--key-prefix", required=True)

    worker = commands.add_parser("worker-status")
    worker.add_argument("--stale-after-seconds", type=int, default=45)

    args = parser.parse_args()
    if args.command == "create-tenant":
        asyncio.run(create_tenant(args.name))
    elif args.command == "revoke-api-key":
        asyncio.run(revoke_api_key(args.tenant_id, args.key_prefix))
    elif args.command == "worker-status":
        raise SystemExit(asyncio.run(worker_status(args.stale_after_seconds)))


if __name__ == "__main__":
    main()
