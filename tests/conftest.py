import pytest
from fastapi.testclient import TestClient

from wallet.app import app


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("WALLET_DB_PATH", path)
    return path


@pytest.fixture
def client(db_path):
    with TestClient(app) as c:
        yield c
