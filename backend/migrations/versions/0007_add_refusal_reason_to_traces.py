"""Add refusal_reason to traces (guardrail / no_documents / model_abstained).

Revision ID: 0007_add_refusal_reason
Revises: 0006_create_traces_spans_feedback
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_add_refusal_reason"
down_revision: Union[str, None] = "0006_create_traces_spans_feedback"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("traces", sa.Column("refusal_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("traces", "refusal_reason")
