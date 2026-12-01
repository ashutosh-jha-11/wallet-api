"""HTTP layer: request validation, error-to-status mapping, idempotency headers.

All money logic lives in service.py; routes here only translate HTTP to service calls.
"""
import hashlib
import json
import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from . import service, sqlite_repository
from .service import WalletService
from .sqlite_repository import SqliteWalletRepository


def db_path():
    # Read per call (not at import) so tests can point each run at a temp file.
    return os.environ.get("WALLET_DB_PATH", "wallet.db")


@asynccontextmanager
async def lifespan(app):
    sqlite_repository.init(db_path())
    yield


app = FastAPI(title="Wallet API", lifespan=lifespan)


def get_service():
    # One connection per request: sqlite3 connections must not cross threads,
    # and FastAPI runs sync routes in a thread pool.
    repo = SqliteWalletRepository(db_path())
    try:
        yield WalletService(repo)
    finally:
        repo.close()


# StrictInt rejects "100", 100.5 and true instead of coercing them.
# Upper bounds keep amounts and ids inside SQLite's signed 64-bit integer range;
# a bigger value would crash the driver and surface as a 500 instead of a 4xx.
MAX_ID = 2**63 - 1
AccountId = Annotated[int, Path(gt=0, le=MAX_ID)]


class DepositIn(BaseModel):
    amount: StrictInt = Field(gt=0, le=10**15)


class TransferIn(BaseModel):
    from_account_id: StrictInt = Field(gt=0, le=MAX_ID)
    to_account_id: StrictInt = Field(gt=0, le=MAX_ID)
    amount: StrictInt = Field(gt=0, le=10**15)


def _error(status, code, message, headers=None):
    """Every error uses the same shape: {"error": {"code", "message"}}."""
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


@app.exception_handler(service.NotFound)
async def _nf(_, e):
    return _error(404, "not_found", str(e))


# 409: the request is valid but conflicts with the current balance.
@app.exception_handler(service.InsufficientFunds)
async def _if(_, e):
    return _error(409, "insufficient_funds", str(e))


@app.exception_handler(service.InvalidRequest)
async def _ir(_, e):
    return _error(422, "invalid_request", str(e))


@app.exception_handler(service.KeyMismatch)
async def _km(_, e):
    return _error(422, "idempotency_key_mismatch", str(e))


# The write lock stayed taken past busy_timeout: tell the client to retry
# instead of leaking a 500. Safe to retry; the failed transaction changed nothing.
# Other OperationalErrors (missing table, bad SQL) are real bugs: re-raise so
# they stay 500s and are not disguised as a retryable condition.
@app.exception_handler(sqlite3.OperationalError)
async def _busy(_, e):
    if "locked" not in str(e):
        raise e
    # Retry-After tells clients how long to back off, so they don't hammer a busy lock.
    return _error(503, "unavailable", "Database busy, please retry", {"Retry-After": "1"})


# Reshape FastAPI's own 422 body to match the error shape above.
@app.exception_handler(RequestValidationError)
async def _rv(_, e):
    return _error(422, "invalid_request", json.dumps(e.errors(), default=str))


def _hash(request: Request, body: dict):
    """Fingerprint of a request, so a reused Idempotency-Key with a different body is caught."""
    # sort_keys + fixed separators: the same body always hashes the same.
    raw = f"{request.method} {request.url.path} {json.dumps(body, sort_keys=True, separators=(',', ':'))}"
    return hashlib.sha256(raw.encode()).hexdigest()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/accounts", status_code=201)
def create_account(svc=Depends(get_service)):
    return svc.create_account()


@app.get("/accounts/{account_id}")
def get_account(account_id: AccountId, svc=Depends(get_service)):
    return svc.get_account(account_id)


@app.post("/accounts/{account_id}/deposits", status_code=201)
def deposit(
    account_id: AccountId,
    body: DepositIn,
    request: Request,
    idempotency_key: str | None = Header(None, pattern=r"\S"),
    svc=Depends(get_service),
):
    return svc.deposit(account_id, body.amount, idempotency_key, _hash(request, body.model_dump()))


@app.post("/transfers", status_code=201)
def transfer(
    body: TransferIn,
    request: Request,
    idempotency_key: str | None = Header(None, pattern=r"\S"),
    svc=Depends(get_service),
):
    return svc.transfer(
        body.from_account_id, body.to_account_id, body.amount,
        idempotency_key, _hash(request, body.model_dump()),
    )
