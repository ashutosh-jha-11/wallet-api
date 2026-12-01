"""HTTP layer: request validation, error-to-status mapping, idempotency headers.

All money logic lives in service.py; routes here only translate HTTP to service calls.
"""
import hashlib
import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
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
# The upper bound keeps amounts well inside SQLite's 64-bit integer range.
class DepositIn(BaseModel):
    amount: StrictInt = Field(gt=0, le=10**15)


class TransferIn(BaseModel):
    from_account_id: StrictInt
    to_account_id: StrictInt
    amount: StrictInt = Field(gt=0, le=10**15)


def _error(status, code, message):
    """Every error uses the same shape: {"error": {"code", "message"}}."""
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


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
def get_account(account_id: int, svc=Depends(get_service)):
    return svc.get_account(account_id)


@app.post("/accounts/{account_id}/deposits", status_code=201)
def deposit(
    account_id: int,
    body: DepositIn,
    request: Request,
    idempotency_key: str | None = Header(None),
    svc=Depends(get_service),
):
    return svc.deposit(account_id, body.amount, idempotency_key, _hash(request, body.model_dump()))


@app.post("/transfers", status_code=201)
def transfer(
    body: TransferIn,
    request: Request,
    idempotency_key: str | None = Header(None),
    svc=Depends(get_service),
):
    return svc.transfer(
        body.from_account_id, body.to_account_id, body.amount,
        idempotency_key, _hash(request, body.model_dump()),
    )
