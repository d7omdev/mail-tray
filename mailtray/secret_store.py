"""Where OAuth sign-ins live: the desktop keyring, pinned to the stable Login collection.

Some setups keep replacing the "default" collection with a new empty one (gnome-keyring
can create Default_1, Default_2, ... when the alias breaks). Saving to whatever is default
then silently loses sign-ins. So we save to Login, which the desktop unlocks at login,
and look in every unlocked collection, so older saves are still found.
Without a Secret Service (other OSes), python-keyring's normal backend is used.
"""

import contextlib

import keyring

SERVICE = "mail-tray"
LOGIN_COLLECTION = "/org/freedesktop/secrets/collection/login"


def _bus():
    """A Secret Service connection, or None when there isn't one (e.g. macOS, no D-Bus)."""
    try:
        import secretstorage
        bus = secretstorage.dbus_init()
        if not secretstorage.check_service_availability(bus):
            bus.close()
            return None
        return bus
    except Exception:
        return None


def _attributes(account_id: str) -> dict[str, str]:
    # The same attributes python-keyring writes, so entries saved by older versions match.
    return {"service": SERVICE, "username": account_id}


def _items(bus, account_id: str) -> list:
    """This account's unlocked entries, Login collection first."""
    import secretstorage
    items = [item for item in secretstorage.search_items(bus, _attributes(account_id))
             if not item.is_locked()]
    return sorted(items, key=lambda item: not item.item_path.startswith(LOGIN_COLLECTION + "/"))


def _target_collection(bus):
    import secretstorage
    try:
        collection = secretstorage.Collection(bus, LOGIN_COLLECTION)
    except secretstorage.exceptions.ItemNotFoundException:
        collection = secretstorage.get_default_collection(bus)
    if collection.is_locked() and collection.unlock():  # unlock() returns True if dismissed.
        raise RuntimeError("The desktop keyring is locked. Unlock it and try again.")
    return collection


@contextlib.contextmanager
def _keyring_errors(action: str):
    """Turn Secret Service failures into one clear message for the setup page and tray."""
    import secretstorage
    try:
        yield
    except secretstorage.exceptions.SecretStorageException as exc:
        raise RuntimeError(f"Could not {action} the desktop keyring. Unlock it and try again.") from exc


def get(account_id: str) -> str | None:
    bus = _bus()
    if bus is None:
        return keyring.get_password(SERVICE, account_id)
    with contextlib.closing(bus), _keyring_errors("read from"):
        items = _items(bus, account_id)
        return items[0].get_secret().decode() if items else None


def put(account_id: str, value: str) -> None:
    bus = _bus()
    if bus is None:
        keyring.set_password(SERVICE, account_id, value)
        return
    with contextlib.closing(bus):
        # Outside _keyring_errors so its specific "locked" message is not rewrapped.
        collection = _target_collection(bus)
        with _keyring_errors("save to"):
            saved = collection.create_item(f"Mail Tray sign-in for {account_id}", _attributes(account_id),
                                           value.encode(), replace=True)
            # Drop copies in other collections so a stale token can never be read instead.
            for item in _items(bus, account_id):
                if item.item_path != saved.item_path:
                    item.delete()


def delete(account_id: str) -> None:
    bus = _bus()
    if bus is None:
        if keyring.get_password(SERVICE, account_id) is not None:
            keyring.delete_password(SERVICE, account_id)
        return
    with contextlib.closing(bus), _keyring_errors("remove from"):
        for item in _items(bus, account_id):
            item.delete()
