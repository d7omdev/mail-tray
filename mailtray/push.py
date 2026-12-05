"""Instant Gmail: Gmail publishes to your Pub/Sub topic; we pull and wake the poller.

Pub/Sub pull needs no public URL, which a desktop app doesn't have. The push only
says "something changed"; the normal fetch still decides what's new, so a missed
event costs at most one poll interval.
"""

import sys
import threading
import time
from collections.abc import Callable

import requests

from .auth import token_for

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PUBSUB = "https://pubsub.googleapis.com/v1"
# Gmail watches expire after 7 days; renewing daily keeps a wide margin.
WATCH_RENEW_SECONDS = 24 * 3600
MAX_BACKOFF_SECONDS = 300
WATCH_RETRY_SECONDS = 300


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def watch(account: dict, topic: str) -> None:
    response = requests.post(f"{GMAIL}/watch", headers=_headers(token_for(account)), timeout=20,
                             json={"topicName": topic, "labelIds": ["INBOX"],
                                   "labelFilterBehavior": "INCLUDE"})
    response.raise_for_status()


def pull(account: dict, subscription: str) -> int:
    """Block until Pub/Sub has events (or its bounded wait ends); ack them; return the count."""
    token = token_for(account)
    response = requests.post(f"{PUBSUB}/{subscription}:pull", headers=_headers(token),
                             json={"maxMessages": 100}, timeout=120)
    response.raise_for_status()
    ack_ids = [m["ackId"] for m in response.json().get("receivedMessages", [])]
    if ack_ids:
        requests.post(f"{PUBSUB}/{subscription}:acknowledge", headers=_headers(token),
                      json={"ackIds": ack_ids}, timeout=20).raise_for_status()
    return len(ack_ids)


def _log(what: str, exc: Exception, delay: int) -> None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    hint = " — add the Gmail account again in setup to grant Pub/Sub access" if status in (401, 403) else ""
    # Never print the exception text: request errors can include URLs with account data.
    print(f"Mail Tray: Gmail push {what} failed ({type(exc).__name__} {status or ''}){hint}; "
          f"timer checks continue, retrying in {delay}s", file=sys.stderr)


def run(accounts: Callable[[], list[dict]], topic: str, subscription: str,
        wake: Callable[[], None], stop: threading.Event) -> None:
    watched: dict[str, float] = {}
    failures = 0
    while not stop.is_set():
        gmail = [a for a in accounts() if a["provider"] == "gmail"]
        if not gmail:
            stop.wait(30)
            continue
        for account in gmail:  # One unauthorized account must not stop push for the others.
            if time.time() - watched.get(account["id"], 0) > WATCH_RENEW_SECONDS:
                try:
                    watch(account, topic)
                    watched[account["id"]] = time.time()
                except Exception as exc:
                    # Retry this account's watch in WATCH_RETRY_SECONDS rather than every loop pass.
                    watched[account["id"]] = time.time() - WATCH_RENEW_SECONDS + WATCH_RETRY_SECONDS
                    _log(f"watch for {account['email']}", exc, WATCH_RETRY_SECONDS)
        pulled, error = None, None
        started = time.monotonic()
        # Any account with Pub/Sub access can pull events for all of them; use the first that works.
        for account in gmail:
            try:
                pulled = pull(account, subscription)
                break
            except Exception as exc:
                error = exc
        if pulled is None:
            failures += 1
            delay = min(MAX_BACKOFF_SECONDS, 5 * 2 ** failures)
            _log("pull", error, delay)
            stop.wait(delay)
            continue
        failures = 0
        if pulled:
            wake()
        elif time.monotonic() - started < 1:
            stop.wait(1)  # Pull may return empty at once; never spin.
