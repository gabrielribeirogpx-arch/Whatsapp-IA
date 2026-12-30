import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class ConversationOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    contact_id: uuid.UUID | None = None
    phone: str
    name: str
    avatar_url: str | None = None
    stage: str = "novo"
    score: int = 0
    mode: str
    assigned_user_id: uuid.UUID | None = None
    assigned_user_name: str | None = None
    last_message: str
    last_message_type: str | None = None
    last_message_payload: str | None = None
    last_message_from_me: bool | None = None
    updated_at: datetime

    class Config:
        from_attributes = True


class MessageOut(BaseModel):
    id: uuid.UUID
    content: str
    role: str
    created_at: datetime
    technical_payload: str | None = None
    interactive_type: str | None = None

    class Config:
        from_attributes = True


class InboxIntentRequest(BaseModel):
    protocol: uuid.UUID | None = None
    revision: int | None = Field(default=None, ge=1)
    message: str | None = Field(default=None, min_length=1, max_length=4096)


class SendMessageRequest(BaseModel):
    phone: str = Field(min_length=6, max_length=32)
    message: str = Field(min_length=1, max_length=4096)
    contact_id: uuid.UUID | None = None
    name: str | None = Field(default=None, max_length=150)


class ContactOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    phone: str
    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    tags: list[str] = Field(default_factory=list)
    source: str = "whatsapp"
    opt_in_status: str = "unknown"
    custom_fields_json: dict = Field(default_factory=dict)
    avatar_url: str | None = None
    stage: str
    score: int
    last_message_at: datetime | None = None
    last_interaction_at: datetime | None = None
    last_message: str | None = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ToggleAssignmentResponse(BaseModel):
    phone: str
    status: str
    conversation_id: uuid.UUID | None = None
    mode: str | None = None
    assigned_user_id: uuid.UUID | None = None
    assigned_user_name: str | None = None
    conversation: ConversationOut | None = None


class ConversationAssignmentRequest(BaseModel):
    self: bool | None = None
    user_id: uuid.UUID | None = None


class TenantLoginRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=80)


class TenantUsageOut(BaseModel):
    plan: str
    is_blocked: bool
    max_monthly_messages: int
    messages_used_month: int
    usage_month: str


class TenantLoginResponse(BaseModel):
    tenant_id: uuid.UUID
    name: str
    slug: str
    usage: TenantUsageOut


class ConversationLogOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    message: str
    mode: str
    intent: str | None = None
    matched_rule: str | None = None
    flow_step: str | None = None
    used_fallback: bool
    response: str | None = None
    created_at: datetime

    class Config:
        from_attributes = True
