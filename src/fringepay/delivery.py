"""Durable merchant webhook delivery worker."""

from __future__ import annotations

import logging
import time

import httpx

from fringepay.persistence import PaymentRepository
from fringepay.webhooks import sign_outbound_webhook, validate_webhook_url

logger = logging.getLogger(__name__)


async def deliver_one(
    repository: PaymentRepository,
    client: httpx.AsyncClient,
) -> bool:
    """Deliver one event with signed payloads and durable retry handling."""
    await repository.recover_stale_webhook_deliveries()
    delivery = await repository.claim_next_webhook_delivery()
    if delivery is None:
        return False

    delivery_id = str(delivery["id"])
    url = str(delivery["url"])
    try:
        await validate_webhook_url(url)
    except ValueError:
        await repository.retry_webhook_delivery(
            delivery_id, "endpoint_url_rejected", permanent=True
        )
        logger.warning("Merchant webhook endpoint rejected by URL safety checks")
        return True

    body = str(delivery["payload"]).encode("utf-8")
    timestamp = int(time.time())
    signature = sign_outbound_webhook(
        str(delivery["secret"]), body, timestamp=timestamp
    )
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "FringePay-Webhooks/1.0",
        "X-FringePay-Event-Id": str(delivery["event_id"]),
        "X-FringePay-Event": str(delivery["event_type"]),
        "X-FringePay-Signature": signature,
    }
    try:
        response = await client.post(url, content=body, headers=headers)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError):
        await repository.retry_webhook_delivery(
            delivery_id, "endpoint_unreachable"
        )
        logger.warning("Merchant webhook delivery failed due to network error")
        return True
    except httpx.HTTPError:
        await repository.retry_webhook_delivery(
            delivery_id, "endpoint_request_failed"
        )
        logger.exception("Merchant webhook request failed")
        return True

    if 200 <= response.status_code < 300:
        await repository.complete_webhook_delivery(
            delivery_id, response.status_code
        )
    elif response.status_code == 410:
        await repository.disable_endpoint_for_delivery(delivery_id)
    elif response.status_code in {408, 425, 429} or response.status_code >= 500:
        await repository.retry_webhook_delivery(
            delivery_id,
            f"http_{response.status_code}",
            response.status_code,
        )
    else:
        await repository.retry_webhook_delivery(
            delivery_id,
            f"http_{response.status_code}",
            response.status_code,
            permanent=True,
        )
    return True
