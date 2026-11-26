"""Track LLM attempts and tokens per run and model."""

import sqlalchemy as sa
from alembic import op

revision = "0005_llm_usage"
down_revision = "0004_youtube"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_usage",
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("model", sa.String(80), primary_key=True),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("llm_usage")
