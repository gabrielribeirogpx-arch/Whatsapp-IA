"""Human service queues. Ownership stays on Conversation."""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, JSON, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def now():
    return datetime.now(timezone.utc)


class Sector(Base):
    __tablename__ = "inbox_sectors"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "name"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    name: Mapped[str] = mapped_column(String(80))
    service_calendar: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Membership(Base):
    __tablename__ = "inbox_memberships"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "sector_id"], ["inbox_sectors.tenant_id", "inbox_sectors.id"]),
    )
    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("tenant_users.id"), primary_key=True)
    sector_id: Mapped[UUID] = mapped_column(primary_key=True)


class Ticket(Base):
    __tablename__ = "inbox_tickets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "protocol"),
        ForeignKeyConstraint(["tenant_id", "sector_id"], ["inbox_sectors.tenant_id", "inbox_sectors.id"]),
        Index("ix_ticket_fifo", "tenant_id", "sector_id", "queued_at", "protocol"),
    )
    protocol: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"))
    sector_id: Mapped[UUID]
    revision: Mapped[int] = mapped_column(default=1)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("uq_active_ticket", Ticket.tenant_id, Ticket.conversation_id, unique=True,
      postgresql_where=Ticket.closed_at.is_(None), sqlite_where=Ticket.closed_at.is_(None))


class Movement(Base):
    __tablename__ = "inbox_movements"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "protocol"], ["inbox_tickets.tenant_id", "inbox_tickets.protocol"]),
        ForeignKeyConstraint(["tenant_id", "sector_id"], ["inbox_sectors.tenant_id", "inbox_sectors.id"]),
        UniqueConstraint("protocol", "revision"),
    )
    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    protocol: Mapped[UUID]
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("tenant_users.id"))
    revision: Mapped[int]
    sector_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str | None] = mapped_column(String(400))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class MenuEvent(Base):
    """Receipt evidence remains readable after the menu is disabled."""
    __tablename__ = "inbox_menu_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "protocol"], ["inbox_tickets.tenant_id", "inbox_tickets.protocol"]),
        ForeignKeyConstraint(["tenant_id", "sector_id"], ["inbox_sectors.tenant_id", "inbox_sectors.id"]),
        UniqueConstraint("protocol", "revision"),
    )
    receipt: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    tenant_id: Mapped[UUID]
    menu: Mapped[int]
    message_id: Mapped[UUID] = mapped_column(ForeignKey("messages.id"), unique=True)
    protocol: Mapped[UUID | None]
    revision: Mapped[int | None]
    sector_id: Mapped[UUID | None]
    reason: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
