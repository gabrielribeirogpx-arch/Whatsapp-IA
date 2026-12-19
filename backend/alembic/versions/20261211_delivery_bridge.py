"""Expand durable ingress, outbound attempts and history; a code rollback keeps custody."""
from alembic import op

revision = "20261211_delivery_bridge"
down_revision = "20260930_calendar_binding"
branch_labels = None
depends_on = None


def upgrade():
    op.get_bind().exec_driver_sql("""
-- Proposta isolada PostgreSQL. Aplicar transacionalmente em banco descartável.
CREATE SCHEMA whatsapp_ingress;
REVOKE ALL ON SCHEMA whatsapp_ingress FROM PUBLIC;
CREATE TABLE whatsapp_ingress.receipt (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant uuid NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    line varchar(120) NOT NULL CHECK (line <> ''),
    kind varchar(64) NOT NULL CHECK (kind <> ''),
    external_id varchar(512) NOT NULL CHECK (external_id <> ''),
    data jsonb,
    state text NOT NULL CHECK (state IN ('ready','claimed','done','held','unknown')),
    attempt uuid,
    lease_until timestamptz,
    received_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT scope UNIQUE (tenant, line, kind, external_id),
    CONSTRAINT valid_body CHECK ((data IS NULL AND state='done') OR
                                 (data IS NOT NULL AND jsonb_typeof(data)='object')),
    CONSTRAINT valid_lease CHECK (
        (state='claimed' AND attempt IS NOT NULL AND lease_until IS NOT NULL) OR
        (state<>'claimed' AND lease_until IS NULL))
);
REVOKE ALL ON TABLE whatsapp_ingress.receipt FROM PUBLIC;
CREATE INDEX receipt_ready ON whatsapp_ingress.receipt(id) WHERE state='ready';
CREATE INDEX receipt_expired ON whatsapp_ingress.receipt(lease_until,id) WHERE state='claimed';
CREATE INDEX receipt_retention ON whatsapp_ingress.receipt(received_at,id)
    WHERE state='done' AND data IS NOT NULL;
""")
    op.get_bind().exec_driver_sql("""
-- Additive candidate, disposable database only.
CREATE TABLE whatsapp_outbound_attempt (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    operation_id uuid NOT NULL,
    line varchar(120) NOT NULL,
    payload_hash char(64) NOT NULL,
    state text NOT NULL CHECK (state IN ('ready','unknown','accepted')),
    provider_message_id text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, operation_id),
    CHECK ((state = 'accepted') = (provider_message_id IS NOT NULL))
);
CREATE INDEX whatsapp_outbound_reconcile ON whatsapp_outbound_attempt(updated_at)
    WHERE state = 'unknown';
""")
    op.get_bind().exec_driver_sql("""
-- Apply after outbound_attempt.sql. Old attempts retain NULL correlation metadata.
ALTER TABLE whatsapp_outbound_attempt
    ADD COLUMN callback_tag uuid,
    ADD COLUMN provider_id uuid,
    ADD COLUMN waba_id text,
    ADD COLUMN delivery_state text CHECK (delivery_state IN ('sent','delivered','read','failed'));
CREATE UNIQUE INDEX whatsapp_outbound_callback ON whatsapp_outbound_attempt(callback_tag) WHERE callback_tag IS NOT NULL;
CREATE UNIQUE INDEX whatsapp_outbound_provider_ref ON whatsapp_outbound_attempt(tenant_id,provider_id,waba_id,line,provider_message_id)
    WHERE provider_id IS NOT NULL AND provider_message_id IS NOT NULL;
""")
    op.get_bind().exec_driver_sql("""
-- Disposable lab, applied after outbound_status.sql.
ALTER TABLE whatsapp_outbound_attempt
    ADD COLUMN history_origin text,
    ADD COLUMN history_origin_at timestamp,
    ADD COLUMN history_hold_reason text CHECK (history_hold_reason IN
        ('history_account_ambiguous','history_conversation_unverified'));
CREATE INDEX whatsapp_outbound_pending_history ON whatsapp_outbound_attempt(tenant_id,operation_id)
    WHERE history_origin IS NOT NULL AND delivery_state IN ('delivered','read');
""")


def downgrade():
    raise RuntimeError("Rollback requires a compatible consumer; retain receipts and pending operations")
