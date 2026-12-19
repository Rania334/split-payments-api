"""The payment rules. Everything that could go wrong with money is decided here.

Two rules keep it safe:
1. Money is claimed with one UPDATE that also checks the limit, so two requests at the
   same moment cannot both take the last of the balance.
2. A part leaves "pending" once. Whoever changes the row wins; everyone else sees no
   row changed and does nothing.
"""
from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Method, Order, Part, Status, WebhookEvent
from .provider import FakeProvider


class PaymentError(Exception):
    """A request that breaks a payment rule. `code` is the HTTP status."""

    def __init__(self, message: str, code: int = 409):
        super().__init__(message)
        self.code = code


def get_order(db: Session, order_id: int) -> Order:
    order = db.get(Order, order_id)
    if order is None:
        raise PaymentError("order not found", 404)
    return order


def find_part(db: Session, order_id: int, key: str) -> Part | None:
    return db.scalar(select(Part).where(Part.order_id == order_id, Part.idempotency_key == key))


def same_request(part: Part, method: Method, amount: int) -> Part:
    if (part.method, part.amount_cents) != (method, amount):
        raise PaymentError("this idempotency key was used for a different payment", 422)
    return part


def add_part(db: Session, provider: FakeProvider, order_id: int, method: Method, amount: int, key: str) -> Part:
    """Start one payment. Sending the same request again returns the first result."""
    order = get_order(db, order_id)
    currency = order.currency
    part = find_part(db, order_id, key)
    if part is None:
        claimed = db.execute(
            update(Order)
            .where(Order.id == order_id, Order.reserved_cents + amount <= Order.total_cents)
            .values(reserved_cents=Order.reserved_cents + amount)
            .execution_options(synchronize_session=False))
        if claimed.rowcount == 0:
            db.rollback()
            # A twin request may have just taken this exact payment.
            part = find_part(db, order_id, key)
            if part is None:
                raise PaymentError("amount is more than what is left to pay")
        else:
            part = Part(order_id=order_id, method=method, amount_cents=amount, idempotency_key=key)
            db.add(part)
            try:
                db.commit()
            except IntegrityError:   # the twin committed first: undo this claim and use its row
                db.rollback()
                part = find_part(db, order_id, key)
                if part is None:
                    raise
    same_request(part, method, amount)
    # Saved before calling the provider, so a crash here leaves a pending part that a retry
    # with the same key completes, never a charge nobody recorded.
    if part.method is Method.card and part.provider_ref is None and part.status is Status.pending:
        part.provider_ref = provider.create_charge(amount, currency, key=f"order-{order_id}-{key}")
        db.commit()
    return part


def settle(db: Session, part: Part, status: Status) -> bool:
    """Move a part out of pending. Returns False if something else already did."""
    changed = db.execute(update(Part).where(Part.id == part.id, Part.status == Status.pending)
                         .values(status=status).execution_options(synchronize_session=False))
    if changed.rowcount == 0:
        return False
    if status is not Status.paid:   # give the money back to the balance
        db.execute(update(Order).where(Order.id == part.order_id)
                   .values(reserved_cents=Order.reserved_cents - part.amount_cents)
                   .execution_options(synchronize_session=False))
    return True


def handle_cash(db: Session, order_id: int, part_id: int, status: Status) -> Part:
    part = db.get(Part, part_id)
    if part is None or part.order_id != order_id:
        raise PaymentError("payment not found", 404)
    if part.method is not Method.cash:
        raise PaymentError("only cash is confirmed by hand")
    changed = settle(db, part, status)
    db.commit()
    db.refresh(part)
    if not changed and part.status is not status:
        raise PaymentError(f"payment is already {part.status.value}")
    return part


def handle_webhook(db: Session, event: dict) -> str:
    """Apply a provider event whose signature has already been checked."""
    part = db.scalar(select(Part).where(Part.provider_ref == event["charge"]))
    if part is None:
        # Not stored as handled, and answered with an error, so the provider sends it again.
        raise PaymentError("unknown charge", 404)
    if event["amount_cents"] != part.amount_cents or event["currency"] != part.order.currency:
        raise PaymentError("amount does not match the payment", 422)
    db.add(WebhookEvent(id=event["event_id"]))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return "duplicate"
    changed = settle(db, part, Status(event["status"]))
    db.commit()   # the event and its effect are saved together, or not at all
    return "applied" if changed else "ignored"


def summary(db: Session, order_id: int) -> dict:
    order = get_order(db, order_id)
    db.refresh(order)
    parts = list(db.scalars(select(Part).where(Part.order_id == order_id).order_by(Part.id)
                            .execution_options(populate_existing=True)))
    paid = sum(p.amount_cents for p in parts if p.status is Status.paid)
    return {"id": order.id, "currency": order.currency, "total_cents": order.total_cents, "paid_cents": paid,
            "pending_cents": order.reserved_cents - paid, "left_cents": order.total_cents - order.reserved_cents,
            "status": "paid" if paid == order.total_cents else "partly_paid" if paid else "unpaid",
            "parts": parts}


def reconcile(db: Session, provider: FakeProvider) -> dict:
    """Compare our records with the provider's and fix what a lost webhook left behind."""
    report: dict[str, list] = {"fixed": [], "needs_review": [], "balance_errors": []}
    for part in list(db.scalars(select(Part).where(Part.method == Method.card))):
        # No reference means we stopped before the provider answered.
        theirs = provider.status(part.provider_ref) if part.provider_ref else None
        if theirs is None or theirs["amount_cents"] != part.amount_cents:
            report["needs_review"].append(part.id)
        elif theirs["status"] != part.status.value:
            # Only a pending part is safe to fix alone. If both sides are final and differ, ask a person.
            if part.status is Status.pending and settle(db, part, Status(theirs["status"])):
                report["fixed"].append(part.id)
            else:
                report["needs_review"].append(part.id)
    db.commit()
    db.expire_all()
    for order in db.scalars(select(Order)):
        live = sum(p.amount_cents for p in order.parts if p.status in (Status.pending, Status.paid))
        if live != order.reserved_cents:
            report["balance_errors"].append(order.id)
    return report
