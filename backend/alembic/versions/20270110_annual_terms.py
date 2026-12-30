"""Optional annual procurement envelope for sector notices."""
from alembic import op

revision = "20270110_annual_terms"
down_revision = "20270109_sia_fixture"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_annual_items (
            tenant_id uuid REFERENCES tenants(id), start_month date, item text,
            contract text NOT NULL, actions text[] NOT NULL,
            base_units integer NOT NULL CHECK(base_units>0),
            reserve_units integer NOT NULL CHECK(reserve_units>=0),
            unit_price numeric(15,6) NOT NULL CHECK(unit_price>=0),
            allowance jsonb NOT NULL, editor uuid NOT NULL REFERENCES tenant_users(id),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,start_month,item),
            CHECK(item IN ('utility','marketing','service') AND extract(day FROM start_month)=1)
        );
        CREATE TABLE inbox_annual_orders (
            tenant_id uuid, start_month date, item text, reference text,
            tier text NOT NULL CHECK(tier IN ('reserve','addendum')),
            units integer NOT NULL CHECK(units>0),
            editor uuid NOT NULL REFERENCES tenant_users(id), authorized_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            revoked_at timestamptz, revoked_by uuid REFERENCES tenant_users(id),
            PRIMARY KEY(tenant_id,start_month,item,reference),
            FOREIGN KEY(tenant_id,start_month,item) REFERENCES inbox_annual_items
        );
        CREATE TABLE inbox_annual_events (
            tenant_id uuid, operation uuid, start_month date NOT NULL, item text NOT NULL,
            source text NOT NULL, protocol uuid NOT NULL, provider uuid NOT NULL, line text NOT NULL,
            reference text, reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            delivered_at timestamptz, receipt bigint, billed boolean,
            outcome text NOT NULL DEFAULT 'pending' CHECK(outcome IN ('pending','paid','free','waived','review')),
            PRIMARY KEY(tenant_id,operation),
            FOREIGN KEY(tenant_id,start_month,item) REFERENCES inbox_annual_items,
            FOREIGN KEY(tenant_id,start_month,item,reference) REFERENCES inbox_annual_orders,
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol)
        );
        CREATE INDEX ix_annual_totals ON inbox_annual_events(tenant_id,start_month,item,outcome,reference);
        CREATE INDEX ix_annual_delivery ON inbox_annual_events(tenant_id,delivered_at,line);
        CREATE TABLE inbox_annual_outbox (
            tenant_id uuid, start_month date, item text, notice uuid NOT NULL UNIQUE,
            units integer NOT NULL, body text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,start_month,item),
            FOREIGN KEY(tenant_id,start_month,item) REFERENCES inbox_annual_items
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_annual_items IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_annual_items) THEN RAISE EXCEPTION 'Keep annual evidence'; END IF;
        END $$;
        DROP TABLE inbox_annual_outbox, inbox_annual_events, inbox_annual_orders, inbox_annual_items;
    """)
