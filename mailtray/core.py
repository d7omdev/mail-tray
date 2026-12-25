"""Notification deduplication independent of the GUI and network."""

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Message:
    id: str
    sender: str
    subject: str
    url: str
    unread: bool = True
    snippet: str = ""


CODE_HINT = re.compile(r"\b(code|otp|passcode|pin|verif\w*|one[- ]time|2fa|security|login|sign[- ]in)\b|رمز|كود", re.I)
# 4-8 digits, optionally split once by a space or dash (123 456, 123-456); not part of a longer number.
CODE = re.compile(r"(?<!\d-)(?<![\d\w])(\d{3,4}[- ]\d{3,4}|\d{4,8})(?![\d\w-])")


def find_code(message: Message) -> str | None:
    """A verification code in the subject or preview text, only when the mail looks like it sends one."""
    for text in (message.subject, message.snippet):
        if not CODE_HINT.search(text):
            continue
        match = CODE.search(text)
        if match:
            return re.sub(r"[- ]", "", match.group(1))
    return None


@dataclass
class SeenState:
    initialized: bool = False
    ids: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "SeenState":
        return cls(bool(data.get("initialized")), [str(i) for i in data.get("ids", [])][:1000])

    def to_dict(self) -> dict:
        return {"initialized": self.initialized, "ids": self.ids}


def reconcile(state: SeenState, messages: list[Message]) -> list[Message]:
    known = set(state.ids)
    fresh = [message for message in reversed(messages) if message.id not in known]
    result = fresh if state.initialized else []
    state.ids = list(dict.fromkeys([*(m.id for m in messages), *state.ids]))[:1000]
    state.initialized = True
    return result
