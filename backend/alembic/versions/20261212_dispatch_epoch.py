"""Fence outbound sends across a change of conversation owner."""
from alembic import op

revision = "20261212_dispatch_epoch"
down_revision = "20261211_delivery_bridge"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE conversations ADD COLUMN dispatch_epoch bigint NOT NULL DEFAULT 0;
        CREATE FUNCTION wazza_dispatch_lock(uuid) RETURNS bigint LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT hashtextextended('wazza/send/' || $1::text, 0)
        $$;
        CREATE FUNCTION wazza_change_dispatch_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (OLD.mode, OLD.assigned_user_id) IS DISTINCT FROM (NEW.mode, NEW.assigned_user_id) THEN
                IF NOT pg_try_advisory_xact_lock(wazza_dispatch_lock(OLD.id)) THEN
                    RAISE EXCEPTION 'dispatch_in_progress' USING ERRCODE = 'WZ001';
                END IF;
                NEW.dispatch_epoch := OLD.dispatch_epoch + 1;
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER wazza_dispatch_owner BEFORE UPDATE ON conversations
            FOR EACH ROW EXECUTE FUNCTION wazza_change_dispatch_epoch();
        CREATE TABLE whatsapp_dispatch_origin (
            operation_id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            conversation_id uuid NOT NULL REFERENCES conversations(id),
            provider_id uuid NOT NULL,
            line text NOT NULL,
            epoch bigint NOT NULL,
            superseded_at timestamptz,
            actor_id uuid,
            inbox_message uuid UNIQUE REFERENCES messages(id),
            CHECK ((actor_id IS NULL) = (inbox_message IS NULL)),
            CHECK (inbox_message IS NULL OR operation_id = inbox_message)
        );
    """)


def downgrade():
    raise RuntimeError("Pending sends require a consumer that honors dispatch_epoch")
