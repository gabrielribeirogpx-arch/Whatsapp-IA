"""No dispatch capability. Synthetic campaign prevalidation only."""
from alembic import op

revision = "20270116_campaign_batches"
down_revision = "20270115_export_parts"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE sia_campaign_imports (
            tenant_id uuid REFERENCES tenants(id), contract uuid, operation uuid,
            actor uuid NOT NULL, template uuid NOT NULL, pages int NOT NULL CHECK(pages BETWEEN 1 AND 20),
            mapping jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '1 hour',
            last_queue timestamptz, state text NOT NULL DEFAULT 'uploading'
                CHECK(state IN ('uploading','pending','validated','rejected','expired')),
            digest text, report jsonb,
            PRIMARY KEY(tenant_id,contract,operation)
        );
        CREATE TABLE sia_campaign_pages (
            tenant_id uuid, contract uuid, operation uuid, page int CHECK(page BETWEEN 1 AND 20),
            rows int NOT NULL CHECK(rows BETWEEN 1 AND 500),
            digest text NOT NULL, sealed bytea,
            PRIMARY KEY(tenant_id,contract,operation,page),
            FOREIGN KEY(tenant_id,contract,operation) REFERENCES sia_campaign_imports
        );
        CREATE INDEX sia_import_expiry ON sia_campaign_imports(expires_at) WHERE state IN ('uploading','pending');
    """)


def downgrade():
    op.execute("""
        LOCK TABLE sia_campaign_imports IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM sia_campaign_imports) THEN RAISE EXCEPTION 'Retain import evidence'; END IF;
        END $$;
        DROP TABLE sia_campaign_pages,sia_campaign_imports;
    """)
