import sys
import types

import pytest

from mailtray import secret_store

LOGIN = secret_store.LOGIN_COLLECTION
DEFAULT = '/org/freedesktop/secrets/collection/Default_5f2'
OLD = '/org/freedesktop/secrets/collection/Default'


class SecretStorageError(Exception):
    pass


class NotFound(SecretStorageError):
    pass


class FakeService:
    """In-memory Secret Service: collections hold items; some collections may be locked."""

    def __init__(self, collections, locked=()):
        self.items = []  # [path, attributes, secret]
        self.collections = set(collections)
        self.locked = set(locked)
        self.counter = 0

    def add(self, collection, account_id, secret):
        self.counter += 1
        path = f'{collection}/{self.counter}'
        self.items.append([path, secret_store._attributes(account_id), secret])
        return path


def install_fake(monkeypatch, service, default=DEFAULT):
    class Item:
        def __init__(self, entry):
            self.entry = entry
            self.item_path = entry[0]

        def is_locked(self):
            return self.item_path.rsplit('/', 1)[0] in service.locked

        def get_secret(self):
            return self.entry[2]

        def delete(self):
            service.items.remove(self.entry)

    class Collection:
        def __init__(self, bus, path):
            if path not in service.collections:
                raise NotFound(path)
            self.path = path

        def is_locked(self):
            return self.path in service.locked

        def unlock(self):
            return True  # The user dismissed the prompt.

        def create_item(self, label, attributes, secret, replace=False):
            for entry in service.items:
                if entry[0].startswith(self.path + '/') and entry[1] == attributes and replace:
                    entry[2] = secret
                    return Item(entry)
            path = service.add(self.path, attributes['username'], secret)
            return Item(next(e for e in service.items if e[0] == path))

    fake = types.SimpleNamespace(
        search_items=lambda bus, attributes: [Item(e) for e in service.items if e[1] == attributes],
        Collection=Collection,
        get_default_collection=lambda bus: Collection(bus, default),
        exceptions=types.SimpleNamespace(ItemNotFoundException=NotFound, SecretStorageException=SecretStorageError),
    )
    monkeypatch.setitem(sys.modules, 'secretstorage', fake)
    monkeypatch.setattr(secret_store, '_bus', lambda: types.SimpleNamespace(close=lambda: None))


def test_finds_sign_in_saved_in_a_collection_that_is_no_longer_default(monkeypatch):
    service = FakeService({LOGIN, DEFAULT, OLD})
    service.add(OLD, 'gmail:x', b'old-default-token')
    install_fake(monkeypatch, service)
    assert secret_store.get('gmail:x') == 'old-default-token'


def test_saves_to_login_and_removes_stale_copies_elsewhere(monkeypatch):
    service = FakeService({LOGIN, DEFAULT, OLD})
    service.add(OLD, 'gmail:x', b'stale')
    service.add(OLD, 'zoho:y', b'other account')
    install_fake(monkeypatch, service)
    secret_store.put('gmail:x', 'fresh')
    mine = [e for e in service.items if e[1]['username'] == 'gmail:x']
    assert [(e[0].rsplit('/', 1)[0], e[2]) for e in mine] == [(LOGIN, b'fresh')]
    assert secret_store.get('zoho:y') == 'other account'  # Other accounts untouched.


def test_prefers_login_copy_and_skips_locked_collections(monkeypatch):
    locked = '/org/freedesktop/secrets/collection/Default_5f1'
    service = FakeService({LOGIN, DEFAULT, locked}, locked={locked})
    service.add(locked, 'gmail:x', b'unreadable')
    service.add(DEFAULT, 'gmail:x', b'default-copy')
    service.add(LOGIN, 'gmail:x', b'login-copy')
    install_fake(monkeypatch, service)
    assert secret_store.get('gmail:x') == 'login-copy'
    secret_store.delete('gmail:x')
    assert secret_store.get('gmail:x') is None
    assert len(service.items) == 1  # Only the locked copy remains; it can't be read or deleted.


def test_falls_back_to_default_without_login_collection_and_refuses_when_locked(monkeypatch):
    service = FakeService({DEFAULT})
    install_fake(monkeypatch, service)
    secret_store.put('gmail:x', 'token')
    assert service.items[0][0].startswith(DEFAULT + '/')
    service.locked.add(DEFAULT)
    with pytest.raises(RuntimeError, match='locked'):
        secret_store.put('gmail:x', 'token2')
