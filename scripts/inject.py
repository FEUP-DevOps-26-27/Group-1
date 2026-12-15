"""Send test messages straight into OUR queue, to watch the consumer handle them (WP3, WP4).

    make inject ENV=prod type=malformed           # broken JSON: rejected to g1.events.dlq
    make inject ENV=prod type=invalid             # JSON that breaks G2's contract: the same
    make inject ENV=prod type=duplicate msg=<id>  # a messageId we already processed: DUPLICATE
    make inject ENV=prod type=poison              # always fails: retried, then dead-lettered

`make publish` publishes as G2, to G2's exchange, which other groups consume too, so only to the
local broker. This publishes as us instead, so it works on G4's real broker: G4's rules let each
group create exchanges under its own prefix and bind its own queues to them, and no other group can
read them. It binds our queue (BROKER_QUEUE) to a private exchange, g1.test, publishes there, and
removes the binding (and with it the exchange) afterwards. Only our consumer sees the messages, and
none adds an Event or a review: malformed and invalid ones are rejected, a duplicate is skipped,
and the poison message fails every time until it lands in the dead-letter table.

With ENV=prod the consumer is the one on Render: search its logs for the printed messageId.
"""

import argparse
import asyncio
import json
import secrets
import sys
from uuid import UUID

import aio_pika
from aio_pika.exceptions import DeliveryError
from publish import build

from review_service.config import settings

TEST_EXCHANGE = "g1.test"  # ours: G4 lets g1-reviews configure, write and read g1.*
TEST_KEY = "inject"


def body_for(args: argparse.Namespace) -> tuple[str, bytes]:
    """(messageId, body). The messages of `make publish`, plus broken JSON."""
    kind = {"duplicate": "completed"}.get(args.kind, args.kind)
    sample = argparse.Namespace(
        kind=kind, msg=args.msg, event=args.event, place=None, promoter=None
    )
    _, message = build(sample)
    if args.kind == "malformed":  # the start of a real message, cut off: not JSON at all
        return message["messageId"], json.dumps(message).encode()[:60]
    return message["messageId"], json.dumps(message).encode()


async def dlq_depth(channel: aio_pika.abc.AbstractChannel) -> int | None:
    """Messages waiting in our broker dead-letter queue (nobody consumes it)."""
    try:
        queue = await channel.declare_queue(f"{settings.broker_queue}.dlq", passive=True)
        return queue.declaration_result.message_count
    except aio_pika.exceptions.ChannelClosed:
        return None


async def inject(body: bytes, message_id: str) -> tuple[int | None, int | None]:
    async with await aio_pika.connect(settings.broker_url) as connection:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        before = await dlq_depth(await connection.channel())
        queue = await channel.declare_queue(settings.broker_queue, passive=True)
        exchange = await channel.declare_exchange(
            TEST_EXCHANGE, aio_pika.ExchangeType.DIRECT, durable=False, auto_delete=True
        )
        await queue.bind(exchange, routing_key=TEST_KEY)
        try:
            await exchange.publish(
                aio_pika.Message(
                    body,
                    content_type="application/json",
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    message_id=message_id,
                    headers={
                        "traceparent": f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"
                    },
                ),
                routing_key=TEST_KEY,
                mandatory=True,
            )
        finally:
            await queue.unbind(exchange, routing_key=TEST_KEY)  # auto_delete: the exchange goes too
        await asyncio.sleep(5)  # the consumer handles it
        return before, await dlq_depth(await connection.channel())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("kind", choices=["malformed", "invalid", "duplicate", "poison"])
    parser.add_argument("--msg", type=UUID, help="messageId; for duplicate, one already processed")
    parser.add_argument("--event", type=UUID, help="eventId (default: random)")
    args = parser.parse_args()
    if args.kind == "duplicate" and not args.msg:
        sys.exit(
            "duplicate needs msg=<a messageId the consumer already processed>, from its logs "
            '("PROCESSED EventCompleted messageId=..."), so nothing changes.'
        )
    if not settings.broker_url:
        sys.exit("BROKER_URL is not set: choose ENV=local, dev or prod.")

    message_id, body = body_for(args)
    try:
        before, after = asyncio.run(inject(body, message_id))
    except DeliveryError:
        sys.exit(f"Not delivered: {settings.broker_queue!r} doesn't exist yet. Start the API once.")

    print(f"Sent the {args.kind} message to {settings.broker_queue!r}: messageId {message_id}")
    expected = {
        "malformed": "IGNORED invalid message, rejected to the broker's dead-letter queue",
        "invalid": "IGNORED invalid message, rejected to the broker's dead-letter queue",
        "duplicate": "DUPLICATE ... skipped: nothing changes",
        "poison": (
            f"a failure, then retries ({settings.retry_max_attempts} attempts, the 1st after "
            f"{settings.retry_base_delay_s:g} s, doubling), then 'dead-lettered': "
            "GET /api/v1/admin/dead-letters as an admin shows it (MAX_RETRIES)"
        ),
    }[args.kind]
    print(f"The consumer's log shows: {expected}")
    if args.kind in ("malformed", "invalid") and before is not None and after is not None:
        print(f"{settings.broker_queue}.dlq: {before} → {after} message(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
