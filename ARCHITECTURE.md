# Wallet API: Architecture and Implementation Plan

A small wallet service. Accounts hold a balance in **paise** (integer). Money moves by deposit and transfer. Correctness comes first; everything else is kept small.

This doc is the spec for the implementer. Build exactly this. Anything not listed is out of scope.

---

## 1. Scope

**Core (must ship)**
1. Create an account
2. Deposit into an account
3. Transfer between two accounts
4. Read a balance
5. A transfer can never take a balance below zero
6. Tests: one transfer that succeeds, one that is refused

**Stretches (all three, they are cheap with this design)**
1. Idempotency keys: a request sent twice has the effect of one
2. Concurrency test: many transfers at once, total money is conserved, no balance goes negative
3. Persistence: SQLite file on disk, so data survives a restart

**Out of scope (say so in the README):** auth, users, currencies other than INR, withdrawals, pagination, transaction history endpoint, Docker, migrations tool.

---

## 2. Stack

| Choice | Why |
|---|---|
| Python 3.11+ | requested |
| FastAPI + Uvicorn | request validation and OpenAPI docs for free |
| `sqlite3` (stdlib) | persistence with real transactions, no extra dependency, no ORM |
| pytest + FastAPI `TestClient` (httpx) | standard |
| `uv` | `uv run ...` installs and runs in one command |

Dependencies: `fastapi`, `uvicorn`, `httpx` (test client), `pytest`. Nothing else.

---

## 3. Repo layout

```
wallet-api/
├── README.md            # how to run, how to test, API table, decisions, what I'd change
├── ARCHITECTURE.md      # this file
├── pyproject.toml       # deps + pytest config
├── .gitignore           # .venv, __pycache__, *.db, .pytest_cache
├── wallet/
│   ├── __init__.py
│   ├── repository.py    # WalletRepository Protocol: the storage contract (no SQL concepts)
│   ├── sqlite_repository.py  # SqliteWalletRepository: schema, connect/init, PRAGMAs, BEGIN IMMEDIATE (only file with SQL)
│   ├── service.py       # WalletService: money rules, idempotency, domain errors (no SQL, no HTTP)
│   └── app.py           # FastAPI routes: validation and HTTP status mapping only
└── tests/
    ├── conftest.py      # fresh temp DB per test
    ├── test_wallet.py   # HTTP-level tests
    └── test_service.py  # service tests on a real SQLite file, no HTTP
```

### Layers

```
app.py (HTTP) -> service.py (rules) -> repository.py (interface) -> sqlite_repository.py (SQL)
```

Business rules are testable without HTTP, and storage can be swapped (e.g. Postgres with `SELECT ... FOR UPDATE`) by writing another `WalletRepository` without touching the service. One repository instance wraps one connection; the app builds one per request.

---

## 4. Data model (SQLite)

```sql
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Ledger: one row per deposit or transfer. Audit trail and lets us
-- prove "sum of deposits == sum of balances" in tests.
CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT    NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_account_id INTEGER REFERENCES accounts(id),   -- NULL for deposit
    to_account_id   INTEGER NOT NULL REFERENCES accounts(id),
    amount          INTEGER NOT NULL CHECK (amount > 0),
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key           TEXT    PRIMARY KEY,
    request_hash  TEXT    NOT NULL,   -- sha256 of method + path + canonical JSON body
    status_code   INTEGER NOT NULL,
    response_body TEXT    NOT NULL,   -- JSON
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
```

Notes:
- `CHECK (balance >= 0)` is the **last line of defence**. The application check below is the first; the DB constraint guarantees it even if a code path is wrong.
- Money is always `INTEGER` paise. No floats anywhere.

---

## 5. Correctness rules (the important part)

### 5.1 Connections and transactions
- `sqlite_repository.connect(path)` returns a new `sqlite3.Connection` with:
  - `isolation_level=None` (we control transactions explicitly)
  - `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`
  - `row_factory = sqlite3.Row`
- **One connection per request** (FastAPI dependency that opens and closes it). Never share a connection across threads.
- Every write runs inside `BEGIN IMMEDIATE ... COMMIT`. `IMMEDIATE` takes the write lock at the start, so two transfers cannot read-then-write over each other. On any exception: `ROLLBACK` and re-raise.
- The repository's `transaction()` context manager does this:

