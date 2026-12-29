"""Immutable sector menu revisions and signed contact decisions."""
from alembic import op

revision = "20270106_sector_menu"
down_revision = "20270105_sector_notices"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_menus (
            tenant_id uuid NOT NULL REFERENCES tenants(id), revision int NOT NULL CHECK (revision>0),
            editor uuid NOT NULL REFERENCES tenant_users(id), enabled boolean NOT NULL,
            options uuid[] NOT NULL CHECK (cardinality(options)=6), fallback uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,revision),
            FOREIGN KEY(tenant_id,fallback) REFERENCES inbox_sectors(tenant_id,id)
        );
        CREATE TABLE inbox_menu_events (
            receipt bigint PRIMARY KEY REFERENCES whatsapp_ingress.receipt(id),
            tenant_id uuid NOT NULL, menu int NOT NULL, message_id uuid NOT NULL UNIQUE REFERENCES messages(id),
            protocol uuid, revision int, sector_id uuid, reason text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(tenant_id,menu) REFERENCES inbox_menus(tenant_id,revision),
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            FOREIGN KEY(tenant_id,sector_id) REFERENCES inbox_sectors(tenant_id,id),
            UNIQUE(protocol,revision)
        );
        ALTER TABLE inbox_notices DROP CONSTRAINT inbox_notices_kind_check;
        ALTER TABLE inbox_notices ADD CONSTRAINT inbox_notices_kind_check
            CHECK(kind IN ('away','resume','survey','menu'));
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_menus, inbox_menu_events, inbox_notices IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_menus) OR EXISTS(SELECT FROM inbox_notices WHERE kind='menu') THEN
                RAISE EXCEPTION 'Preserve menu history';
            END IF;
        END $$;
        ALTER TABLE inbox_notices DROP CONSTRAINT inbox_notices_kind_check;
        ALTER TABLE inbox_notices ADD CONSTRAINT inbox_notices_kind_check CHECK(kind IN ('away','resume','survey'));
        DROP TABLE inbox_menu_events, inbox_menus;
    """)
