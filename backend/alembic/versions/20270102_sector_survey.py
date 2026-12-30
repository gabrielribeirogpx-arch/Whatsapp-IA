"""One optional satisfaction survey per closed sector ticket."""
from alembic import op

revision = "20270102_sector_survey"
down_revision = "20270101_sector_permission"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE inbox_surveys (
            tenant_id uuid NOT NULL,
            protocol uuid PRIMARY KEY,
            permission bigint NOT NULL REFERENCES inbox_signals(receipt),
            csat smallint CHECK (csat BETWEEN 1 AND 5),
            nps smallint CHECK (nps BETWEEN 0 AND 10),
            csat_receipt bigint UNIQUE REFERENCES inbox_signals(receipt),
            nps_receipt bigint UNIQUE REFERENCES inbox_signals(receipt),
            FOREIGN KEY (tenant_id,protocol) REFERENCES inbox_tickets(tenant_id,protocol),
            CHECK ((csat IS NULL) = (csat_receipt IS NULL)),
            CHECK ((nps IS NULL) = (nps_receipt IS NULL))
        );
        CREATE INDEX ix_inbox_sector_closed ON inbox_tickets(tenant_id,sector_id,closed_at)
            WHERE closed_at IS NOT NULL;
    """)


def downgrade():
    op.execute("""
        LOCK TABLE inbox_surveys IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_surveys) THEN
                RAISE EXCEPTION 'Preserve satisfaction records';
            END IF;
        END $$;
        DROP INDEX ix_inbox_sector_closed;
        DROP TABLE inbox_surveys;
    """)
