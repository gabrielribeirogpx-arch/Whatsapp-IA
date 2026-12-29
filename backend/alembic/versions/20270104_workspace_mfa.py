"""Optional MFA. No existing account or tenant is enrolled implicitly."""
from alembic import op

revision = "20270104_workspace_mfa"
down_revision = "20270103_inbox_guidance"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE tenants ADD COLUMN mfa_required boolean NOT NULL DEFAULT false;
        ALTER TABLE tenant_users ADD COLUMN mfa_enrolled boolean NOT NULL DEFAULT false;
        ALTER TABLE user_sessions ADD COLUMN mfa_verified_at timestamp;
        CREATE TABLE workspace_factors (
            user_id uuid PRIMARY KEY REFERENCES tenant_users(id) ON DELETE CASCADE,
            tenant_id uuid NOT NULL REFERENCES tenants(id),
            pending text, pending_until bigint, pending_session text,
            active_secret text, last_step bigint,
            failures int NOT NULL DEFAULT 0, bucket bigint NOT NULL DEFAULT 0
        );
        CREATE TABLE workspace_recovery (
            user_id uuid NOT NULL REFERENCES workspace_factors(user_id) ON DELETE CASCADE,
            fingerprint text NOT NULL, PRIMARY KEY(user_id,fingerprint)
        );
    """)


def downgrade():
    op.execute("""
        LOCK TABLE tenants, tenant_users, workspace_factors IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM tenants WHERE mfa_required)
               OR EXISTS (SELECT FROM tenant_users WHERE mfa_enrolled)
               OR EXISTS (SELECT FROM workspace_factors WHERE pending IS NOT NULL OR active_secret IS NOT NULL)
            THEN RAISE EXCEPTION 'Preserve authentication factors'; END IF;
        END $$;
        DROP TABLE workspace_recovery, workspace_factors;
        ALTER TABLE user_sessions DROP COLUMN mfa_verified_at;
        ALTER TABLE tenant_users DROP COLUMN mfa_enrolled;
        ALTER TABLE tenants DROP COLUMN mfa_required;
    """)
