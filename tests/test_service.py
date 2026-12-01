"""Service-level tests: business rules against a real SQLite file, no HTTP."""
import pytest

from wallet.service import InsufficientFunds, KeyMismatch, WalletService
from wallet.sqlite_repository import SqliteWalletRepository, init


@pytest.fixture
def svc(db_path):
    init(db_path)
    repo = SqliteWalletRepository(db_path)
    yield WalletService(repo)
    repo.close()


def funded(svc, amount=0):
    a = svc.create_account()["id"]
    if amount:
        svc.deposit(a, amount)
    return a


def test_refused_transfer_leaves_balances_unchanged(svc):
    a, b = funded(svc, 300), funded(svc)
    with pytest.raises(InsufficientFunds):
        svc.transfer(a, b, 500)
    assert (svc.get_account(a)["balance"], svc.get_account(b)["balance"]) == (300, 0)


def test_idempotent_replay_returns_stored_result(svc):
    a, b = funded(svc, 1000), funded(svc)
    first = svc.transfer(a, b, 400, key="k", request_hash="h")
    assert svc.transfer(a, b, 400, key="k", request_hash="h") == first
    assert svc.get_account(a)["balance"] == 600  # applied once


def test_key_reuse_with_different_request_refused(svc):
    a, b = funded(svc, 1000), funded(svc)
    svc.transfer(a, b, 400, key="k", request_hash="h1")
    with pytest.raises(KeyMismatch):
        svc.transfer(a, b, 100, key="k", request_hash="h2")
