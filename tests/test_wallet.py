import pytest


def new_account(client, deposit=0):
    """Create an account through the API, optionally funded. Returns its id."""
    acc = client.post("/accounts").json()
    if deposit:
        assert client.post(f"/accounts/{acc['id']}/deposits", json={"amount": deposit}).status_code == 201
    return acc["id"]


def balance(client, acc_id):
    return client.get(f"/accounts/{acc_id}").json()["balance"]


def test_transfer_succeeds(client):
    a, b = new_account(client, 1000), new_account(client)
    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 400})
    assert r.status_code == 201
    assert (balance(client, a), balance(client, b)) == (600, 400)


def test_transfer_refused_when_insufficient(client):
    a, b = new_account(client, 300), new_account(client)
    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 500})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "insufficient_funds"
    # Refusal must leave both sides untouched.
    assert (balance(client, a), balance(client, b)) == (300, 0)


# Zero, negative, fractional paise, numeric strings and booleans are all refused.
@pytest.mark.parametrize("amount", [0, -5, 1.5, "100", True])
def test_invalid_amounts_rejected(client, amount):
    a, b = new_account(client, 1000), new_account(client)
    r = client.post(f"/accounts/{a}/deposits", json={"amount": amount})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"
    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": b, "amount": amount})
    assert r.status_code == 422
    assert (balance(client, a), balance(client, b)) == (1000, 0)


def test_self_transfer_rejected(client):
    a = new_account(client, 1000)
    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": a, "amount": 10})
    assert r.status_code == 422
    assert balance(client, a) == 1000


def test_unknown_account(client):
    a = new_account(client, 100)
    assert client.get("/accounts/999").status_code == 404
    assert client.post("/accounts/999/deposits", json={"amount": 5}).status_code == 404
    r = client.post("/transfers", json={"from_account_id": a, "to_account_id": 999, "amount": 5})
    assert r.status_code == 404
    assert balance(client, a) == 100


def test_idempotent_transfer(client):
    a, b = new_account(client, 1000), new_account(client)
    body = {"from_account_id": a, "to_account_id": b, "amount": 400}
    h = {"Idempotency-Key": "k1"}
    r1 = client.post("/transfers", json=body, headers=h)
    r2 = client.post("/transfers", json=body, headers=h)
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    # Sent twice, applied once.
    assert (balance(client, a), balance(client, b)) == (600, 400)
    # Same key with a different body is a client bug, not a replay.
    r3 = client.post("/transfers", json={**body, "amount": 100}, headers=h)
    assert r3.status_code == 422
    assert r3.json()["error"]["code"] == "idempotency_key_mismatch"
    assert balance(client, a) == 600


def test_concurrent_transfers_conserve_money(client, db_path):
    """200 random transfers on 20 threads: total stays 50,000 and nothing goes negative."""
    import random
    from concurrent.futures import ThreadPoolExecutor

    from wallet.service import InsufficientFunds, WalletService
    from wallet.sqlite_repository import SqliteWalletRepository

    ids = [new_account(client, 10_000) for _ in range(5)]

    def work(_):
        a, b = random.sample(ids, 2)
        amt = random.randint(1, 3000)
        # Each worker gets its own connection, like each HTTP request does.
        repo = SqliteWalletRepository(db_path)
        try:
            WalletService(repo).transfer(a, b, amt)
            return amt
        except InsufficientFunds:
            return 0
        finally:
            repo.close()

    with ThreadPoolExecutor(20) as ex:
        done = list(ex.map(work, range(200)))

    balances = [balance(client, i) for i in ids]
    assert sum(balances) == 50_000
    assert min(balances) >= 0
    # The ledger must agree with what the workers saw succeed.
    repo = SqliteWalletRepository(db_path)
    ledger = repo.conn.execute(
        "SELECT COALESCE(SUM(amount),0), COUNT(*) FROM transactions WHERE kind='transfer'"
    ).fetchone()
    repo.close()
    assert ledger[0] == sum(done)
    assert ledger[1] == sum(1 for d in done if d)


def test_data_survives_restart(db_path):
    from fastapi.testclient import TestClient

    from wallet.app import app

    # Two separate app lifecycles on the same file stand in for a process restart.
    with TestClient(app) as c1:
        a = new_account(c1, 700)
    with TestClient(app) as c2:
        assert balance(c2, a) == 700
