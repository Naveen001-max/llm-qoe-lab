"""Persist physical-LAN iPerf3 batches idempotently."""
from alembic import op
import sqlalchemy as sa

revision = "20261230_phys_iperf3"
down_revision = "20261209090000_retry_sessions"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table(
        "physical_lan_iperf3_batches",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("session_id", sa.String(length=40), sa.ForeignKey("participant_experiment_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("experiment_id", sa.String(length=40), sa.ForeignKey("experiments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", sa.String(length=40), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assignment_id", sa.String(length=40), sa.ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("batch_id", sa.String(length=80), nullable=False),
        sa.Column("phase", sa.String(length=40), nullable=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint("session_id", "batch_id", name="uq_physical_lan_iperf3_session_batch"),
    )
    op.create_index("ix_physical_lan_iperf3_experiment_time", "physical_lan_iperf3_batches", ["experiment_id", "measured_at"])
    op.create_index("ix_physical_lan_iperf3_participant_time", "physical_lan_iperf3_batches", ["participant_id", "measured_at"])

def downgrade():
    op.drop_index("ix_physical_lan_iperf3_participant_time", table_name="physical_lan_iperf3_batches")
    op.drop_index("ix_physical_lan_iperf3_experiment_time", table_name="physical_lan_iperf3_batches")
    op.drop_table("physical_lan_iperf3_batches")
