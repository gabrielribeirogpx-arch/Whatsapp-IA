"""Add human service queues without assigning existing conversations."""
from alembic import op

revision = "20261230_inbox_sectors"
down_revision = "20261212_dispatch_epoch"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_sectors (
            id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenants(id),
            name varchar(80) NOT NULL, UNIQUE (tenant_id, id), UNIQUE (tenant_id, name)
        );
        CREATE TABLE inbox_memberships (
            tenant_id uuid NOT NULL, user_id uuid NOT NULL REFERENCES tenant_users(id),
            sector_id uuid NOT NULL, PRIMARY KEY (tenant_id, user_id, sector_id),
            FOREIGN KEY (tenant_id, sector_id) REFERENCES inbox_sectors(tenant_id, id)
        );
        CREATE TABLE inbox_tickets (
            protocol uuid PRIMARY KEY, tenant_id uuid NOT NULL,
            conversation_id uuid NOT NULL REFERENCES conversations(id),
            sector_id uuid NOT NULL, revision integer NOT NULL CHECK (revision > 0),
            queued_at timestamptz NOT NULL, closed_at timestamptz,
            UNIQUE (tenant_id, protocol),
            FOREIGN KEY (tenant_id, sector_id) REFERENCES inbox_sectors(tenant_id, id)
        );
        CREATE UNIQUE INDEX uq_active_ticket ON inbox_tickets (tenant_id, conversation_id)
            WHERE closed_at IS NULL;
        CREATE INDEX ix_ticket_fifo ON inbox_tickets (tenant_id, sector_id, queued_at, protocol);
        CREATE TABLE inbox_movements (
            tenant_id uuid NOT NULL, operation_id uuid NOT NULL, protocol uuid NOT NULL,
            actor_id uuid NOT NULL REFERENCES tenant_users(id),
            revision integer NOT NULL CHECK (revision > 0), sector_id uuid NOT NULL,
            kind varchar(12) NOT NULL CHECK (kind IN ('open','claim','transfer','close')),
            reason varchar(400), created_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, operation_id), UNIQUE (protocol, revision),
            FOREIGN KEY (tenant_id, protocol) REFERENCES inbox_tickets(tenant_id, protocol),
            FOREIGN KEY (tenant_id, sector_id) REFERENCES inbox_sectors(tenant_id, id),
            CHECK (kind <> 'transfer' OR (reason IS NOT NULL AND length(trim(reason)) > 0))
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_sectors, inbox_memberships, inbox_tickets, inbox_movements IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_sectors) THEN
                RAISE EXCEPTION 'Preserve configured sectors and ticket history';
            END IF;
        END $$;
        DROP TABLE inbox_movements, inbox_tickets, inbox_memberships, inbox_sectors;
    """)
