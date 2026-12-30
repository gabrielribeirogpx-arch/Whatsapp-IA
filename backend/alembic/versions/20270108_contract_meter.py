"""Monthly operational units. Not an invoice or a provider tariff."""
from alembic import op

revision = "20270108_contract_meter"
down_revision = "20270107_inbox_lines"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_contract_terms (
            tenant_id uuid REFERENCES tenants(id), period date NOT NULL, category text NOT NULL,
            contract varchar(60) NOT NULL, unit varchar(48) NOT NULL,
            base_units integer NOT NULL CHECK(base_units > 0),
            unit_price numeric(15,6) NOT NULL CHECK(unit_price >= 0),
            editor uuid NOT NULL REFERENCES tenant_users(id), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,period,category),
            CHECK(extract(day FROM period)=1)
        );
        CREATE TABLE inbox_contract_orders (
            tenant_id uuid, period date, category text, order_ref varchar(60),
            authorized_by uuid NOT NULL REFERENCES tenant_users(id),
            extra integer NOT NULL CHECK(extra > 0), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,period,category,order_ref),
            FOREIGN KEY(tenant_id,period,category) REFERENCES inbox_contract_terms
        );
        CREATE TABLE inbox_contract_events (
            tenant_id uuid, period date NOT NULL, category text, operation uuid,
            protocol uuid NOT NULL, provider uuid, line text, reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,category,operation),
            FOREIGN KEY(tenant_id,period,category) REFERENCES inbox_contract_terms,
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol)
        );
        CREATE INDEX ix_inbox_contract_period ON inbox_contract_events(tenant_id,period,category);
        CREATE TABLE inbox_contract_alerts (
            tenant_id uuid, period date, category text, allocated bigint NOT NULL, ceiling bigint NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,period,category),
            FOREIGN KEY(tenant_id,period,category) REFERENCES inbox_contract_terms
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_contract_terms IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_contract_terms) THEN RAISE EXCEPTION 'Retain metering evidence'; END IF;
        END $$;
        DROP TABLE inbox_contract_alerts, inbox_contract_events, inbox_contract_orders, inbox_contract_terms;
    """)
