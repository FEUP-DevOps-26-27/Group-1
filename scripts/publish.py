"""Publish a sample G2 message to the LOCAL broker, to watch the consumer work.

    make publish type=completed                      # a new Event ends (random ids)
    make publish type=completed msg=<messageId>      # same messageId again → DUPLICATE
    make publish type=completed promoter=<userId>    # choose the promoter's userId
    make publish type=cancelled event=<eventId>      # cancel that Event
    make publish type=invalid                        # malformed → IGNORED
    make poison                                      # always fails: retries, then dead letter

It publishes as G2 would on G4's broker: as G2's user (g2-events), to G2's existing `events`
exchange, a persistent message with the type as routing key, and it waits for the broker's
confirmation. The password is MQ_G2_EVENTS_PASSWORD, as G4's dcn_architecture/.env names it
(`make publish g4=1` reads that file, for G4's local platform), else our stand-in's in
compose.yaml. Only to the local broker: other groups consume the real one (G3 refunds on
EventCancelled).
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import aio_pika
from aio_pika.exceptions import DeliveryError, ProbableAuthenticationError

from review_service.config import settings
from review_service.consumer.messages import EVENT_CANCELLED, EVENT_COMPLETED

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
G2_USER = "g2-events"
# G4's local platform has a random one, in its .env; our stand-in in compose.yaml, this one.
G2_PASSWORD = os.environ.get("MQ_G2_EVENTS_PASSWORD", "local-g2-events-password")


def build(args: argparse.Namespace) -> tuple[str, dict]:
    # G2's format: UTC with milliseconds, e.g. 2026-12-20T23:05:00.000Z
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    header = {"messageId": str(args.msg or uuid4()), "schemaVersion": 1, "occurredAt": now}
    event_id = str(args.event or uuid4())
    match args.kind:
        case "completed":
            payload = {
                "eventId": event_id,
                "placeId": str(args.place or uuid4()),
                "completedAt": now,
                "promoterUserId": str(args.promoter or uuid4()),
            }
            return EVENT_COMPLETED, {**header, "type": EVENT_COMPLETED, "payload": payload}
        case "cancelled":
            payload = {"eventId": event_id, "reason": "Sample", "reservationId": str(uuid4())}
            return EVENT_CANCELLED, {**header, "type": EVENT_CANCELLED, "payload": payload}
        case "poison":
            # Valid, so the consumer accepts it, but the last instant of year 9999 plus the 2 h
            # invitation delay overflows, so the handler raises every time (WP4 demo).
            payload = {
                "eventId": event_id,
                "placeId": str(args.place or uuid4()),
                "completedAt": "9999-12-31T23:59:59.000Z",
            }
            return EVENT_COMPLETED, {**header, "type": EVENT_COMPLETED, "payload": payload}
        case _:  # invalid: routed like a real EventCompleted, but its body breaks the contract
            body = {**header, "type": EVENT_COMPLETED, "schemaVersion": 2}
            return EVENT_COMPLETED, {**body, "payload": {"eventId": "not-a-uuid"}}


async def publish(url: str, routing_key: str, body: dict, traceparent: str) -> None:
    async with await aio_pika.connect(url) as connection:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        exchange = await channel.get_exchange(settings.broker_exchange, ensure=True)
        message = aio_pika.Message(
            json.dumps(body).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=body["messageId"],
            type=body["type"],
            # Like G2: a W3C trace context, so our consumer's span joins this trace in Jaeger.
            headers={"traceparent": traceparent},
        )
        # mandatory: the broker hands it back (instead of silently dropping it) if no queue is bound
        await exchange.publish(message, routing_key=routing_key, mandatory=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("kind", choices=["completed", "cancelled", "invalid", "poison"])
    parser.add_argument("--event", type=UUID, help="eventId (default: random)")
    parser.add_argument("--place", type=UUID, help="placeId (default: random)")
    parser.add_argument("--msg", type=UUID, help="messageId; reuse one to test duplicates")
    parser.add_argument("--promoter", type=UUID, help="promoter's userId (default: random)")
    args = parser.parse_args()

    if not settings.broker_url:
        sys.exit("BROKER_URL is not set. Run `make local`, then `make publish ENV=local`.")
    broker = urlsplit(settings.broker_url)
    if broker.hostname not in LOCAL_HOSTS:
        sys.exit(f"Refusing to publish fake G2 messages to {broker.hostname}: use ENV=local.")
    host = f"{broker.hostname}:{broker.port or 5672}"
    url = broker._replace(netloc=f"{G2_USER}:{G2_PASSWORD}@{host}").geturl()

    routing_key, body = build(args)
    trace_id = secrets.token_hex(16)
    traceparent = f"00-{trace_id}-{secrets.token_hex(8)}-01"
    try:
        asyncio.run(publish(url, routing_key, body, traceparent))
    except DeliveryError:
        sys.exit(
            f"Not delivered: no queue is bound to exchange {settings.broker_exchange!r} for "
            f"{routing_key!r}, so RabbitMQ would have dropped it. Run `make consume` once (it "
            "declares and binds our queue), then publish again."
        )
    except ProbableAuthenticationError:
        sys.exit(
            f"The broker refused {G2_USER}'s password. G4's local platform (`make integration`) "
            "has its own, in its .env: `make publish ENV=local g4=1`."
        )

    print(f"Published {routing_key} to exchange {settings.broker_exchange!r}, confirmed:")
    print(f"traceparent: {traceparent}  (trace {trace_id} in Jaeger, with `make stack`)")
    print(json.dumps(body, indent=2))
    if args.kind == "completed":
        event_id, message_id = body["payload"]["eventId"], body["messageId"]
        print("\nNext, try:")
        print(f"  make publish type=completed msg={message_id}   # duplicate")
        print(f"  make publish type=cancelled event={event_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
