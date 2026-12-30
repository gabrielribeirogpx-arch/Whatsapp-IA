"""Synthetic campaign evidence, independent of production document storage."""
from alembic import op

revision = "20270113_campaign_demo"
down_revision = "20270112_tenant_export"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE sia_campaign_documents (
            tenant_id uuid, contract uuid, document uuid, bill uuid NOT NULL, holder uuid NOT NULL,
            protocol uuid NOT NULL, label text NOT NULL, content bytea, sha256 text NOT NULL,
            proof_until timestamptz NOT NULL, permitted boolean NOT NULL DEFAULT false,
            PRIMARY KEY(tenant_id,contract,document),
            FOREIGN KEY(tenant_id,contract,bill) REFERENCES sia_demo_bills,
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            CHECK(octet_length(content)<=2097152)
        );
        CREATE TABLE sia_campaign_quality (
            tenant_id uuid REFERENCES tenants(id), provider uuid, line text, sequence bigint,
            degraded boolean NOT NULL, PRIMARY KEY(tenant_id,provider,line,sequence),
            CHECK(sequence>0)
        );
        CREATE TABLE sia_campaign_runs (
            armed bigint NOT NULL DEFAULT 0,
            id uuid PRIMARY KEY, tenant_id uuid NOT NULL, contract uuid NOT NULL, actor uuid NOT NULL,
            series uuid NOT NULL, occurrence int NOT NULL, revision int NOT NULL DEFAULT 1,
            fingerprint text NOT NULL, template_hash text NOT NULL, line text NOT NULL, waba text NOT NULL,
            opens int NOT NULL, closes int NOT NULL, spacing int NOT NULL, zone text NOT NULL,
            UNIQUE(tenant_id,contract,series,occurrence),
            CHECK(8<=opens AND opens<closes AND closes<=20 AND spacing BETWEEN 7 AND 90)
        );
        CREATE TABLE sia_campaign_targets (
            operation uuid PRIMARY KEY, run uuid NOT NULL REFERENCES sia_campaign_runs,
            document uuid NOT NULL, consent uuid NOT NULL, binding text NOT NULL,
            marker uuid NOT NULL UNIQUE, UNIQUE(run,document)
        );
        CREATE TABLE sia_campaign_simulator (
            operation uuid PRIMARY KEY REFERENCES sia_campaign_targets,
            reference text NOT NULL UNIQUE, pdf_hash text NOT NULL, payload_hash text NOT NULL,
            accepted_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX sia_document_subject ON sia_campaign_documents(tenant_id,contract,holder);
    """)


def downgrade():
    op.execute("""
        LOCK TABLE sia_campaign_documents,sia_campaign_runs IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM sia_campaign_quality) OR EXISTS(SELECT FROM sia_campaign_documents) OR EXISTS(SELECT FROM sia_campaign_runs)
                THEN RAISE EXCEPTION 'Retain campaign evidence'; END IF;
        END $$;
        DROP TABLE sia_campaign_quality,sia_campaign_simulator,sia_campaign_targets,sia_campaign_runs,sia_campaign_documents;
    """)
