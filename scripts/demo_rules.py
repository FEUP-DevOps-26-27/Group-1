"""Who can't review: send production the requests our rules refuse, as real G4 users.

    make demo                             # DEMO_PASSWORD from .env, or it asks for it
    make demo verbose=1                   # also each request as sent, and the answer's body
    make demo reviewer=<email>            # another user who already reviewed something

Each request goes through G4's Gateway with a login token from G4's Users service, like the
frontend's, and carries an X-Request-ID starting with `demo-rules-`. That ID is the request_id
in our logs, so search Render's logs for "demo-rules" to see each request arrive and be refused.

Nothing is created or changed: every request must be refused. The one that could succeed, an
ended Event the user might hold a ticket for, is checked with G3 first and skipped if they do.
The demo accounts share one password: DEMO_PASSWORD (in the git-ignored .env, which `make
demo` reads), or it asks for it once. No token is printed. It exits with 1 if any answer
isn't the expected one.
"""

import argparse
import base64
import json
import os
import sys
from getpass import getpass
from uuid import uuid4

import httpx

GATEWAY = "https://lo3ybtubmd.execute-api.eu-north-1.amazonaws.com"
# Straight to us: G4's Gateway answers a missing token itself (so that 401 never reaches us), and
# it doesn't route /admin.
SERVICE = "https://reviews-service-fhmv.onrender.com/api/v1"
NOT_LOGGED_IN = "UserNotLoggedIn@gmail.com"  # a G4 account that sends no token
NO_TICKETS = "UserWithNoTickets@gmail.com"  # a G4 account with no ticket for any Event
REVIEWER = "johndevops@gmail.com"  # a G4 account that has reviewed something (for the 409)
CANCELLED_EVENT = "5545eeca-7072-43c4-9245-ad8ae15fdd96"  # created and cancelled at G2 for the demo
REVIEWED_EVENT = "e9de885e-99f9-4f7b-a507-137bc5937995"  # ended at G2, reviewed by REVIEWER
HELD_TO_THE_END = {"VALID", "EXPIRED"}  # tickets that count as attending (clients/tickets.py)


class User:
    def __init__(self, email: str, token: str) -> None:
        self.email, self.token = email, token
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        self.id, self.roles = claims["sub"], (claims.get("roles") or "").split(",")
        self.headers = {"Authorization": f"Bearer {token}"}

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles


def demo_password() -> str:
    """The demo accounts' shared password: DEMO_PASSWORD, or asked for once."""
    if not os.environ.get("DEMO_PASSWORD"):
        os.environ["DEMO_PASSWORD"] = getpass("The demo accounts' G4 password: ")
    return os.environ["DEMO_PASSWORD"]


def log_in(http: httpx.Client, email: str) -> User:
    password = demo_password()
    resp = http.post(f"{GATEWAY}/users/login", json={"email": email, "password": password})
    if resp.status_code != 200:
        sys.exit(
            f"Logging in as {email} failed ({resp.status_code}). Register it first, in the "
            "frontend or with POST /users/register through the Gateway."
        )
    user = User(email, resp.json()["access_token"])
    print(f"Logged in as {email}: user {user.id[:8]}…, roles {','.join(user.roles) or '-'}")
    return user


class Checks:
    def __init__(self, http: httpx.Client, verbose: bool = False) -> None:
        self.http, self.verbose, self.failed, self.n = http, verbose, 0, 0
        self.spaced = False  # the last line printed was blank (verbose mode)

    def section(self, title: str) -> None:
        print(title if self.spaced else f"\n{title}")
        self.spaced = False

    def skip(self, why: str) -> None:
        print(f"  skipped: {why}")
        self.spaced = False

    def expect(
        self, label: str, expected: int, method: str, url: str, user: User | None, body=None
    ):
        self.n += 1
        request_id = f"demo-rules-{self.n}-{uuid4().hex[:8]}"
        headers = {"X-Request-ID": request_id} | (user.headers if user else {})
        resp = self.http.request(method, url, headers=headers, json=body)
        try:
            answer = resp.json()
            code = answer.get("code") or answer.get("message") or ""
        except ValueError:
            code = ""
        ok = resp.status_code == expected
        self.failed += not ok
        mark = "ok" if ok else f"!! expected {expected}"
        print(f"  {label:<50} {resp.status_code} {code:<20} {mark:<4}  {request_id}")
        if self.verbose:
            show(method, url, user, body, resp)
            self.spaced = True


def show(method: str, url: str, user: User | None, body, resp: httpx.Response) -> None:
    """The request as sent, naming the token's user instead of printing it, and the answer."""
    print(f"      {method} {url}")
    print(f"      Authorization: {f'Bearer <{user.email} token>' if user else '(none)'}")
    if body is not None:
        print(f"      {json.dumps(body)}")
    print(f"      → {resp.status_code} {resp.text.strip()[:400]}")
    print()


