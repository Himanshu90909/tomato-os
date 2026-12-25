"""teams without an explicit org_id land in the 'default' organization

Keeps the spec-mandated evaluation hook (POST /api/eval/team), legacy v1 scripts and seed data working
after org_id became NOT NULL. The v2 control plane always sets org_id explicitly, so this only ever
fires for those legacy/hook paths. A BEFORE INSERT trigger is used (a column DEFAULT can't run a subquery).

Revision ID: 0003
Revises: 0002
"""
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        INSERT INTO organizations (slug, name) VALUES ('default', 'Default Organization')
        ON CONFLICT (slug) DO NOTHING
    """)
    op.execute("""
        CREATE FUNCTION teams_default_org() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.org_id IS NULL THEN
            SELECT id INTO NEW.org_id FROM organizations WHERE slug = 'default';
          END IF;
          RETURN NEW;
        END $$;
    """)
    op.execute("""
        CREATE TRIGGER teams_default_org_trg BEFORE INSERT ON teams
        FOR EACH ROW EXECUTE FUNCTION teams_default_org();
    """)
    # NOT NULL is checked after BEFORE triggers, but the column constraint is evaluated per-statement
    # parse; relax it to DEFERRABLE-equivalent by keeping NOT NULL (trigger fills the value first).


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS teams_default_org_trg ON teams")
    op.execute("DROP FUNCTION IF EXISTS teams_default_org()")
