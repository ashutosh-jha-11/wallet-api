# Wallet API

A small wallet service. Accounts hold a balance in paise (integer). Money moves by deposit and transfer. FastAPI plus stdlib SQLite, with correctness first: no balance can go below zero, and a retried request has the effect of one.

## Run

```
uv run uvicorn wallet.app:app --reload
```

Open http://127.0.0.1:8000/docs. The database is `wallet.db` in the working directory (override with `WALLET_DB_PATH`).

Fallback without uv: `python -m venv .venv && . .venv/bin/activate && pip install -e . && uvicorn wallet.app:app`.

## Test

```
uv run pytest -q
```

Without uv: `pip install -e . pytest httpx && pytest -q`.

## API

| Method | Path | Body | Success | Errors |
|---|---|---|---|---|
| POST | `/accounts` | none | `201 {id, balance}` | 503 |
| GET | `/accounts/{id}` | | `200 {id, balance}` | 404, 422 |
| POST | `/accounts/{id}/deposits` | `{amount}` | `201` | 404, 422, 503 |
| POST | `/transfers` | `{from_account_id, to_account_id, amount}` | `201` | 404, 409, 422, 503 |
| GET | `/health` | | `200 {status: "ok"}` | |

Errors look like `{"error": {"code": "insufficient_funds", "message": "..."}}`. Codes: `not_found`, `insufficient_funds`, `invalid_request`, `idempotency_key_mismatch`, `unavailable`. A 503 (`unavailable`, with a `Retry-After` header) means another writer held the database lock for over 5 seconds; nothing changed, so retrying is safe. Ids must be between 1 and 2^63-1 and amounts between 1 and 10^15, otherwise 422.

## curl examples

```
curl -s -X POST localhost:8000/accounts
curl -s localhost:8000/accounts/1
curl -s -X POST localhost:8000/accounts/1/deposits -H 'Content-Type: application/json' -d '{"amount": 1000}'
curl -s -X POST localhost:8000/transfers -H 'Content-Type: application/json' \
  -d '{"from_account_id": 1, "to_account_id": 2, "amount": 400}'
# same key twice: money moves once
curl -s -X POST localhost:8000/transfers -H 'Content-Type: application/json' -H 'Idempotency-Key: abc-1' \
  -d '{"from_account_id": 1, "to_account_id": 2, "amount": 100}'
curl -s localhost:8000/health
```

## Layout

- `wallet/app.py`: HTTP only (validation, status codes).
- `wallet/service.py`: business rules and idempotency, no SQL.
- `wallet/repository.py`: `WalletRepository` protocol, the storage contract.
- `wallet/sqlite_repository.py`: SQLite implementation (schema, transactions).


## Decisions

- Rules sit behind a repository interface so they are testable without HTTP and storage can be swapped (e.g. Postgres).
- Money is integer paise everywhere; amounts are Pydantic `StrictInt`, so `"100"`, `1.5` and `true` are rejected.
- SQLite with one connection per request, every write in `BEGIN IMMEDIATE`, a conditional `UPDATE ... WHERE balance >= amount`, and a `CHECK (balance >= 0)` constraint as the last line of defence.
- Idempotency keys are stored in the same transaction as the money movement. Only 2xx responses are stored, so a refused transfer (409) can be retried with the same key after topping up. Reusing a key with a different request gives 422.
- Insufficient funds is 409.
- Idempotency keys never expire (fine here; add a TTL in production).

## Out of scope

Auth, users, currencies other than INR, withdrawals, pagination, a transaction history endpoint, Docker, a migrations tool.

## What I'd change

- Move to Postgres with `SELECT ... FOR UPDATE` (lock both rows in id order to avoid deadlocks) so writes don't serialize on one SQLite lock.
- Derive balance from a double-entry ledger instead of a mutable `balance` column, with a periodic reconciliation check.
- Expire idempotency keys (TTL) and scope them per client.
- Auth so only an account's owner can move its money.
