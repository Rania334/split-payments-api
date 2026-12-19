"""Tables. Money is always a whole number of cents."""
from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker


class Base(DeclarativeBase):
    pass


class Method(str, enum.Enum):
    card = "card"
    cash = "cash"


class Status(str, enum.Enum):
    pending = "pending"
    paid = "paid"
    failed = "failed"
    cancelled = "cancelled"


def now() -> datetime:
    return datetime.now(timezone.utc)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (CheckConstraint("total_cents > 0"),
                      CheckConstraint("reserved_cents >= 0 AND reserved_cents <= total_cents"))

    id: Mapped[int] = mapped_column(primary_key=True)
    total_cents: Mapped[int]
    # Money already claimed by pending or paid parts. Changed only by one guarded UPDATE.
    reserved_cents: Mapped[int] = mapped_column(default=0)
    currency: Mapped[str] = mapped_column(String(3), default="EGP")
    parts: Mapped[list[Part]] = relationship(back_populates="order", order_by="Part.id")


class Part(Base):
    """One payment towards an order: a card charge or an amount of cash."""
    __tablename__ = "parts"
    __table_args__ = (UniqueConstraint("order_id", "idempotency_key"), CheckConstraint("amount_cents > 0"))

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    method: Mapped[Method]
    amount_cents: Mapped[int]
    status: Mapped[Status] = mapped_column(default=Status.pending)
    idempotency_key: Mapped[str] = mapped_column(String(80))
    provider_ref: Mapped[str | None] = mapped_column(String(80), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=now)
    order: Mapped[Order] = relationship(back_populates="parts")


class WebhookEvent(Base):
    """Every provider event already handled, so a repeat delivery does nothing."""
    __tablename__ = "webhook_events"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(default=now)


def make_sessions(url: str) -> sessionmaker[Session]:
    sqlite = url.startswith("sqlite")
    engine = create_engine(url, connect_args={"timeout": 30} if sqlite else {})
    if sqlite:
        @event.listens_for(engine, "connect")
        def _pragmas(conn, _):
            conn.execute("PRAGMA foreign_keys=ON")
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)
