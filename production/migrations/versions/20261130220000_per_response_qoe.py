"""Add mandatory per-response QoE score fields to chat requests."""
from alembic import op
import sqlalchemy as sa

revision = "20261130220000_response_qoe"
down_revision = "20261130140000_merge_heads"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("chat_requests", sa.Column("qoe_required", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("chat_requests", sa.Column("qoe_score", sa.Integer(), nullable=True))
    op.add_column("chat_requests", sa.Column("qoe_submitted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_chat_requests_qoe_pending", "chat_requests", ["trace_id", "qoe_required", "status"])

def downgrade():
    op.drop_index("ix_chat_requests_qoe_pending", table_name="chat_requests")
    op.drop_column("chat_requests", "qoe_submitted_at")
    op.drop_column("chat_requests", "qoe_score")
    op.drop_column("chat_requests", "qoe_required")
