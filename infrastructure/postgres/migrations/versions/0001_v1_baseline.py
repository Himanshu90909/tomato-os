"""v1 baseline: teams, keys, routing, prompts, evals, traces, usage, cache, orders

Executes infrastructure/postgres/v1_schema.sql (idempotent: CREATE ... IF NOT EXISTS) so that
databases created by Tomato v1 are adopted in place and fresh databases get the same tables.

Revision ID: 0001
Revises:
"""
from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SQL = Path(__file__).resolve().parents[2] / "v1_schema.sql"


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SQL.read_text())


def downgrade() -> None:
    for t in ["refund_actions", "orders", "semantic_cache", "usage_daily", "traces", "eval_results", "eval_runs",
              "eval_datasets", "prompt_versions", "prompt_registry", "routing_rules", "api_keys", "teams"]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
