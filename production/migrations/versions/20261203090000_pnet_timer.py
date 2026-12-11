"""Add 10-minute participant sessions and Windows network samples."""

from alembic import op
import sqlalchemy as sa

revision = "20261203090000_pnet_timer"
down_revision = "20261130220000_response_qoe"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "participant_experiment_sessions",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("experiment_id", sa.String(length=40), sa.ForeignKey("experiments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", sa.String(length=40), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="active"),
        sa.Column("active_assignment_id", sa.String(length=40), sa.ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("active_trace_id", sa.String(length=40), sa.ForeignKey("traces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("active_request_id", sa.String(length=40), nullable=True),
        sa.Column("pairing_code_hash", sa.String(length=64), nullable=True),
        sa.Column("pairing_code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("agent_paired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("agent_last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("experiment_id", "participant_id", name="uq_participant_experiment_session"),
    )
    op.create_index("ix_participant_experiment_sessions_experiment_id", "participant_experiment_sessions", ["experiment_id"])
    op.create_index("ix_participant_experiment_sessions_participant_id", "participant_experiment_sessions", ["participant_id"])
    op.create_index("ix_participant_experiment_sessions_expires_at", "participant_experiment_sessions", ["expires_at"])
    op.create_index("ix_participant_experiment_sessions_status", "participant_experiment_sessions", ["status"])
    op.create_index("ix_participant_experiment_sessions_participant_status", "participant_experiment_sessions", ["participant_id", "status"])

    op.create_table(
        "participant_network_samples",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("session_id", sa.String(length=40), sa.ForeignKey("participant_experiment_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("experiment_id", sa.String(length=40), sa.ForeignKey("experiments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", sa.String(length=40), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assignment_id", sa.String(length=40), sa.ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trace_id", sa.String(length=40), sa.ForeignKey("traces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("request_id", sa.String(length=40), nullable=True),
        sa.Column("source", sa.String(length=48), nullable=False, server_default="windows_participant_agent"),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_participant_network_samples_session_id", "participant_network_samples", ["session_id"])
    op.create_index("ix_participant_network_samples_experiment_id", "participant_network_samples", ["experiment_id"])
    op.create_index("ix_participant_network_samples_participant_id", "participant_network_samples", ["participant_id"])
    op.create_index("ix_participant_network_samples_assignment_id", "participant_network_samples", ["assignment_id"])
    op.create_index("ix_participant_network_samples_trace_id", "participant_network_samples", ["trace_id"])
    op.create_index("ix_participant_network_samples_request_id", "participant_network_samples", ["request_id"])
    op.create_index("ix_participant_network_samples_sampled_at", "participant_network_samples", ["sampled_at"])
    op.create_index("ix_participant_network_samples_experiment_time", "participant_network_samples", ["experiment_id", "sampled_at"])
    op.create_index("ix_participant_network_samples_participant_time", "participant_network_samples", ["participant_id", "sampled_at"])


def downgrade():
    op.drop_table("participant_network_samples")
    op.drop_table("participant_experiment_sessions")
