"""Human-editable, non-secret XDG settings; account records stay in accounts.json."""

import configparser
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .storage import config_dir


@dataclass(frozen=True)
class Settings:
    poll_interval_seconds: int = 60
    open_setup_on_first_run: bool = True
    notifications_enabled: bool = True
    show_preview: bool = True
    recent_items: int = 10
    push_topic: str = ""
    push_subscription: str = ""


def settings_path() -> Path:
    return config_dir() / "settings.ini"


def load_settings() -> Settings:
    """Create defaults once, preserve user edits, reject invalid values explicitly."""
    path = settings_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    defaults = Settings()
    text = ("# Mail Tray settings (no secrets). Restart Mail Tray after changes.\n"
            "# Accounts: accounts.json; OAuth secrets: desktop keyring.\n\n"
            "[General]\n"
            f"poll_interval_seconds = {defaults.poll_interval_seconds}\n"
            f"open_setup_on_first_run = {str(defaults.open_setup_on_first_run).lower()}\n\n"
            "[Notifications]\n"
            f"enabled = {str(defaults.notifications_enabled).lower()}\n"
            f"show_preview = {str(defaults.show_preview).lower()}\n\n"
            "[Tray]\n"
            f"recent_items = {defaults.recent_items}\n\n"
            "[Gmail push]\n"
            "# Optional instant Gmail notifications; see README \"Instant Gmail notifications\".\n"
            "topic = \n"
            "subscription = \n")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
    config = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as file:
            config.read_file(file)
        poll = config.getint("General", "poll_interval_seconds", fallback=defaults.poll_interval_seconds)
        recent = config.getint("Tray", "recent_items", fallback=defaults.recent_items)
        if not 2 <= poll <= 3600 or not 1 <= recent <= 30:
            raise ValueError("poll_interval_seconds must be 2–3600 and recent_items must be 1–30")
        topic = config.get("Gmail push", "topic", fallback="").strip()
        subscription = config.get("Gmail push", "subscription", fallback="").strip()
        validate_push(topic, subscription)
        return Settings(
            poll_interval_seconds=poll,
            open_setup_on_first_run=config.getboolean("General", "open_setup_on_first_run",
                                                  fallback=defaults.open_setup_on_first_run),
            notifications_enabled=config.getboolean("Notifications", "enabled",
                                                    fallback=defaults.notifications_enabled),
            show_preview=config.getboolean("Notifications", "show_preview",
                                           fallback=defaults.show_preview),
            recent_items=recent,
            push_topic=topic,
            push_subscription=subscription,
        )
    except (ValueError, configparser.Error) as exc:
        raise ValueError(f"Invalid Mail Tray settings in {path}: {exc}") from exc


def validate_push(topic: str, subscription: str) -> None:
    if topic and not re.fullmatch(r"projects/[a-z0-9-]+/topics/[A-Za-z0-9._~%+-]+", topic):
        raise ValueError("Gmail push topic must look like projects/PROJECT/topics/NAME")
    if subscription and not re.fullmatch(r"projects/[a-z0-9-]+/subscriptions/[A-Za-z0-9._~%+-]+", subscription):
        raise ValueError("Gmail push subscription must look like projects/PROJECT/subscriptions/NAME")
    if bool(topic) != bool(subscription):
        raise ValueError("Gmail push needs both topic and subscription, or neither")


_save_lock = threading.Lock()


def save_push(topic: str, subscription: str) -> None:
    """Set [Gmail push] in place so the user's other settings and comments survive."""
    validate_push(topic, subscription)
    with _save_lock:  # The setup server handles requests in parallel.
        load_settings()  # Creates the file if needed and refuses to touch an invalid one.
        path = settings_path().resolve()  # Keep a dotfile-manager symlink intact.
        values = {"topic": topic, "subscription": subscription}
        lines, in_section, found = [], False, False
        # Match the way configparser reads: case-insensitive keys, trailing text after headers.
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            header = re.match(r"\[([^\]]+)\]", stripped)
            if header:
                if in_section:
                    lines.extend(f"{key} = {value}" for key, value in values.items())
                    values = {}
                in_section = header.group(1) == "Gmail push"
                found = found or in_section
            elif in_section and re.match(r"(topic|subscription)\s*[=:]", stripped, re.IGNORECASE):
                continue  # Rewritten at the end of the section.
            lines.append(line)
        if not found:
            lines += ["", "[Gmail push]"]
        lines.extend(f"{key} = {value}" for key, value in values.items())
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".settings-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write("\n".join(lines) + "\n")
            check = configparser.ConfigParser(interpolation=None)
            check.read(tmp, encoding="utf-8")  # Never replace a good file with an unreadable one.
            if check.get("Gmail push", "topic", fallback="").strip() != topic:
                raise ValueError("Could not update settings.ini safely; edit it by hand")
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
