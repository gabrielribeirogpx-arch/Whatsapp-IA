"""Bounded transport for reviewed export snapshots."""
from alembic import op

revision = "20270115_export_parts"
down_revision = "20270114_inbox_auto"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE inbox_export_jobs ADD COLUMN multipart boolean NOT NULL DEFAULT false,
            ADD COLUMN confirmed_at timestamptz, ADD COLUMN confirmation text;
        ALTER TABLE inbox_export_review ADD COLUMN object_manifest_sha256 text;
        ALTER TABLE inbox_export_objects ADD COLUMN segmented_bytes bigint
            CHECK (segmented_bytes BETWEEN 1 AND 67108864 AND content IS NULL);
        CREATE TABLE inbox_export_segments (
            tenant_id uuid, message_id uuid, object_id uuid, ordinal int CHECK(ordinal BETWEEN 1 AND 64),
            content bytea NOT NULL CHECK(octet_length(content) BETWEEN 1 AND 1048576),
            PRIMARY KEY (tenant_id,message_id,object_id,ordinal),
            FOREIGN KEY (tenant_id,message_id,object_id) REFERENCES inbox_export_objects
        );
        CREATE TABLE inbox_export_parts (
            tenant_id uuid, operation uuid, ordinal int CHECK(ordinal BETWEEN 1 AND 4096),
            bytes int NOT NULL CHECK(bytes BETWEEN 1 AND 1048576),
            digest text NOT NULL, challenge uuid NOT NULL, proof text NOT NULL,
            sealed bytea, requested_at timestamptz,
            PRIMARY KEY(tenant_id,operation,ordinal),
            FOREIGN KEY(tenant_id,operation) REFERENCES inbox_export_jobs
        );
        CREATE FUNCTION inbox_export_scrub() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.multipart AND NEW.state IN ('released','expired','revoked') THEN
                UPDATE inbox_export_parts SET sealed=NULL
                WHERE tenant_id=NEW.tenant_id AND operation=NEW.operation AND sealed IS NOT NULL;
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER scrub_export AFTER UPDATE OF state ON inbox_export_jobs
          FOR EACH ROW EXECUTE FUNCTION inbox_export_scrub();
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_export_jobs,inbox_export_segments,inbox_export_objects,inbox_export_review
            IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_export_jobs WHERE multipart)
               OR EXISTS (SELECT FROM inbox_export_objects WHERE segmented_bytes IS NOT NULL)
               OR EXISTS (SELECT FROM inbox_export_segments)
               OR EXISTS (SELECT FROM inbox_export_review WHERE object_manifest_sha256 IS NOT NULL)
            THEN RAISE EXCEPTION 'Retain multipart evidence'; END IF;
        END $$;
        DROP TRIGGER scrub_export ON inbox_export_jobs;
        DROP FUNCTION inbox_export_scrub();
        DROP TABLE inbox_export_parts,inbox_export_segments;
        ALTER TABLE inbox_export_objects DROP COLUMN segmented_bytes;
        ALTER TABLE inbox_export_review DROP COLUMN object_manifest_sha256;
        ALTER TABLE inbox_export_jobs DROP COLUMN multipart, DROP COLUMN confirmed_at, DROP COLUMN confirmation;
    """)
