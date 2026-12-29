"""Named, consent-bound notices on the existing protected sender."""
from alembic import op

revision = "20270105_sector_notices"
down_revision = "20270104_workspace_mfa"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE whatsapp_dispatch_origin ADD COLUMN sector_notice boolean NOT NULL DEFAULT false;
        CREATE TABLE inbox_notices (
            operation_id uuid PRIMARY KEY REFERENCES whatsapp_dispatch_origin(operation_id),
            tenant_id uuid NOT NULL, protocol uuid NOT NULL, revision int NOT NULL, sector_id uuid NOT NULL,
            actor_id uuid NOT NULL, kind text NOT NULL CHECK(kind IN ('away','survey','resume')),
            permission bigint NOT NULL REFERENCES inbox_signals(receipt),
            destination text NOT NULL, account text NOT NULL, content_hash text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE(tenant_id,protocol,kind),
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            FOREIGN KEY(tenant_id,sector_id) REFERENCES inbox_sectors(tenant_id,id)
        );
        CREATE TABLE inbox_notice_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            operation_id uuid NOT NULL REFERENCES inbox_notices(operation_id),
            event text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX ix_notice_event_operation ON inbox_notice_events(operation_id,id);
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_notices IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_notices) THEN RAISE EXCEPTION 'Preserve notice receipts'; END IF;
        END $$;
        DROP TABLE inbox_notice_events, inbox_notices;
        ALTER TABLE whatsapp_dispatch_origin DROP COLUMN sector_notice;
    """)
