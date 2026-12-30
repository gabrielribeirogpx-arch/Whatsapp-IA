"""Reviewed evidence and minimal decision ledger for the human Inbox."""
from alembic import op

revision = "20270103_inbox_guidance"
down_revision = "20270102_sector_survey"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_guides (
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            topic text NOT NULL, version int NOT NULL CHECK (version > 0),
            question text NOT NULL, source_id uuid NOT NULL, chunk_id uuid NOT NULL,
            title text NOT NULL, digest text NOT NULL, excerpt text NOT NULL,
            expires_at timestamptz NOT NULL,
            author uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            reviewer uuid, published_at timestamptz, retired_at timestamptz, retired_by uuid,
            PRIMARY KEY(tenant_id,topic,version)
        );
        CREATE UNIQUE INDEX uq_live_guide ON inbox_guides(tenant_id,topic)
            WHERE published_at IS NOT NULL AND retired_at IS NULL;
        CREATE TABLE inbox_consultations (
            tenant_id uuid NOT NULL, operation_id uuid NOT NULL,
            protocol uuid NOT NULL, revision int NOT NULL, actor uuid NOT NULL,
            fingerprint text NOT NULL, decision text NOT NULL, topic text, version int,
            consulted_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY(tenant_id,operation_id),
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            FOREIGN KEY(tenant_id,topic,version) REFERENCES inbox_guides(tenant_id,topic,version)
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_guides, inbox_consultations IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_guides) OR EXISTS (SELECT FROM inbox_consultations) THEN
                RAISE EXCEPTION 'Preserve review history';
            END IF;
        END $$;
        DROP TABLE inbox_consultations, inbox_guides;
    """)
