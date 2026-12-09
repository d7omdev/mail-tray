import pytest

from mailtray import secret_store


@pytest.fixture(autouse=True)
def no_real_secret_service(monkeypatch):
    """Tests must never read or write the developer's real desktop keyring."""
    monkeypatch.setattr(secret_store, '_bus', lambda: None)
