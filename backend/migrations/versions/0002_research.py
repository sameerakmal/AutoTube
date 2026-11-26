"""Store research run metadata and durable model request counts."""

import sqlalchemy as sa
from alembic import op

revision = "0002_research"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("research_mode", sa.String(16)))
    op.add_column("workflow_runs", sa.Column("research_input", sa.JSON()))
    op.add_column("workflow_runs", sa.Column("selected_topic", sa.String(400)))
    op.add_column("workflow_runs", sa.Column("research_error", sa.JSON(none_as_null=True)))
    op.add_column("workflow_runs", sa.Column("model_requests", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "daily_model_usage",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.CheckConstraint("requests >= 1", name="ck_daily_model_usage_requests"),
    )


def downgrade() -> None:
    op.drop_table("daily_model_usage")
    op.drop_column("workflow_runs", "model_requests")
    op.drop_column("workflow_runs", "research_error")
    op.drop_column("workflow_runs", "selected_topic")
    op.drop_column("workflow_runs", "research_input")
    op.drop_column("workflow_runs", "research_mode")
