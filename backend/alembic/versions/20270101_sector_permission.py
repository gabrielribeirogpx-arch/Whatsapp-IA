"""Attach service permission to the outbound operation, without backfilling grants."""
from alembic import op

revision = "20270101_sector_permission"
down_revision = "20261231_sector_calendar"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_signals (
            receipt bigint PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            provider_id uuid NOT NULL REFERENCES tenant_whatsapp_providers(id),
            line text NOT NULL, account text NOT NULL, phone text NOT NULL,
            event_time bigint, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            purpose text CHECK (purpose IN ('service','resume','survey','all')),
            granted boolean,
            CHECK ((purpose IS NULL) = (granted IS NULL)),
            CHECK (granted IS NOT TRUE OR (purpose <> 'all' AND event_time IS NOT NULL))
        );
        CREATE INDEX ix_inbox_signal_scope
            ON inbox_signals(tenant_id,provider_id,line,account,phone,event_time DESC);
        ALTER TABLE whatsapp_dispatch_origin ADD COLUMN service_permission bigint REFERENCES inbox_signals(receipt);
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_signals IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_signals) THEN
                RAISE EXCEPTION 'Preserve consent evidence and pending sends';
            END IF;
        END $$;
        ALTER TABLE whatsapp_dispatch_origin DROP COLUMN service_permission;
        DROP TABLE inbox_signals;
    """)
