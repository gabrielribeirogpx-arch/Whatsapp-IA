"""Keep historical conversations unbound. Never infer the line from a contact."""
from alembic import op

revision = "20270107_inbox_lines"
down_revision = "20270106_sector_menu"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE conversations ADD COLUMN inbox_provider uuid,
            ADD COLUMN inbox_account varchar(120), ADD COLUMN inbox_line varchar(120),
            ADD CONSTRAINT ck_inbox_connection CHECK (
                (inbox_provider IS NULL AND inbox_account IS NULL AND inbox_line IS NULL) OR
                (inbox_provider IS NOT NULL AND inbox_account IS NOT NULL AND inbox_line IS NOT NULL
                 AND btrim(inbox_line)<>'' AND btrim(inbox_account)<>''));
        CREATE UNIQUE INDEX uq_inbox_connection ON conversations
            (tenant_id,inbox_provider,inbox_account,inbox_line,phone_number) WHERE inbox_provider IS NOT NULL;
        CREATE FUNCTION preserve_inbox_line() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ROW(NEW.inbox_provider,NEW.inbox_account,NEW.inbox_line)
                    IS DISTINCT FROM ROW(OLD.inbox_provider,OLD.inbox_account,OLD.inbox_line)
                OR (OLD.inbox_provider IS NOT NULL AND ROW(NEW.tenant_id,NEW.phone_number)
                    IS DISTINCT FROM ROW(OLD.tenant_id,OLD.phone_number)) THEN
                RAISE EXCEPTION 'Immutable inbox connection';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER trg_inbox_line BEFORE UPDATE OF tenant_id,phone_number,inbox_provider,inbox_account,inbox_line
            ON conversations FOR EACH ROW EXECUTE FUNCTION preserve_inbox_line();
    """)


def downgrade():
    op.execute("""
        LOCK TABLE conversations IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM conversations WHERE inbox_provider IS NOT NULL) THEN
                RAISE EXCEPTION 'Keep bound conversations';
            END IF;
        END $$;
        DROP TRIGGER trg_inbox_line ON conversations;
        DROP FUNCTION preserve_inbox_line();
        ALTER TABLE conversations DROP COLUMN inbox_line, DROP COLUMN inbox_provider, DROP COLUMN inbox_account;
    """)