def review(event_id: str, target: str = "EVENT", rating: int = 5) -> dict:
    return {"eventId": event_id, "target": target, "rating": rating}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--no-tickets", default=NO_TICKETS, help="a user with no ticket at all")
    parser.add_argument("--reviewer", default=REVIEWER, help="a user who has reviewed something")
    parser.add_argument("--cancelled-event", default=CANCELLED_EVENT, help="an Event G2 cancelled")
    parser.add_argument(
        "--reviewed-event", default=REVIEWED_EVENT, help="one the reviewer reviewed"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="print each request as sent, and the answer's body"
    )
    args = parser.parse_args()

    with httpx.Client(timeout=60) as http:  # Render's free instance may be waking up
        no_tickets = log_in(http, args.no_tickets)
        reviewer = log_in(http, args.reviewer)
        everyone = http.get(f"{GATEWAY}/reviews").json()
        published = [
            e["eventId"]
            for e in http.get(f"{GATEWAY}/events").json().get("items", [])
            if e.get("status") == "PUBLISHED"
        ]
        check = Checks(http, args.verbose)
        print(f"\n{'request':<52} {'answer':<25} {'':<4}  X-Request-ID (search Render's logs)")

        check.section(f"Not logged in ({NOT_LOGGED_IN} sends no token)")
        body = review(published[0] if published else args.cancelled_event)
        check.expect(
            "POST /reviews through the Gateway (G4 refuses)",
            401,
            "POST",
            f"{GATEWAY}/reviews",
            None,
            body,
        )
        check.expect("POST /reviews straight to us", 401, "POST", f"{SERVICE}/reviews", None, body)

        check.section(f"The Event can't be reviewed ({no_tickets.email})")
        if published:
            check.expect(
                "an Event that hasn't ended (PUBLISHED at G2)",
                422,
                "POST",
                f"{GATEWAY}/reviews",
                no_tickets,
                review(published[0]),
            )
        else:
            check.skip("G2 has no PUBLISHED Event")
        check.expect(
            "an Event G2 cancelled",
            422,
            "POST",
            f"{GATEWAY}/reviews",
            no_tickets,
            review(args.cancelled_event),
        )

        check.section(f"Bad input ({no_tickets.email})")
        check.expect(
            "rating 9",
            400,
            "POST",
            f"{GATEWAY}/reviews",
            no_tickets,
            review(args.cancelled_event, rating=9),
        )
        check.expect(
            "target PLACE",
            400,
            "POST",
            f"{GATEWAY}/reviews",
            no_tickets,
            review(args.cancelled_event, target="PLACE"),
        )

        check.section(f"No ticket for the Event ({no_tickets.email})")
        ended = [r["eventId"] for r in everyone if r["userId"] != no_tickets.id]
        if not ended:
            check.skip("no ended Event has reviews yet")
        else:
            tickets = http.get(
                f"{GATEWAY}/tickets/me",
                headers=no_tickets.headers,
                params={"eventId": ended[0], "pageSize": 100},
            )
            held = None
            if tickets.status_code == 200:
                held = any(t["status"] in HELD_TO_THE_END for t in tickets.json()["items"])
            if held is False:
                check.expect(
                    f"an ended Event ({ended[0][:8]}…)",
                    403,
                    "POST",
                    f"{GATEWAY}/reviews",
                    no_tickets,
                    review(ended[0]),
                )
            else:
                check.skip(
                    f"G3 says this user may hold a ticket for {ended[0][:8]}… "
                    f"({tickets.status_code}), so it could be created"
                )

        check.section(f"Someone else's review ({no_tickets.email})")
        theirs = [r["reviewId"] for r in everyone if r["userId"] != no_tickets.id]
        if not theirs:
            check.skip("no review by another user")
        elif no_tickets.is_admin:
            check.skip("this user is an admin, so it would work")
        else:
            url = f"{GATEWAY}/reviews/{theirs[0]}"
            check.expect("edit it", 403, "PATCH", url, no_tickets, {"rating": 1})
            check.expect("delete it", 403, "DELETE", url, no_tickets)

        check.section(f"Admin only ({no_tickets.email}, straight to us)")
        if no_tickets.is_admin:
            check.skip("this user is an admin")
        else:
            check.expect(
                "GET /admin/dead-letters as a client",
                403,
                "GET",
                f"{SERVICE}/admin/dead-letters",
                no_tickets,
            )

        check.section(f"Already reviewed ({reviewer.email})")
        mine = http.get(f"{GATEWAY}/reviews", params={"userId": reviewer.id}).json()
        # Their review of --reviewed-event (the Event's own first), else any of theirs.
        mine.sort(key=lambda r: (r["eventId"] != args.reviewed_event, r["target"] != "EVENT"))
        if not mine:
            check.skip(f"{reviewer.email} has no review yet: write one in the frontend first")
        else:
            check.expect(
                f"review the same again ({mine[0]['target']} of {mine[0]['eventId'][:8]}…)",
                409,
                "POST",
                f"{GATEWAY}/reviews",
                reviewer,
                review(mine[0]["eventId"], mine[0]["target"]),
            )

    print(f"\n{check.n - check.failed} of {check.n} refused as expected.")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
