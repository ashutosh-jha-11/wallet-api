"""SQLite implementation of WalletRepository. The only module that touches SQL.

One instance wraps one connection, so it must not be shared across threads.
"""
import json
import sqlite3
from contextlib import contextmanager

# CHECK (balance >= 0) is the last line of defence: even a buggy code path
# cannot commit a negative balance. The transactions table is an append-only
# ledger used for audit and for the money-conservation test.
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
    response_body TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


# How long a writer waits for the lock. A module constant so tests can shorten it.
BUSY_MS = 5000

# SQLite turns an integer overflow into a float without any error, which would
# silently make balances inexact. credit() refuses to go past this instead.
MAX_BALANCE = 2**63 - 1


def connect(path):
    """Open a new connection. Callers must not share it across threads."""
    # isolation_level=None: we issue BEGIN/COMMIT ourselves in transaction().
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")  # off by default in SQLite
    conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")  # wait for the write lock instead of failing at once
    conn.row_factory = sqlite3.Row
    return conn


def init(path):
    """Create tables if missing. Safe to run on every startup."""
    conn = connect(path)
    try:
        # WAL (readers don't block the writer) is stored in the file, so setting
        # it once here covers every later connection.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


class SqliteWalletRepository:
    def __init__(self, path):
        self.conn = connect(path)

    def close(self):
        self.conn.close()

    @contextmanager
    def transaction(self):
        # IMMEDIATE takes the write lock up front, so two transfers can't both
        # read a balance and then write over each other.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def create_account(self):
        return self.conn.execute("INSERT INTO accounts DEFAULT VALUES").lastrowid

    def get_balance(self, account_id):
        row = self.conn.execute("SELECT balance FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return None if row is None else row["balance"]

    def debit_if_sufficient(self, account_id, amount):
        # Check and debit in one statement: the row only changes if funds suffice.
        cur = self.conn.execute(
            "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
            (amount, account_id, amount),
        )
        return cur.rowcount == 1

    def credit(self, account_id, amount):
        # The balance guard makes the add refuse instead of overflowing into a float.
        cur = self.conn.execute(
            "UPDATE accounts SET balance = balance + ? WHERE id = ? AND balance <= ? - ?",
            (amount, account_id, MAX_BALANCE, amount),
        )
        return cur.rowcount == 1

    def record_transaction(self, kind, from_id, to_id, amount):
        cur = self.conn.execute(
            "INSERT INTO transactions (kind, from_account_id, to_account_id, amount) VALUES (?, ?, ?, ?)",
            (kind, from_id, to_id, amount),
        )
        return cur.lastrowid

    def get_idempotent(self, key):
        row = self.conn.execute(
            "SELECT request_hash, response_body FROM idempotency_keys WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else (row["request_hash"], json.loads(row["response_body"]))

    def save_idempotent(self, key, request_hash, response):
        # Only successful results are ever stored, so no status code is kept.
        self.conn.execute(
            "INSERT INTO idempotency_keys (key, request_hash, response_body) VALUES (?, ?, ?)",
            (key, request_hash, json.dumps(response)),
        )
