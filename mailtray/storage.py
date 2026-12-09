"""Non-secret configuration and poll state; OAuth credentials live in the OS keyring."""

import json
import os
import tempfile
from pathlib import Path


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mail-tray"


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "mail-tray"


def load(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A unique temp name lets the tray and the setup process write the same file at once.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def accounts() -> list[dict]:
    return load(config_dir() / "accounts.json", {"accounts": []})["accounts"]
