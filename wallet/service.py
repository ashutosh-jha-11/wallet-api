"""Business rules: validation, transfer algorithm, idempotency.

No SQL and no HTTP here; storage comes in through a WalletRepository, so these
rules can be tested without a server and run on any backend.
Amounts are always integer paise; floats never enter the system.
"""
from .repository import WalletRepository


# Domain errors. app.py maps each one to an HTTP status.
class WalletError(Exception): ...
class NotFound(WalletError): ...
class InsufficientFunds(WalletError): ...
class InvalidRequest(WalletError): ...
class KeyMismatch(WalletError): ...


class WalletService:
    def __init__(self, repo: WalletRepository):
        self.repo = repo

    def create_account(self):
        with self.repo.transaction():
            account_id = self.repo.create_account()
        return {"id": account_id, "balance": 0}

    def get_account(self, account_id):
        return {"id": account_id, "balance": self._balance(account_id)}

    # Public entry points. key/request_hash are optional; without a key the
    # operation simply runs in its own transaction.
    def deposit(self, account_id, amount, key=None, request_hash=None):
        return self._idempotent(key, request_hash, lambda: self._deposit(account_id, amount))

    def transfer(self, from_id, to_id, amount, key=None, request_hash=None):
        return self._idempotent(key, request_hash, lambda: self._transfer(from_id, to_id, amount))

    def _balance(self, account_id):
        """Current balance; also serves as the 'account exists' check."""
        balance = self.repo.get_balance(account_id)
        if balance is None:
            raise NotFound(f"Account {account_id} not found")
        return balance

    @staticmethod
    def _check_amount(amount):
        # Repeats the API's Pydantic check so the service is safe to call directly
        # (as the concurrency test does). bool is a subclass of int, hence the extra check.
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise InvalidRequest("amount must be a positive integer (paise)")

    def _credit(self, account_id, amount):
        # Raising rolls back the whole transaction (including a transfer's debit).
        if not self.repo.credit(account_id, amount):
            raise InvalidRequest(f"Account {account_id} would exceed the maximum balance")

    def _deposit(self, account_id, amount):
        """Add money to one account. Runs inside the caller's transaction."""
        self._check_amount(amount)
        self._balance(account_id)
        self._credit(account_id, amount)
        tx_id = self.repo.record_transaction("deposit", None, account_id, amount)
        return {
            "transaction_id": tx_id,
            "account_id": account_id,
            "amount": amount,
            "balance": self._balance(account_id),
        }

    def _transfer(self, from_id, to_id, amount):
        """Move money between accounts. Runs inside the caller's transaction."""
        if from_id == to_id:
            raise InvalidRequest("Cannot transfer to the same account")
        self._check_amount(amount)
        from_bal = self._balance(from_id)
        self._balance(to_id)
        if not self.repo.debit_if_sufficient(from_id, amount):
            # Raising rolls back the whole transaction, so nothing has moved.
            raise InsufficientFunds(f"Account {from_id} has {from_bal} paise, needs {amount}")
        self._credit(to_id, amount)
        tx_id = self.repo.record_transaction("transfer", from_id, to_id, amount)
        return {
            "transaction_id": tx_id,
            "from_account_id": from_id,
            "to_account_id": to_id,
            "amount": amount,
            "from_balance": self._balance(from_id),
            "to_balance": self._balance(to_id),
        }

    def _idempotent(self, key, request_hash, fn):
        """Run fn() in one write tx. Returns the response dict (stored one on a key replay).

        The key lookup, the money movement and the key save share one transaction,
        so a crash can never leave money moved without the key recorded (or vice versa).
        Only successful results are stored: a refused transfer raises before the save,
        so the client can retry the same key after topping up.
        """
        # shortcut: keys never expire; add a TTL cleanup job before production use.
        with self.repo.transaction():
            if key is not None:
                stored = self.repo.get_idempotent(key)
                if stored is not None:
                    if stored[0] != request_hash:
                        raise KeyMismatch("Idempotency-Key reused with a different request")
                    return stored[1]
            result = fn()
            if key is not None:
                self.repo.save_idempotent(key, request_hash, result)
            return result
