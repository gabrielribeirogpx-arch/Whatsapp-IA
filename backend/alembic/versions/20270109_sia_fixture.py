"""Isolated synthetic bill adapter. No banking or messaging integration."""
from alembic import op

revision = "20270109_sia_fixture"
down_revision = "20270108_contract_meter"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE sia_demo_bills (
            tenant_id uuid REFERENCES tenants(id), contract uuid, bill uuid, holder uuid NOT NULL,
            handle uuid NOT NULL UNIQUE, sealed text NOT NULL,
            state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','settled','cancelled')),
            imported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id, contract, bill)
        );
        CREATE TABLE sia_demo_permissions (
            tenant_id uuid REFERENCES tenants(id), contract uuid, holder uuid,
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(), granted boolean NOT NULL,
            revision uuid NOT NULL,
            PRIMARY KEY(tenant_id,contract,holder)
        );
        CREATE TABLE sia_demo_notices (
            tenant_id uuid, contract uuid, bill uuid NOT NULL, operation uuid,
            holder uuid NOT NULL, consent uuid, actor uuid NOT NULL,
            state text NOT NULL CHECK(state IN ('reserved','blocked','simulated')),
            reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(), simulated_at timestamptz,
            PRIMARY KEY (tenant_id,contract,operation),
            FOREIGN KEY (tenant_id,contract,bill) REFERENCES sia_demo_bills
        );
        CREATE INDEX sia_demo_contact_interval ON sia_demo_notices(tenant_id,holder,simulated_at);
        CREATE TABLE sia_demo_audit (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, tenant_id uuid NOT NULL,
            contract uuid NOT NULL, actor uuid, handle uuid, operation uuid,
            event text NOT NULL, total int NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), keep_until timestamptz NOT NULL,
            CHECK(keep_until >= recorded_at + interval '5 years')
        );
        CREATE INDEX sia_demo_reports ON sia_demo_audit(tenant_id,contract,id);
        CREATE FUNCTION sia_demo_retain() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' OR clock_timestamp()<OLD.keep_until THEN
                RAISE EXCEPTION 'Preserve audit events';
            END IF;
            RETURN OLD;
        END $$;
        CREATE TRIGGER sia_demo_archive BEFORE DELETE OR UPDATE ON sia_demo_audit
            FOR EACH ROW EXECUTE FUNCTION sia_demo_retain();
    """)


def downgrade():
    op.execute("""
        LOCK TABLE sia_demo_bills, sia_demo_permissions, sia_demo_notices, sia_demo_audit IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM sia_demo_bills) OR EXISTS(SELECT FROM sia_demo_audit)
              OR EXISTS(SELECT FROM sia_demo_permissions) THEN RAISE EXCEPTION 'Keep demo evidence'; END IF;
        END $$;
        DROP TABLE sia_demo_notices, sia_demo_permissions, sia_demo_bills, sia_demo_audit;
        DROP FUNCTION sia_demo_retain();
    """)
