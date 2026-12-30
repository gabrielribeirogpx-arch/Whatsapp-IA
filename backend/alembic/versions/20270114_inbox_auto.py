"""One auditable automatic decision per trigger and sector protocol."""
from alembic import op

revision = "20270114_inbox_auto"
down_revision = "20270113_campaign_demo"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE inbox_notices DROP CONSTRAINT inbox_notices_kind_check;
        ALTER TABLE inbox_notices ADD CONSTRAINT inbox_notices_kind_check
            CHECK(kind IN ('away','resume','survey','menu','guide'));
        ALTER TABLE inbox_guides ADD COLUMN for_contact boolean NOT NULL DEFAULT false;
        CREATE TABLE inbox_auto_turns (
            tenant_id uuid NOT NULL, protocol uuid NOT NULL, revision int NOT NULL,
            sector_id uuid NOT NULL, actor uuid NOT NULL, kind text NOT NULL,
            receipt bigint UNIQUE REFERENCES inbox_signals(receipt), message_id uuid,
            topic text, version int, decision text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            publish_after timestamptz DEFAULT clock_timestamp(),
            operation uuid UNIQUE REFERENCES inbox_notices(operation_id),
            PRIMARY KEY(tenant_id,protocol,kind),
            FOREIGN KEY(tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            FOREIGN KEY(tenant_id,topic,version) REFERENCES inbox_guides(tenant_id,topic,version),
            CHECK(kind IN ('away','guide','survey')),
            CHECK(kind='survey' OR receipt IS NOT NULL),
            CHECK(kind<>'guide' OR message_id IS NOT NULL)
        );
        CREATE INDEX inbox_auto_pending ON inbox_auto_turns(publish_after)
            WHERE operation IS NOT NULL AND publish_after IS NOT NULL;
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_auto_turns IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM inbox_auto_turns)
                THEN RAISE EXCEPTION 'Retain automation decisions'; END IF;
        END $$;
        DROP TABLE inbox_auto_turns;
        ALTER TABLE inbox_guides DROP COLUMN for_contact;
        ALTER TABLE inbox_notices DROP CONSTRAINT inbox_notices_kind_check;
        ALTER TABLE inbox_notices ADD CONSTRAINT inbox_notices_kind_check
            CHECK(kind IN ('away','resume','survey','menu'));
    """)
