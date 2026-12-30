"""One immutable scheduling receipt per reviewed synthetic campaign page."""
from alembic import op

revision = "20270117_series"
down_revision = "20270116_campaign_batches"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE sia_campaign_pages ADD COLUMN bindings text[];
        CREATE TABLE sia_series_receipts (
            tenant_id uuid, contract uuid, operation uuid, page int,
            manifest text NOT NULL, fingerprint text NOT NULL, scheduled_at timestamptz NOT NULL,
            run uuid UNIQUE REFERENCES sia_campaign_runs(id),
            accepted int NOT NULL CHECK(accepted BETWEEN 0 AND 500),
            rejected int NOT NULL CHECK(rejected BETWEEN 0 AND 500),
            blocked int NOT NULL CHECK(blocked BETWEEN 0 AND 500),
            issues jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(tenant_id,contract,operation,page),
            FOREIGN KEY(tenant_id,contract,operation,page) REFERENCES sia_campaign_pages,
            CHECK((accepted=0)=(run IS NULL)),
            CHECK(accepted+rejected+blocked BETWEEN 1 AND 500)
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE sia_series_receipts,sia_campaign_pages IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM sia_series_receipts) OR EXISTS(SELECT FROM sia_campaign_pages WHERE bindings IS NOT NULL)
                THEN RAISE EXCEPTION 'Retain scheduling evidence'; END IF;
        END $$;
        DROP TABLE sia_series_receipts;
        ALTER TABLE sia_campaign_pages DROP COLUMN bindings;
    """)
