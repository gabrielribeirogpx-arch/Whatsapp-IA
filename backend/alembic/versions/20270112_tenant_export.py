"""Opt-in synthetic portability. Objects and approvals come from an isolated fixture."""
from alembic import op

revision = "20270112_tenant_export"
down_revision = "20270111_privacy_requests"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_export_grants (
            tenant_id uuid REFERENCES tenants(id), actor uuid REFERENCES tenant_users(id),
            revision uuid NOT NULL, revoked boolean NOT NULL DEFAULT false,
            PRIMARY KEY(tenant_id,actor)
        );
        CREATE TABLE inbox_export_jobs (
            tenant_id uuid, operation uuid, actor uuid NOT NULL, revision uuid NOT NULL,
            state text NOT NULL CHECK(state IN ('pending','ready','partial','limit','released','expired','revoked')),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '15 minutes',
            last_queue timestamptz, digest text, sealed bytea, issues integer,
            PRIMARY KEY(tenant_id,operation),
            FOREIGN KEY(tenant_id,actor) REFERENCES inbox_export_grants
        );
        CREATE INDEX inbox_export_expiry ON inbox_export_jobs(expires_at) WHERE sealed IS NOT NULL;
        CREATE TABLE inbox_export_log (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, tenant_id uuid NOT NULL, operation uuid NOT NULL,
            actor uuid NOT NULL, event text NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY(tenant_id,operation) REFERENCES inbox_export_jobs
        );
        CREATE TABLE inbox_export_review (
            tenant_id uuid REFERENCES tenants(id), dataset text, row_id text,
            approved_sha256 text NOT NULL, objects integer CHECK(objects BETWEEN 0 AND 50),
            PRIMARY KEY(tenant_id,dataset,row_id)
        );
        CREATE TABLE inbox_export_objects (
            tenant_id uuid REFERENCES tenants(id), message_id uuid REFERENCES messages(id), object_id uuid,
            sha256 text NOT NULL, content bytea CHECK(octet_length(content)<=2097152),
            PRIMARY KEY(tenant_id,message_id,object_id)
        );
        CREATE TABLE inbox_erasure_hold (
            tenant_id uuid, operation uuid, transferred_at timestamptz NOT NULL,
            legal_hold boolean NOT NULL DEFAULT true, reviewed_by uuid REFERENCES tenant_users(id),
            simulated_at timestamptz,
            PRIMARY KEY(tenant_id,operation),
            FOREIGN KEY(tenant_id,operation) REFERENCES inbox_privacy_jobs
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_export_grants,inbox_export_review,inbox_export_objects,inbox_erasure_hold IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_export_grants) OR EXISTS(SELECT FROM inbox_export_review)
                OR EXISTS(SELECT FROM inbox_export_objects) OR EXISTS(SELECT FROM inbox_erasure_hold)
            THEN RAISE EXCEPTION 'Preserve export evidence'; END IF;
        END $$;
        DROP TABLE inbox_export_log,inbox_export_jobs,inbox_export_grants,inbox_export_review,
            inbox_export_objects,inbox_erasure_hold;
    """)
