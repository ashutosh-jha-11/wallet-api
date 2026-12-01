import json
import sqlite3
from contextlib import contextmanager


class WalletError(Exception): ...
class NotFound(WalletError): ...
class InsufficientFunds(WalletError): ...
class InvalidRequest(WalletError): ...
class KeyMismatch(WalletError): ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT    NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_account_id INTEGER REFERENCES accounts(id),
    to_account_id   INTEGER NOT NULL REFERENCES accounts(id),
    amount          INTEGER NOT NULL CHECK (amount > 0),
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key           TEXT    PRIMARY KEY,
    request_hash  TEXT    NOT NULL,
    status_code   INTEGER NOT NULL,
    response_body TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def init(path):
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _balance(conn, account_id):
    row = conn.execute("SELECT balance FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise NotFound(f"Account {account_id} not found")
    return row["balance"]


def _check_amount(amount):
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise InvalidRequest("amount must be a positive integer (paise)")


def create_account(conn):
    with tx(conn):
        cur = conn.execute("INSERT INTO accounts DEFAULT VALUES")
    return {"id": cur.lastrowid, "balance": 0}


def get_account(conn, account_id):
    return {"id": account_id, "balance": _balance(conn, account_id)}


def _deposit(conn, account_id, amount):
    _check_amount(amount)
    _balance(conn, account_id)
    conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, account_id))
    cur = conn.execute(
        "INSERT INTO transactions (kind, to_account_id, amount) VALUES ('deposit', ?, ?)",
        (account_id, amount),
    )
    return {
        "transaction_id": cur.lastrowid,
        "account_id": account_id,
        "amount": amount,
        "balance": _balance(conn, account_id),
    }


def _transfer(conn, from_id, to_id, amount):
    if from_id == to_id:
        raise InvalidRequest("Cannot transfer to the same account")
    _check_amount(amount)
    from_bal = _balance(conn, from_id)
    _balance(conn, to_id)
    cur = conn.execute(
        "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
        (amount, from_id, amount),
    )
    if cur.rowcount == 0:
        raise InsufficientFunds(f"Account {from_id} has {from_bal} paise, needs {amount}")
    conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, to_id))
    cur = conn.execute(
        "INSERT INTO transactions (kind, from_account_id, to_account_id, amount) "
        "VALUES ('transfer', ?, ?, ?)",
        (from_id, to_id, amount),
    )
    return {
        "transaction_id": cur.lastrowid,
        "from_account_id": from_id,
        "to_account_id": to_id,
        "amount": amount,
        "from_balance": _balance(conn, from_id),
        "to_balance": _balance(conn, to_id),
    }


def deposit(conn, account_id, amount, key=None, request_hash=None):
    return run_idempotent(conn, key, request_hash, lambda c: _deposit(c, account_id, amount))


def transfer(conn, from_id, to_id, amount, key=None, request_hash=None):
    return run_idempotent(conn, key, request_hash, lambda c: _transfer(c, from_id, to_id, amount))


def run_idempotent(conn, key, request_hash, fn):
    """Run fn(conn) in one write tx. Returns the response dict (stored one on a key replay)."""
    with tx(conn):
        if key is not None:
            row = conn.execute(
                "SELECT request_hash, response_body FROM idempotency_keys WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                if row["request_hash"] != request_hash:
                    raise KeyMismatch("Idempotency-Key reused with a different request")
                return json.loads(row["response_body"])
        result = fn(conn)
        if key is not None:
            conn.execute(
                "INSERT INTO idempotency_keys (key, request_hash, status_code, response_body) "
                "VALUES (?, ?, 201, ?)",
                (key, request_hash, json.dumps(result)),
            )
        return result