```python
@contextmanager
def transaction(self):
    self.conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        self.conn.execute("COMMIT")
    except BaseException:
        self.conn.execute("ROLLBACK")
        raise
```

### 5.2 Transfer algorithm (inside one `repo.transaction()`)
1. Validate `from_id != to_id` and `amount > 0` (else `ValidationError`).
2. Check both accounts exist (else `NotFound`).
3. Debit with a conditional update, so the check and the write are one statement:
   ```sql
   UPDATE accounts SET balance = balance - :amt WHERE id = :from AND balance >= :amt
   ```
   If `rowcount == 0` → raise `InsufficientFunds` (transaction rolls back, nothing changed).
4. Credit: `UPDATE accounts SET balance = balance + :amt WHERE id = :to`
5. Insert ledger row `kind='transfer'`.
6. Return `{transaction_id, from_account_id, to_account_id, amount, from_balance, to_balance}`.

### 5.3 Deposit (inside one `repo.transaction()`)
Account must exist; `amount > 0`; `UPDATE ... balance = balance + :amt`; insert ledger row `kind='deposit'`; return `{transaction_id, account_id, amount, balance}`.

### 5.4 Domain errors (`service.py`)
```python
class WalletError(Exception): ...
class NotFound(WalletError): ...
class InsufficientFunds(WalletError): ...
class InvalidRequest(WalletError): ...
```
`app.py` maps them: `NotFound → 404`, `InsufficientFunds → 409`, `InvalidRequest → 422`.

### 5.5 Input validation (`app.py`, Pydantic)
- `amount: StrictInt = Field(gt=0, le=10**15)`. `StrictInt` rejects `"100"`, `100.5`, `true`.
- Account ids are path/body ints; unknown id → 404.
- Self-transfer → 422.

### 5.6 Idempotency
- Optional `Idempotency-Key` header on all `POST` endpoints.
- Handled **inside the same `BEGIN IMMEDIATE` transaction as the write**, so the key and the money movement commit or roll back together:
  1. `SELECT` key. If found:
     - same `request_hash` → return the stored `status_code` + `response_body` (no new effect)
     - different `request_hash` → `422` `"Idempotency-Key reused with a different request"`
  2. If not found: do the operation, then `INSERT` the key with the response.
- Only **successful (2xx)** responses are stored. A refused transfer (409) is not stored, so the client can top up and retry with the same key. Document this choice in the README.
- Implementation shape: `WalletService._idempotent(key, request_hash, fn)` wraps `fn()` in `repo.transaction()` and does the lookup/save via `get_idempotent`/`save_idempotent`. Without a key it just runs `fn` in a transaction.
- shortcut: keys never expire; fine for a take-home, add a TTL cleanup in production.

### 5.7 Persistence
- DB path from env `WALLET_DB_PATH`, default `wallet.db` in the working dir.
- `sqlite_repository.init(path)` runs the `CREATE TABLE IF NOT EXISTS` statements on app startup (FastAPI lifespan).
- Tests pass a temp path, so they never touch `wallet.db`.

---

## 6. HTTP API

All bodies JSON. All amounts integer paise.

| Method | Path | Body | Success | Errors |
|---|---|---|---|---|
| POST | `/accounts` | `{}` (none needed) | `201 {id, balance}` | — |
| GET | `/accounts/{id}` | — | `200 {id, balance}` | 404 |
| POST | `/accounts/{id}/deposits` | `{amount}` | `201 {transaction_id, account_id, amount, balance}` | 404, 422 |
| POST | `/transfers` | `{from_account_id, to_account_id, amount}` | `201 {transaction_id, from_account_id, to_account_id, amount, from_balance, to_balance}` | 404, 409, 422 |
| GET | `/health` | — | `200 {status: "ok"}` | — |

Error body shape (one shape everywhere):
```json
{"error": {"code": "insufficient_funds", "message": "Account 1 has 500 paise, needs 1000"}}
```
Codes: `not_found`, `insufficient_funds`, `invalid_request`, `idempotency_key_mismatch`.
Also register a handler so FastAPI's own 422 validation errors use this shape with code `invalid_request`.

