"""Storage contract the service depends on.

Deliberately free of SQL concepts so another backend (e.g. Postgres) can
implement it without touching business rules.
"""
from contextlib import AbstractContextManager
from typing import Protocol


class WalletRepository(Protocol):
    def transaction(self) -> AbstractContextManager[None]:
        """One atomic write unit: commits on success, rolls back on any exception.

        Writes and the balance reads that guard them must happen inside it.
        """
        ...

    def create_account(self) -> int:
        """Insert an account with zero balance; return its id."""
        ...

    def get_balance(self, account_id: int) -> int | None:
        """Balance in paise, or None if the account does not exist."""
        ...

    def debit_if_sufficient(self, account_id: int, amount: int) -> bool:
        """Subtract amount only if the balance covers it. False means nothing changed.

        Check and write are one operation so concurrent debits can't overdraw.
        """
        ...

    def credit(self, account_id: int, amount: int) -> bool:
        """Add amount to an existing account. False means it would exceed the
        largest balance the backend can hold exactly, and nothing changed."""
        ...

    def record_transaction(self, kind: str, from_id: int | None, to_id: int, amount: int) -> int:
        """Append a ledger entry ('deposit' or 'transfer'); return its id."""
        ...

    def get_idempotent(self, key: str) -> tuple[str, dict] | None:
        """(request_hash, stored response) for a key, or None if unseen."""
        ...

    def save_idempotent(self, key: str, request_hash: str, response: dict) -> None:
        """Remember a successful response under key."""
        ...
