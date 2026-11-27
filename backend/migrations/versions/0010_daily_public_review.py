"""Persist dashboard-owned public drafts and their bounded correction."""

import sqlalchemy as sa
from alembic import op

revision = "0010_daily_public_review"
down_revision = "0009_autonomous_publishing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("automation_runs", sa.Column("dashboard_public", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("automation_runs", sa.Column("correction", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("automation_runs", "correction")
    op.drop_column("automation_runs", "dashboard_public")
