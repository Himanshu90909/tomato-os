"""identity, RBAC, key expiry, encrypted provider credentials, audit log, pgvector cache

Existing v1 teams are adopted into a 'default' organization so upgrades are lossless.

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

EMBED_DIM = 768


def _uuid_pk():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _now(name="created_at"):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "organizations", _uuid_pk(),
        sa.Column("slug", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False), _now(),
        sa.Column("settings", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("disabled_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "users", _uuid_pk(),
        sa.Column("email", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False, server_default=""),
        sa.Column("password_hash", sa.Text, nullable=False), _now(),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.Column("disabled_at", sa.DateTime(timezone=True)),
        sa.Column("failed_logins", sa.Integer, nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "memberships", _uuid_pk(),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.Text, nullable=False, server_default="member"), _now(),
        sa.UniqueConstraint("org_id", "user_id"),
        sa.CheckConstraint("role IN ('owner','admin','member','viewer')", name="ck_membership_role"),
    )
    op.create_table(
        "user_sessions", _uuid_pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True), _now(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("user_agent", sa.Text),
    )

    # ---- adopt v1 teams into a default org
    op.execute("""
        INSERT INTO organizations (slug, name) VALUES ('default', 'Default Organization')
        ON CONFLICT (slug) DO NOTHING
    """)
    op.add_column("teams", sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE")))
    op.execute("UPDATE teams SET org_id = (SELECT id FROM organizations WHERE slug='default') WHERE org_id IS NULL")
    op.alter_column("teams", "org_id", nullable=False)
    op.add_column("teams", sa.Column("daily_budget_inr", sa.Numeric(12, 2)))
    op.add_column("teams", sa.Column("daily_token_budget", sa.BigInteger))
    op.create_index("teams_org_idx", "teams", ["org_id"])
    op.create_unique_constraint("uq_team_org_slug", "teams", ["org_id", "slug"])

    op.create_table(
        "team_memberships", _uuid_pk(),
        sa.Column("team_id", UUID(as_uuid=True), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.Text, nullable=False, server_default="developer"), _now(),
        sa.UniqueConstraint("team_id", "user_id"),
        sa.CheckConstraint("role IN ('lead','developer','viewer')", name="ck_team_membership_role"),
    )

    # ---- api key lifecycle
    op.add_column("api_keys", sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")))
    op.add_column("api_keys", sa.Column("expires_at", sa.DateTime(timezone=True)))
    op.add_column("api_keys", sa.Column("last_used_at", sa.DateTime(timezone=True)))

    # ---- encrypted provider credentials
    op.create_table(
        "provider_credentials", _uuid_pk(),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("label", sa.Text, nullable=False, server_default="default"),
        sa.Column("ciphertext", sa.Text, nullable=False),
        sa.Column("hint", sa.Text, nullable=False),
        sa.Column("base_url", sa.Text),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()), _now(),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("rotated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("org_id", "provider", "label"),
    )

    # ---- append-only audit log
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True), _now("ts"),
        sa.Column("org_id", UUID(as_uuid=True)),
        sa.Column("actor_user_id", UUID(as_uuid=True)),
        sa.Column("actor_label", sa.Text, nullable=False, server_default="system"),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_type", sa.Text),
        sa.Column("target_id", sa.Text),
        sa.Column("outcome", sa.Text, nullable=False, server_default="success"),
        sa.Column("ip", sa.Text),
        sa.Column("details", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.create_index("audit_org_ts", "audit_logs", ["org_id", "ts"])
    # enforce append-only at the database level, not just by convention
    op.execute("""
        CREATE FUNCTION audit_logs_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'audit_logs is append-only'; END $$;
    """)
    op.execute("""
        CREATE TRIGGER audit_logs_no_update BEFORE UPDATE OR DELETE ON audit_logs
        FOR EACH ROW EXECUTE FUNCTION audit_logs_immutable();
    """)

    # ---- pgvector semantic cache (replaces the double precision[] table; v1 table kept for rollback)
    op.create_table(
        "semantic_cache_v2",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("team_id", UUID(as_uuid=True), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("prompt_norm", sa.Text, nullable=False),
        sa.Column("prompt_hash", sa.Text, nullable=False),
        sa.Column("embedding", Vector(EMBED_DIM), nullable=False),
        sa.Column("response", JSONB, nullable=False),
        sa.Column("model_used", sa.Text, nullable=False),
        sa.Column("provider", sa.Text, nullable=False), _now(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hits", sa.Integer, nullable=False, server_default="0"),
        sa.UniqueConstraint("team_id", "scope", "prompt_hash"),
    )
    op.create_index("sc2_team_scope", "semantic_cache_v2", ["team_id", "scope", "expires_at"])
    op.execute("CREATE INDEX sc2_embedding_hnsw ON semantic_cache_v2 USING hnsw (embedding vector_cosine_ops)")


def downgrade() -> None:
    op.drop_table("semantic_cache_v2")
    op.execute("DROP TRIGGER IF EXISTS audit_logs_no_update ON audit_logs")
    op.execute("DROP FUNCTION IF EXISTS audit_logs_immutable()")
    op.drop_table("audit_logs")
    op.drop_table("provider_credentials")
    for c in ("last_used_at", "expires_at", "created_by"):
        op.drop_column("api_keys", c)
    op.drop_table("team_memberships")
    op.drop_constraint("uq_team_org_slug", "teams")
    op.drop_index("teams_org_idx", "teams")
    for c in ("daily_token_budget", "daily_budget_inr", "org_id"):
        op.drop_column("teams", c)
    op.drop_table("user_sessions")
    op.drop_table("memberships")
    op.drop_table("users")
    op.drop_table("organizations")
