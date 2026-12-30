"""Request metadata only. The application never deletes customer data here."""
from alembic import op

revision = "20270111_privacy_requests"
down_revision = "20270110_annual_terms"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_privacy_jobs (
            tenant_id uuid, operation uuid, protocol uuid NOT NULL, revision integer NOT NULL,
            owner_id uuid NOT NULL REFERENCES tenant_users(id),
            kind text NOT NULL CHECK(kind IN ('export','erasure')),
            state text NOT NULL CHECK(state IN ('requested','held','prepared','cancelled')),
            created_at timestamptz NOT NULL, expires_at timestamptz, keep_until timestamptz NOT NULL,
            digest text, event_count integer,
            PRIMARY KEY(tenant_id,operation),
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            CHECK((kind='export')=(expires_at IS NOT NULL))
        );
        CREATE TABLE inbox_privacy_log (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL, operation uuid NOT NULL, actor uuid NOT NULL,
            action text NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(tenant_id,operation) REFERENCES inbox_privacy_jobs
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_privacy_jobs IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_privacy_jobs) THEN RAISE EXCEPTION 'Retain privacy requests'; END IF;
        END $$;
        DROP TABLE inbox_privacy_log, inbox_privacy_jobs;
    """)
