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


async def issue_api_key(tenant_id: str, label: str) -> None:
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        api_key = await repository.create_api_key(tenant_id, label)
        print(f"Tenant ID: {tenant_id}")
        print(f"API key (shown once): {api_key}")
        print("Store this key in a secret manager; it cannot be retrieved later.")
        print(f"Key prefix for future revocation: {api_key[:24]}")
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


async def change_tenant_status(
    tenant_id: str, new_status: str, actor: str, reason: str
) -> None:
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        changed = await repository.set_tenant_status(
            tenant_id, new_status, actor, reason
        )
        if changed:
            print(f"Tenant {tenant_id} status changed to {new_status}.")
        else:
            print(f"Tenant {tenant_id} is already {new_status}; no change recorded.")
    finally:
        await database.close()


async def show_tenant_status(tenant_id: str) -> None:
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        snapshot = await repository.tenant_status_snapshot(tenant_id)
        print(f"Tenant: {snapshot['name']} ({snapshot['tenant_id']})")
        print(f"Status: {snapshot['status']}")
        print("Recent status audit events:")
        for event in snapshot["history"]:
            print(
                f"- {event['previous_status']} -> {event['new_status']} "
                f"at {event['changed_at']} by {event['actor']}: {event['reason']}"
            )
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


async def queue_status(warning_age_seconds: int = 120) -> int:
    """Report due queue age and events requiring operator intervention."""
    if warning_age_seconds < 1:
        raise ValueError("warning-age-seconds must be positive")
    database = Database(get_settings().database_url)
    try:
        repository = PaymentRepository(database)
        summary = await repository.outbox_summary()
        counts = summary["counts"]
        if not isinstance(counts, dict):
            raise RuntimeError("outbox summary counts are invalid")
        statuses = ("pending", "retry", "processing", "unknown", "dead_letter", "completed")
        for status in statuses:
            print(f"{status}: {int(counts.get(status, 0))}")

        oldest_due_at = summary["oldest_due_at"]
        queue_age_seconds = 0
        if oldest_due_at is not None:
            if not isinstance(oldest_due_at, datetime):
                raise RuntimeError("outbox due timestamp is invalid")
            if oldest_due_at.tzinfo is None:
                oldest_due_at = oldest_due_at.replace(tzinfo=UTC)
            queue_age_seconds = max(
                0, int((datetime.now(UTC) - oldest_due_at).total_seconds())
            )
        print(f"Oldest due event age: {queue_age_seconds}s")

        needs_attention = (
            int(counts.get("unknown", 0)) > 0
            or int(counts.get("dead_letter", 0)) > 0
            or queue_age_seconds > warning_age_seconds
        )
        status = "attention_required" if needs_attention else "clear"
        print(f"Queue status: {status}")
        return 1 if needs_attention else 0
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="fringepay-admin")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-tenant")
    create.add_argument("--name", required=True)

    issue = commands.add_parser("create-api-key")
    issue.add_argument("--tenant-id", required=True)
    issue.add_argument("--label", required=True)

    revoke = commands.add_parser("revoke-api-key")
    revoke.add_argument("--tenant-id", required=True)
    revoke.add_argument("--key-prefix", required=True)

    suspend = commands.add_parser("suspend-tenant")
    suspend.add_argument("--tenant-id", required=True)
    suspend.add_argument("--actor", required=True)
    suspend.add_argument("--reason", required=True)

    activate = commands.add_parser("activate-tenant")
    activate.add_argument("--tenant-id", required=True)
    activate.add_argument("--actor", required=True)
    activate.add_argument("--reason", required=True)

    tenant = commands.add_parser("tenant-status")
    tenant.add_argument("--tenant-id", required=True)

    worker = commands.add_parser("worker-status")
    worker.add_argument("--stale-after-seconds", type=int, default=45)

    queue = commands.add_parser("queue-status")
    queue.add_argument("--warning-age-seconds", type=int, default=120)

    args = parser.parse_args()
    if args.command == "create-tenant":
        asyncio.run(create_tenant(args.name))
    elif args.command == "create-api-key":
        asyncio.run(issue_api_key(args.tenant_id, args.label))
    elif args.command == "revoke-api-key":
        asyncio.run(revoke_api_key(args.tenant_id, args.key_prefix))
    elif args.command == "suspend-tenant":
        asyncio.run(
            change_tenant_status(args.tenant_id, "suspended", args.actor, args.reason)
        )
    elif args.command == "activate-tenant":
        asyncio.run(
            change_tenant_status(args.tenant_id, "active", args.actor, args.reason)
        )
    elif args.command == "tenant-status":
        asyncio.run(show_tenant_status(args.tenant_id))
    elif args.command == "worker-status":
        raise SystemExit(asyncio.run(worker_status(args.stale_after_seconds)))
    elif args.command == "queue-status":
        raise SystemExit(asyncio.run(queue_status(args.warning_age_seconds)))


if __name__ == "__main__":
    main()
