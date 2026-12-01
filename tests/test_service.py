"""Service-level tests: business rules against a real SQLite file, no HTTP."""
import pytest

from wallet.service import InsufficientFunds, InvalidRequest, KeyMismatch, WalletService
from wallet.sqlite_repository import MAX_BALANCE, SqliteWalletRepository, init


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


# SQLite would turn an overflowing add into a float without any error.
def test_balance_cannot_overflow(svc):
    a, b = funded(svc, 100), funded(svc)
    svc.repo.conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (MAX_BALANCE - 5, b))
    with pytest.raises(InvalidRequest):
        svc.deposit(b, 10)
    with pytest.raises(InvalidRequest):
        svc.transfer(a, b, 10)
    assert svc.get_account(b)["balance"] == MAX_BALANCE - 5
    assert svc.get_account(a)["balance"] == 100  # the failed transfer's debit rolled back
    svc.deposit(b, 5)  # landing exactly on the limit is allowed
    assert svc.get_account(b)["balance"] == MAX_BALANCE


# Idempotency is check-then-write; it is only safe because writers are serialized.
# Ten simultaneous requests with one key must move the money exactly once.
def test_concurrent_same_key_applies_once(svc, db_path):
    from concurrent.futures import ThreadPoolExecutor

    a, b = funded(svc, 1000), funded(svc)

    def send(_):
        repo = SqliteWalletRepository(db_path)
        try:
            return WalletService(repo).transfer(a, b, 400, key="k", request_hash="h")
        finally:
            repo.close()

    with ThreadPoolExecutor(10) as ex:
        results = list(ex.map(send, range(10)))
    assert all(r == results[0] for r in results)
    assert (svc.get_account(a)["balance"], svc.get_account(b)["balance"]) == (600, 400)


def test_key_reuse_with_different_request_refused(svc):
    a, b = funded(svc, 1000), funded(svc)
    svc.transfer(a, b, 400, key="k", request_hash="h1")
    with pytest.raises(KeyMismatch):
        svc.transfer(a, b, 100, key="k", request_hash="h2")
