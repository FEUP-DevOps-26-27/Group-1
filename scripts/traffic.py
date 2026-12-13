"""Send a mix of requests to the API for a while, to watch the Grafana dashboard (`make traffic`).

Mostly reads (reviews, ratings), plus some answers the dashboard counts as errors: unknown reviews
(404), writes without a login (401) and bad input (400/422). Needs the API on --url.
"""

import argparse
import random
import time
from uuid import uuid4

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default="http://localhost:8000", help="the API's base URL")
    parser.add_argument("--seconds", type=float, default=60, help="how long to run")
    parser.add_argument("--rate", type=float, default=10, help="requests per second")
    args = parser.parse_args()

    api = f"{args.url.rstrip('/')}/api/v1"
    requests = [
        (40, lambda: ("GET", f"{api}/ratings/venues", None)),
        (20, lambda: ("GET", f"{api}/reviews", None)),
        (15, lambda: ("GET", f"{api}/ratings/events/{uuid4()}", None)),
        (10, lambda: ("GET", f"{api}/reviews/{uuid4()}", None)),  # 404
        (5, lambda: ("GET", f"{api}/reviews?eventId=not-a-uuid", None)),  # 400
        (5, lambda: ("POST", f"{api}/reviews", {"eventId": str(uuid4()), "rating": 5})),  # 401
        (5, lambda: ("GET", f"{api}/ratings/venues/{uuid4()}", None)),
    ]
    weights = [w for w, _ in requests]
    statuses: dict[int, int] = {}
    deadline = time.monotonic() + args.seconds
    with httpx.Client(timeout=5) as client:
        while time.monotonic() < deadline:
            method, url, body = random.choices(requests, weights)[0][1]()
            try:
                status = client.request(method, url, json=body).status_code
            except httpx.HTTPError:
                status = 0
            statuses[status] = statuses.get(status, 0) + 1
            time.sleep(random.expovariate(args.rate))
    print("Responses by status:", dict(sorted(statuses.items())))


if __name__ == "__main__":
    main()
