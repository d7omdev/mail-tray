"""Read-only REST clients for recent Inbox mail and unread counts."""

import time
from html import unescape
from urllib.parse import quote

import requests

from .auth import token_for
from .core import Message


def get(url: str, token: str, provider: str, **params: object) -> dict:
    prefix = "Bearer" if provider == "gmail" else "Zoho-oauthtoken"
    response = requests.get(url, headers={"Authorization": f"{prefix} {token}"},
                            params=params or None, timeout=20)
    response.raise_for_status()
    data = response.json()
    if provider == "zoho" and str(data.get("status", {}).get("code", "200")) != "200":
        raise RuntimeError("Zoho Mail API rejected the request")
    return data


def inbox_url(account: dict) -> str:
    """Open the selected account's Inbox in its web client."""
    if account["provider"] == "gmail":
        return f"https://mail.google.com/mail/u/?authuser={quote(account['email'], safe='')}#inbox"
    if account["provider"] == "zoho":
        region = account["region"]
        if region not in ("com", "eu", "in", "com.au", "jp", "ca", "com.cn"):
            raise ValueError("Unsupported Zoho region")
        return f"https://mail.zoho.{region}/zm/#mail/folder/inbox"
    raise ValueError("Unsupported mail provider")


# Per-mailbox metadata cache so each poll only fetches messages it hasn't seen;
# fetching all 50 serially every poll delayed notifications by many seconds.
# Message.unread may go stale for cached entries; the UI uses the label count instead.
_gmail_cache: dict[str, dict[str, Message]] = {}


def gmail_mail(account: dict, token: str) -> tuple[list[Message], int]:
    base = "https://gmail.googleapis.com/gmail/v1/users/me"
    listing = get(f"{base}/messages", token, "gmail", labelIds="INBOX", maxResults=50)
    labels = get(f"{base}/labels/INBOX", token, "gmail")
    cache = _gmail_cache.get(account["email"], {})
    result = []
    for item in listing.get("messages", []):
        if item["id"] in cache:
            result.append(cache[item["id"]])
            continue
        detail = get(f"{base}/messages/{quote(item['id'], safe='')}", token, "gmail",
                     format="metadata", metadataHeaders=["From", "Subject"])
        headers = {h["name"].lower(): h["value"] for h in detail.get("payload", {}).get("headers", [])}
        url = f"https://mail.google.com/mail/u/?authuser={quote(account['email'], safe='')}#all/{quote(detail['threadId'], safe='')}"
        result.append(Message(item["id"], headers.get("from", "Unknown sender"),
                              headers.get("subject", "(no subject)"), url,
                              "UNREAD" in detail.get("labelIds", []),
                              unescape(detail.get("snippet", ""))))
    _gmail_cache[account["email"]] = {message.id: message for message in result}
    return result, int(labels.get("messagesUnread", 0))


_zoho_inbox: dict[str, str] = {}
ZOHO_UNREAD_MAX_AGE = 60
_zoho_unread: dict[str, tuple[float, tuple, int]] = {}


def zoho_inbox_id(root: str, aid: str, token: str) -> str:
    """Folder IDs are stable, so look the Inbox up once instead of every poll."""
    if root + aid not in _zoho_inbox:
        folders = get(f"{root}/{aid}/folders", token, "zoho")["data"]
        inbox = next((folder for folder in folders if folder.get("folderType") == "Inbox" and
                      str(folder.get("path", "")).lower() == "/inbox"), None)
        if inbox is None:
            raise RuntimeError("Zoho Inbox folder not found")
        _zoho_inbox[root + aid] = inbox["folderId"]
    return _zoho_inbox[root + aid]


def zoho_mail(account: dict, token: str) -> tuple[list[Message], int]:
    host = f"https://mail.zoho.{account['region']}"
    root = f"{host}/api/accounts"
    aid = quote(account["account_id"], safe="")
    base = f"{root}/{aid}/messages/view"
    folder_id = zoho_inbox_id(root, aid, token)
    try:
        data = get(base, token, "zoho", folderId=folder_id, start=1, limit=50)
    except Exception:
        _zoho_inbox.pop(root + aid, None)  # Re-discover the Inbox next poll if it moved.
        raise
    # Zoho does not document stable per-message web URLs; open the Inbox instead.
    messages = [Message(str(row["messageId"]), unescape(row.get("fromAddress") or row.get("sender") or "Unknown sender"),
                        unescape(row.get("subject") or "(no subject)"), f"{host}/zm/#mail/folder/inbox",
                        str(row.get("status")) == "0", unescape(row.get("summary") or ""))
                for row in data.get("data", [])]
    # The unread count costs a second request, so refetch it only when the newest 50 change
    # (new mail, or one of them read/unread) or it's older than ZOHO_UNREAD_MAX_AGE.
    # Halving requests per check lets Zoho be checked more often at the same load.
    snapshot = tuple((m.id, m.unread) for m in messages)
    cached = _zoho_unread.get(root + aid)
    if cached and cached[1] == snapshot and time.monotonic() - cached[0] < ZOHO_UNREAD_MAX_AGE:
        return messages, cached[2]
    unread = get(base, token, "zoho", folderId=folder_id, status="unread", start=1, limit=200)
    count = len(unread.get("data", []))
    _zoho_unread[root + aid] = (time.monotonic(), snapshot, count)
    return messages, count


def fetch(account: dict) -> tuple[list[Message], int]:
    token = token_for(account)
    if account["provider"] == "gmail":
        return gmail_mail(account, token)
    return zoho_mail(account, token)
