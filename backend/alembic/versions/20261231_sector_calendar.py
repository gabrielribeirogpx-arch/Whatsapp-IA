"""Optional weekly hours and holidays for the sector pilot."""
from alembic import op
import sqlalchemy as sa

revision = "20261231_sector_calendar"
down_revision = "20261230_inbox_sectors"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("inbox_sectors", sa.Column("service_calendar", sa.JSON(), nullable=True))


def downgrade():
    op.execute("""
        LOCK TABLE inbox_sectors IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM inbox_sectors WHERE service_calendar IS NOT NULL) THEN
                RAISE EXCEPTION 'Preserve configured service calendars';
            END IF;
        END $$;
    """)
    op.drop_column("inbox_sectors", "service_calendar")
