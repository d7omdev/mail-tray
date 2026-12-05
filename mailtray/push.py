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
GMAIL_PUBLISHER = "serviceAccount:gmail-api-push@system.gserviceaccount.com"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def watch(account: dict, topic: str) -> None:
    response = requests.post(f"{GMAIL}/watch", headers=_headers(token_for(account)), timeout=20,
                             json={"topicName": topic, "labelIds": ["INBOX"],
                                   "labelFilterBehavior": "INCLUDE"})
    response.raise_for_status()


def ensure_resources(account: dict, topic: str, subscription: str) -> None:
    """Create the topic and pull subscription and let Gmail publish, so users skip gcloud.

    Idempotent: existing resources (409) are kept, and the IAM policy is only extended.
    """
    headers = _headers(token_for(account))

    def put(name: str, body: dict) -> None:
        response = requests.put(f"{PUBSUB}/{name}", headers=headers, json=body, timeout=20)
        if response.status_code != 409:
            response.raise_for_status()

    put(topic, {})
    # Version 3 so conditional bindings round-trip intact when the policy is written back.
    response = requests.get(f"{PUBSUB}/{topic}:getIamPolicy", headers=headers, timeout=20,
                            params={"options.requestedPolicyVersion": 3})
    response.raise_for_status()
    policy = response.json()
    policy["version"] = max(3, policy.get("version", 1))
    bindings = policy.setdefault("bindings", [])
    # A conditional binding wouldn't let Gmail publish unconditionally; only extend a plain one.
    publisher = next((b for b in bindings if b.get("role") == "roles/pubsub.publisher"
                      and "condition" not in b), None)
    if publisher is None:
        bindings.append({"role": "roles/pubsub.publisher", "members": [GMAIL_PUBLISHER]})
    elif GMAIL_PUBLISHER not in publisher.setdefault("members", []):
        publisher["members"].append(GMAIL_PUBLISHER)
    else:
        policy = None
    if policy is not None:  # The etag in policy makes a concurrent edit fail instead of being lost.
        requests.post(f"{PUBSUB}/{topic}:setIamPolicy", headers=headers, json={"policy": policy},
                      timeout=20).raise_for_status()
    # Short retention: events only matter while Mail Tray is running.
    put(subscription, {"topic": topic, "messageRetentionDuration": "600s"})
    response = requests.get(f"{PUBSUB}/{subscription}", headers=headers, timeout=20)
    response.raise_for_status()
    if response.json().get("topic") != topic:  # An existing subscription on another topic never sees events.
        raise RuntimeError("The mail-tray subscription belongs to a different topic; delete it in the Cloud console")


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


def _log(what: str, exc: Exception | None, delay: int) -> str:
    """Print the failure for the terminal and return a short reason for the setup page."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    hint = " — add the Gmail account again in setup to grant Pub/Sub access" if status in (401, 403) else ""
    # Never print the exception text: request errors can include URLs with account data.
    print(f"Mail Tray: Gmail push {what} failed ({type(exc).__name__} {status or ''}){hint}; "
          f"timer checks continue, retrying in {delay}s", file=sys.stderr)
    if status in (401, 403):
        return "Pub/Sub refused access. Add your Gmail account again and allow Pub/Sub."
    if status == 404:
        return "The Pub/Sub topic or subscription is missing. Check that the Pub/Sub API is enabled."
    return "Can't reach Pub/Sub right now. Retrying."


def run(accounts: Callable[[], list[dict]], topic: str, subscription: str,
        wake: Callable[[], None], stop: threading.Event,
        report: Callable[[str], None] = lambda reason: None) -> None:
    """report("") means push is working; any other text is why it isn't."""
    watched: dict[str, float] = {}
    watching: set[str] = set()  # Accounts whose latest watch succeeded.
    next_ensure: float | None = 0.0
    failures = 0
    while not stop.is_set():
        gmail = [a for a in accounts() if a["provider"] == "gmail"]
        if not gmail:
            stop.wait(30)
            continue
        # Re-checked before each step: an old thread must not re-point Gmail after settings change.
        if stop.is_set():
            break
        if next_ensure is not None and time.time() >= next_ensure:
            for account in gmail:  # Needs an account that owns the project; try each.
                try:
                    ensure_resources(account, topic, subscription)
                    next_ensure = None
                    break
                except Exception as exc:
                    _log(f"topic setup with {account['email']}", exc, WATCH_RETRY_SECONDS)
            else:
                next_ensure = time.time() + WATCH_RETRY_SECONDS
        for account in gmail:  # One unauthorized account must not stop push for the others.
            if stop.is_set():
                return
            if time.time() - watched.get(account["id"], 0) > WATCH_RENEW_SECONDS:
                try:
                    watch(account, topic)
                    watched[account["id"]] = time.time()
                    watching.add(account["id"])
                except Exception as exc:
                    # Retry this account's watch in WATCH_RETRY_SECONDS rather than every loop pass.
                    watched[account["id"]] = time.time() - WATCH_RENEW_SECONDS + WATCH_RETRY_SECONDS
                    watching.discard(account["id"])
                    _log(f"watch for {account['email']}", exc, WATCH_RETRY_SECONDS)
        if watching and not failures:
            report("")  # Gmail accepted the watch and nothing has failed; pull may now wait for mail.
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
            if getattr(getattr(error, "response", None), "status_code", None) == 404:
                next_ensure = 0.0  # Topic or subscription deleted in the console: recreate it.
            failures += 1
            delay = min(MAX_BACKOFF_SECONDS, 5 * 2 ** failures)
            report(_log("pull", error, delay))
            stop.wait(delay)
            continue
        failures = 0
        report("")
        if pulled:
            wake()
        elif time.monotonic() - started < 1:
            stop.wait(1)  # Pull may return empty at once; never spin.
