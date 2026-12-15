"""Publish G3's ticket messages to the LOCAL broker, and list who attended an Event (WP5, #26).

    uv run --env-file config/local.env python scripts/ticket_holders.py issued --event E --user U
    uv run --env-file config/local.env python scripts/ticket_holders.py cancelled --event E \\
        --user U --ticket T [--reason RETURNED|EVENT_CANCELLED]
    uv run --env-file config/local.env python scripts/ticket_holders.py attendees --event E

`issued` and `cancelled` publish as G3 does on G4's broker: as G3's user (g3-ticketing), to G3's
`ticketing.events` exchange, a persistent message in G3's envelope with the type as routing key, and
wait for the broker's confirmation. The password is MQ_G3_TICKETING_PASSWORD, as G4's
dcn_architecture/.env names it (add `--env-file ../group4/dcn_architecture/.env` for G4's local
platform), else our stand-in's in compose.yaml. Only to the local broker. `attendees` reads
ticket_holders: who holds a valid ticket for the Event.
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import aio_pika
from aio_pika.exceptions import DeliveryError, ProbableAuthenticationError

from review_service.config import settings
from review_service.ticket_holders.messages import TICKETS_CANCELLED, TICKETS_ISSUED

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
G3_USER = "g3-ticketing"
# G4's local platform has a random one, in its .env; our stand-in in compose.yaml, this one.
G3_PASSWORD = os.environ.get("MQ_G3_TICKETING_PASSWORD", "local-g3-ticketing-password")


def build(args: argparse.Namespace) -> dict:
    """A message in G3's envelope (G3's messaging.service.ts), with G3's payload fields."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    header = {"messageId": str(uuid4()), "occurredAt": now, "schemaVersion": 1}
    event_id, user_id = str(args.event), str(args.user)
    if args.kind == "issued":
        tickets = [
            {"ticketId": str(uuid4()), "ticketTypeId": str(uuid4()), "price": "25.00"}
            for _ in range(args.count)
        ]
        payload = {
            "reservationId": str(uuid4()),
            "eventId": event_id,
            "holderUserId": user_id,
            "tickets": tickets,
        }
        return {**header, "type": TICKETS_ISSUED, "payload": payload}
    ticket = {"ticketId": str(args.ticket), "reservationId": str(uuid4()), "price": "25.00"}
    payload = {
        "eventId": event_id,
        "holderUserId": user_id,
        "reason": args.reason,
        "tickets": [ticket],
    }
    return {**header, "type": TICKETS_CANCELLED, "payload": payload}


async def publish(url: str, body: dict) -> None:
    async with await aio_pika.connect(url) as connection:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        exchange = await channel.get_exchange(settings.tickets_exchange, ensure=True)
        message = aio_pika.Message(
            json.dumps(body).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=body["messageId"],
            type=body["type"],
            app_id="ticketing",
        )
        # mandatory: the broker hands it back (instead of silently dropping it) if no queue is bound
        await exchange.publish(message, routing_key=body["type"], mandatory=True)


async def list_attendees(event_id: UUID) -> list[UUID]:
    from review_service.db import SessionLocal, engine
    from review_service.ticket_holders.handler import attendees

    try:
        async with SessionLocal() as session:
            return await attendees(session, event_id)
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("kind", choices=["issued", "cancelled", "attendees"])
    parser.add_argument("--event", type=UUID, default=None, help="eventId (default: random)")
    parser.add_argument("--user", type=UUID, default=None, help="holderUserId (default: random)")
    parser.add_argument("--count", type=int, default=1, help="issued: how many tickets")
    parser.add_argument("--ticket", type=UUID, help="cancelled: the ticketId")
    parser.add_argument("--reason", choices=["RETURNED", "EVENT_CANCELLED"], default="RETURNED")
    args = parser.parse_args()

    if args.kind == "attendees":
        if not args.event:
            sys.exit("attendees needs --event")
        users = asyncio.run(list_attendees(args.event))
        print(f"{len(users)} attendee(s) of Event {args.event}:")
        print("\n".join(str(user) for user in users))
        return 0

    if args.kind == "cancelled" and not (args.event and args.user and args.ticket):
        sys.exit("cancelled needs --event, --user and --ticket")
    args.event, args.user = args.event or uuid4(), args.user or uuid4()
    if not settings.broker_url:
        sys.exit("BROKER_URL is not set: run it with --env-file config/local.env.")
    broker = urlsplit(settings.broker_url)
    if broker.hostname not in LOCAL_HOSTS:
        sys.exit(f"Refusing to publish fake G3 messages to {broker.hostname}: use the local env.")
    host = f"{broker.hostname}:{broker.port or 5672}"
    url = broker._replace(netloc=f"{G3_USER}:{G3_PASSWORD}@{host}").geturl()

    body = build(args)
    try:
        asyncio.run(publish(url, body))
    except DeliveryError:
        sys.exit(
            f"Not delivered: no queue is bound to {settings.tickets_exchange!r} for "
            f"{body['type']!r}. Start the API once (it declares and binds "
            f"{settings.tickets_queue!r}), then publish again."
        )
    except ProbableAuthenticationError:
        sys.exit(
            f"The broker refused {G3_USER}'s password. G4's local platform (`make integration`) "
            "has its own, in its .env: add `--env-file ../group4/dcn_architecture/.env`."
        )
    print(f"Published {body['type']} to exchange {settings.tickets_exchange!r}, confirmed:")
    print(json.dumps(body, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
