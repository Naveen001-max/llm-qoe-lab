"""Add idempotent participant network sample identifiers."""
from alembic import op
import sqlalchemy as sa

revision = "20270101_sample_idempotency"
down_revision = "20261230_phys_iperf3"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column(
        "participant_network_samples",
        sa.Column("agent_sample_id", sa.String(length=80), nullable=True),
    )
    op.create_unique_constraint(
        "uq_participant_network_sample_agent_id",
        "participant_network_samples",
        ["session_id", "agent_sample_id"],
    )

def downgrade():
    op.drop_constraint(
        "uq_participant_network_sample_agent_id",
        "participant_network_samples",
        type_="unique",
    )
    op.drop_column("participant_network_samples", "agent_sample_id")
