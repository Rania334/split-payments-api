"""HTTP routes. They check input and call the service; no payment rules live here."""
from __future__ import annotations

import hmac
import os
from collections.abc import Iterator
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from . import service
from .models import Method, Order, Status, make_sessions
from .provider import BadSignature, FakeProvider, verify


class OrderIn(BaseModel):
    total_cents: int = Field(gt=0, strict=True)
    currency: str = Field("EGP", pattern="^[A-Z]{3}$")


class PartIn(BaseModel):
    method: Method
    amount_cents: int = Field(gt=0, strict=True)


class PartOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    method: Method
    amount_cents: int
    status: Status
    provider_ref: str | None


class OrderOut(BaseModel):
    id: int
    currency: str
    total_cents: int
    paid_cents: int
    pending_cents: int
    left_cents: int
    status: Literal["unpaid", "partly_paid", "paid"]
    parts: list[PartOut]


class EventIn(BaseModel):
    event_id: str
    charge: str
    status: Literal["paid", "failed"]
    amount_cents: int
    currency: str


def create_app(database_url: str, provider: FakeProvider, staff_key: str) -> FastAPI:
    app = FastAPI(title="Split payments")
    sessions = make_sessions(database_url)
    app.state.sessions, app.state.provider = sessions, provider

    def db() -> Iterator[Session]:
        with sessions() as s:
            yield s

    def staff(x_staff_key: str = Header("")) -> None:
        if not hmac.compare_digest(x_staff_key.encode(), staff_key.encode()):
            raise HTTPException(401, "staff key needed")

    @app.exception_handler(service.PaymentError)
    async def payment_error(_: Request, e: service.PaymentError):
        return JSONResponse({"detail": str(e)}, status_code=e.code)

    @app.post("/orders", response_model=OrderOut, status_code=201)
    def create_order(body: OrderIn, s: Session = Depends(db)):
        order = Order(total_cents=body.total_cents, currency=body.currency)
        s.add(order)
        s.commit()
        return service.summary(s, order.id)

    @app.get("/orders/{order_id}", response_model=OrderOut)
    def read_order(order_id: int, s: Session = Depends(db)):
        return service.summary(s, order_id)

    @app.post("/orders/{order_id}/payments", response_model=PartOut, status_code=201)
    def pay(order_id: int, body: PartIn, idempotency_key: str = Header(min_length=8, max_length=80),
            s: Session = Depends(db)):
        return service.add_part(s, provider, order_id, body.method, body.amount_cents, idempotency_key)

    @app.post("/orders/{order_id}/payments/{part_id}/confirm-cash", response_model=PartOut,
              dependencies=[Depends(staff)])
    def confirm_cash(order_id: int, part_id: int, s: Session = Depends(db)):
        return service.handle_cash(s, order_id, part_id, Status.paid)

    @app.post("/orders/{order_id}/payments/{part_id}/cancel-cash", response_model=PartOut,
              dependencies=[Depends(staff)])
    def cancel_cash(order_id: int, part_id: int, s: Session = Depends(db)):
        return service.handle_cash(s, order_id, part_id, Status.cancelled)

    @app.post("/webhooks/provider")
    async def webhook(request: Request, x_timestamp: str = Header(""), x_signature: str = Header("")):
        body = await request.body()   # the signature covers the exact bytes, so check before parsing
        try:
            verify(provider.secret, body, x_timestamp, x_signature)
            event = EventIn.model_validate_json(body)
        except BadSignature as e:
            raise HTTPException(401, str(e)) from e
        except ValidationError as e:
            raise HTTPException(422, "unexpected event format") from e

        def apply() -> str:
            with sessions() as s:
                return service.handle_webhook(s, event.model_dump())

        return {"result": await run_in_threadpool(apply)}   # database work must not block the server

    @app.post("/admin/reconcile", dependencies=[Depends(staff)])
    def reconcile(s: Session = Depends(db)):
        return service.reconcile(s, provider)

    return app


def from_env() -> FastAPI:
    """uvicorn --factory payments.api:from_env"""
    return create_app(os.environ.get("DATABASE_URL", "sqlite:///payments.db"),
                      FakeProvider(os.environ["WEBHOOK_SECRET"]), os.environ["STAFF_KEY"])