`POST` endpoints accept an optional `Idempotency-Key` header.

---

## 7. Tests (`tests/test_wallet.py`)

`conftest.py`: fixture sets `WALLET_DB_PATH` to `tmp_path / "test.db"`, builds the app, yields a `TestClient` (use it as a context manager so lifespan runs).

Required (core):
1. `test_transfer_succeeds` — A deposits 1000, transfers 400 to B → A=600, B=400.
2. `test_transfer_refused_when_insufficient` — A has 300, transfers 500 → 409 `insufficient_funds`, A=300, B=0 unchanged.

Cheap extras worth having:
3. `test_invalid_amounts_rejected` — parametrized: `0`, `-5`, `1.5`, `"100"`, `true` → 422, balance unchanged.
4. `test_self_transfer_rejected` → 422.
5. `test_unknown_account` → 404 for GET, deposit, and transfer.

Stretch:
6. `test_idempotent_transfer` — same key twice → same response body, money moved once. Same key with different body → 422.
7. `test_concurrent_transfers_conserve_money` — create 5 accounts, deposit 10_000 each. Run 200 random transfers (random from/to/amount 1..3000) across 20 threads with `ThreadPoolExecutor`. Each worker opens its **own** connection and builds its own `SqliteWalletRepository` + `WalletService` and calls `transfer` (or uses its own `TestClient`). Ignore `InsufficientFunds`. Assert: sum of balances == 50_000, every balance >= 0, and `sum(transfer ledger amounts)` matches the successful count's total.
8. `test_data_survives_restart` — create account + deposit with one client, close it, build a new app/client on the same DB path, balance is still there.

---

## 8. README.md content

1. One-paragraph summary.
2. **Run:** `uv run uvicorn wallet.app:app --reload` → open `http://127.0.0.1:8000/docs`.
   Fallback without uv: `python -m venv .venv && . .venv/bin/activate && pip install -e . && uvicorn wallet.app:app`.
3. **Test:** `uv run pytest -q`.
4. curl examples for each endpoint, including the idempotency header.
5. **Decisions:** paise as integers; SQLite with `BEGIN IMMEDIATE` + conditional `UPDATE` + `CHECK` constraint; only 2xx responses are stored for idempotency; 409 for insufficient funds.
6. **What I'd change** (pick one to lead with, list the rest):
   - Move to Postgres with `SELECT ... FOR UPDATE` (lock both rows in id order to avoid deadlocks) so writes don't serialize on one SQLite lock.
   - Derive balance from a double-entry ledger instead of a mutable `balance` column, with a periodic reconciliation check.
   - Expire idempotency keys (TTL) and scope them per client.
   - Auth so only an account's owner can move its money.
7. **Where I stopped / how I used the AI tool:** short honest note.

---

## 9. Implementation order (for the implementer)

Do these in order. Run `uv run pytest -q` after each step that adds tests.

1. `git init`; create `pyproject.toml`, `.gitignore`, empty package dirs.
2. `wallet/repository.py`, `wallet/sqlite_repository.py` (schema, `connect`, `init`, transaction) and `wallet/service.py` (errors, account, deposit, transfer).
3. `wallet/app.py`: lifespan calls `sqlite_repository.init`; per-request service dependency; 4 routes + health; error handlers.
4. `tests/conftest.py` + tests 1–5. Green.
5. Idempotency: `idempotency_keys` table, `run_idempotent`, header on POSTs. Test 6. Green.
6. Concurrency test 7. Green. Run it 5 times (`for i in 1 2 3 4 5; do uv run pytest -q -k concurrent || break; done`) to check it isn't flaky.
7. Restart test 8. Green.
8. README.md. Manually run the server and hit each curl example once.
9. Commit with clear messages per step (not one giant commit), push to a public repo.

## 10. Definition of done
- `uv run uvicorn wallet.app:app` starts with no setup beyond `uv`.
- `uv run pytest -q` passes, all 8 tests (with parametrized cases).
- No float math, no shared connections, every write in `BEGIN IMMEDIATE`.
- README covers run, test, decisions, what I'd change.
- No secrets, no `wallet.db` committed.
