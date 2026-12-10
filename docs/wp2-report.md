# WP2 report sections (draft)

Text for the Delivery 2 report: reads, ratings, errors, OpenAPI and read resilience. Paths are
relative to the repository root.

## Resilience pattern: graceful degradation of reads

**Pattern.** Graceful degradation. Every read is served from our own database, so when a
dependency fails only the one operation that needs it stops working, with a clear error, and the
rest of the API keeps answering.

**Failure it protects against.** Tickets (G3) or Notifications (G4) being down, slow or
unreachable. Reads never call them: reviews and ratings come from the `reviews` table, and whether
an Event has ended comes from our local projection `reviewable_events`, fed by G2's messages (WP3),
so reads don't call Events (G2) either. Only `POST /api/v1/reviews` calls Tickets, to check
attendance. When Tickets fails, that call answers `503 TICKETS_UNAVAILABLE` within the 2 s
timeout, and every other endpoint is unaffected.

**Where.**
- `src/review_service/queries.py`: every read and rating query; none calls another service.
- `src/review_service/api/reviews.py` (`create_review`): the only Tickets call, turned into a 503.
- `src/review_service/clients/tickets.py`: the timeout on that call.
- `tests/test_ratings.py::test_reads_work_while_tickets_is_down`: all five reads answer 200 while
  Tickets fails, and Tickets is never called.
- `scripts/demo_reads.py`, run with `make demo-reads`: the live demo below.

**Why.** Reads are most of the traffic: the frontend shows reviews and ratings on every Event and
Venue page, and Places (G5) refreshes its copy of all Venue ratings every 5 minutes. Creating a
review is rare and has to be accurate (a refunded ticket must not count), so it is the one call
that depends on Tickets. Losing it briefly costs little; losing ratings on every page would not.
The trade-off is eventual consistency: an Event becomes reviewable shortly after G2 publishes
`EventCompleted`, not at the exact moment it ends (NFR1, NFR2).

**Demo.**
1. `make local` (API, Postgres, RabbitMQ and a fake Tickets, all in Docker).
2. In a second terminal, `make demo-reads`. It adds an ended Event with a review, runs
   `docker compose stop tickets`, and calls the API:
   - `GET /api/v1/reviews/{id}`, `GET /api/v1/reviews?eventId=`, `GET /api/v1/ratings/events/{id}`,
     `GET /api/v1/ratings/venues/{id}` and `GET /api/v1/ratings/venues` all answer `200`;
   - `POST /api/v1/reviews` answers `503 TICKETS_UNAVAILABLE`.
3. It starts Tickets again, and the same `POST` answers `201`.

## OpenAPI

The OpenAPI 3.1 document is generated from the code, so the two cannot drift apart by hand. It is
served live at `/openapi.json`, browsable at `/docs` (Swagger UI) and `/redoc`, and committed as
`openapi.json` (`make openapi` regenerates it).

- **It validates without errors:** `tests/test_openapi.py::test_document_is_valid` runs
  `openapi-spec-validator` on it.
- **The committed file is current:** `test_committed_openapi_json_is_up_to_date` fails until
  `make openapi` is run after an API change.
- **The running service matches it:** `tests/test_contract.py` calls every endpoint and checks
  that each status code is documented for that path and method, and that each body matches the
  documented schema. Between them the calls cover all 27 documented (endpoint, status) pairs.
- **Every error is documented as a problem:** `test_error_responses_are_problems`.

## Errors and input validation

Every error is an RFC 7807 `application/problem+json` body with `title`, `status`, `code` and an
optional `detail` (report §5.2.4). The codes live in one table, `ERRORS` in
`src/review_service/errors.py`. Handlers there also turn framework errors into problems: unknown
paths (`404 NOT_FOUND`), wrong methods (`405 METHOD_NOT_ALLOWED`, with `Allow`) and unexpected
crashes (`500 INTERNAL_ERROR`, without internals in the body).

Input is validated before any work is done, and invalid input is `400 VALIDATION_ERROR` naming the
field (FastAPI's default 422 is replaced and removed from the OpenAPI document):

- ids must be UUIDs, `target` must be `EVENT` or `VENUE`, `rating` an integer from 1 to 5 (strict:
  `"4"` or `true` is rejected), `content` at most 2000 characters;
- `GET /reviews` rejects unknown query parameters, so a typo like `eventID` can't silently list
  every review;
- `userId` always comes from the Gateway's identity headers, never from the body.

## Reads and ratings

`GET /api/v1/reviews/{reviewId}` and `GET /api/v1/reviews` (filters `eventId`, `venueId`, `userId`
and `target`, combinable, newest first) read the `reviews` table; migration 0002 indexes `user_id`
for "my reviews".

Ratings are computed from the reviews on every request and never stored, so they can't disagree
with them. Each is one SQL query: count, average rounded to one decimal place (half up, so 4.25
gives 4.3) and the number of reviews per star, always with the keys 1 to 5. A rating with no
reviews answers `count: 0` and `average: null`, never 404. `GET /api/v1/ratings/venues` returns
every Venue with at least one review in one query, all stamped with the same `stampedAt`, as agreed
with Places (G5).
