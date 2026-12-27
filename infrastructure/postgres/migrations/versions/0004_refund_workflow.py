"""M8: refund workflow tables — customers, approval queue, idempotent executions.

The reference agent needs four things the baseline schema did not have:
  * a customer record to validate ownership against (orders only carried a name and email),
  * an approval queue so a human decision is a stored fact and not a tool argument,
  * an idempotency key so a retried execute cannot pay out twice,
  * a refund status the agent can read back instead of guessing.

Additive only: no existing column is dropped, `orders` and `refund_actions` keep their rows.

Revision ID: 0004
Revises: 0003
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            customer_id  text PRIMARY KEY,
            name         text NOT NULL,
            email        text,
            phone        text,
            tier         text NOT NULL DEFAULT 'standard',
            created_at   timestamptz NOT NULL DEFAULT now()
        )
    """)

    op.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_id text")
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'orders_customer_fk') THEN
                ALTER TABLE orders
                    ADD CONSTRAINT orders_customer_fk
                    FOREIGN KEY (customer_id) REFERENCES customers(customer_id) ON DELETE SET NULL;
            END IF;
        END $$
    """)
    op.execute("CREATE INDEX IF NOT EXISTS orders_customer_idx ON orders (customer_id)")

    # A refund that needs a human is a row, not a sentence in a prompt.
    op.execute("""
        CREATE TABLE IF NOT EXISTS refund_approvals (
            approval_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id      text NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
            amount_inr    numeric(10,2) NOT NULL,
            reason        text,
            state         text NOT NULL DEFAULT 'pending',   -- pending | approved | rejected | expired
            requested_by  text,
            decided_by    text,
            decided_at    timestamptz,
            note          text,
            created_at    timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT refund_approvals_state_chk
                CHECK (state IN ('pending', 'approved', 'rejected', 'expired')),
            CONSTRAINT refund_approvals_amount_chk CHECK (amount_inr > 0)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS refund_approvals_order_idx ON refund_approvals (order_id, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS refund_approvals_state_idx ON refund_approvals (state) WHERE state = 'pending'")

    # One payout per idempotency key, enforced by the database and not by the model.
    op.execute("ALTER TABLE refund_actions ADD COLUMN IF NOT EXISTS refund_id uuid")
    op.execute("ALTER TABLE refund_actions ADD COLUMN IF NOT EXISTS idempotency_key text")
    op.execute("ALTER TABLE refund_actions ADD COLUMN IF NOT EXISTS approval_id uuid REFERENCES refund_approvals(approval_id)")
    op.execute("ALTER TABLE refund_actions ADD COLUMN IF NOT EXISTS executed_by text")
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS refund_actions_idem_uniq
            ON refund_actions (idempotency_key) WHERE idempotency_key IS NOT NULL
    """)
    op.execute("CREATE INDEX IF NOT EXISTS refund_actions_order_idx ON refund_actions (order_id, created_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS refund_actions_order_idx")
    op.execute("DROP INDEX IF EXISTS refund_actions_idem_uniq")
    op.execute("ALTER TABLE refund_actions DROP COLUMN IF EXISTS executed_by")
    op.execute("ALTER TABLE refund_actions DROP COLUMN IF EXISTS approval_id")
    op.execute("ALTER TABLE refund_actions DROP COLUMN IF EXISTS idempotency_key")
    op.execute("ALTER TABLE refund_actions DROP COLUMN IF EXISTS refund_id")
    op.execute("DROP TABLE IF EXISTS refund_approvals")
    op.execute("DROP INDEX IF EXISTS orders_customer_idx")
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_customer_fk")
    op.execute("ALTER TABLE orders DROP COLUMN IF EXISTS customer_id")
    op.execute("DROP TABLE IF EXISTS customers")
