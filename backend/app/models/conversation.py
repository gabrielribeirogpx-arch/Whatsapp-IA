import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import TenantMixin


class Conversation(TenantMixin, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index("idx_conversation_lookup", "tenant_id", "phone_number", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contact_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("contacts.id"), nullable=True)
    inbox_provider: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    inbox_account: Mapped[str | None] = mapped_column(String(120), nullable=True)
    inbox_line: Mapped[str | None] = mapped_column(String(120), nullable=True)
    phone_number: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    mode: Mapped[str] = mapped_column(String(10), nullable=False, default="bot", server_default="bot")
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    assigned_user_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    conversation_state: Mapped[str | None] = mapped_column(String, nullable=True)
    current_flow: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("flows.id"), nullable=True)
    current_step: Mapped[str | None] = mapped_column(String, nullable=True)
    current_node_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("flow_nodes.id"), nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_input: Mapped[str | None] = mapped_column(String, nullable=True)
    retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_bot_question: Mapped[str | None] = mapped_column(String, nullable=True)
    current_objective: Mapped[str] = mapped_column(String, nullable=False, default="venda", server_default="venda")
    last_bot_triggered_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_intent: Mapped[str | None] = mapped_column(String, nullable=True)
    intent_history: Mapped[list[dict[str, str]] | None] = mapped_column(JSON, nullable=True)
    last_intent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lead_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=True
    )

    messages = relationship("Message", back_populates="conversation", cascade="all, delete-orphan")
    contact = relationship("Contact", back_populates="conversations")

    @property
    def current_flow_id(self) -> uuid.UUID | None:
        return self.current_flow

    @current_flow_id.setter
    def current_flow_id(self, value: uuid.UUID | None) -> None:
        self.current_flow = value
