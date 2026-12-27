"""add dsar_handoff_deliveries table

Revision ID: 0002_dsar_handoff_deliveries
Revises: 0001_initial_schema
Create Date: 2026-12-27 22:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_dsar_handoff_deliveries"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dsar_handoff_deliveries",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("delivery_id", sa.String(length=128), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column("dsar_id", sa.String(length=32), nullable=False),
        sa.Column("subject_id_hash", sa.String(length=128), nullable=False),
        sa.Column("jurisdiction", sa.String(length=16), nullable=False),
        sa.Column("request_type", sa.String(length=32), nullable=False),
        sa.Column("initiator_id", sa.String(length=120), nullable=False),
        sa.Column("sla_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("identity_verified", sa.Boolean(), nullable=False),
        sa.Column("legal_hold", sa.Boolean(), nullable=False),
        sa.Column("target_datastores_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("action_taken", sa.String(length=64), nullable=False),
        sa.Column("proposal_id", sa.String(length=36), nullable=True),
        sa.Column("approver_id", sa.String(length=120), nullable=True),
        sa.Column("approver_role", sa.String(length=64), nullable=True),
        sa.Column("approval_ticket_id", sa.String(length=64), nullable=True),
        sa.Column("audit_event_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_dsar_handoff_deliveries_delivery_id",
        "dsar_handoff_deliveries",
        ["delivery_id"],
        unique=True,
    )
    op.create_index(
        "ix_dsar_handoff_deliveries_correlation_id",
        "dsar_handoff_deliveries",
        ["correlation_id"],
        unique=False,
    )
    op.create_index(
        "ix_dsar_handoff_deliveries_dsar_id",
        "dsar_handoff_deliveries",
        ["dsar_id"],
        unique=False,
    )
    op.create_index(
        "ix_dsar_handoff_deliveries_request_type",
        "dsar_handoff_deliveries",
        ["request_type"],
        unique=False,
    )
    op.create_index(
        "ix_dsar_handoff_deliveries_status",
        "dsar_handoff_deliveries",
        ["status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_dsar_handoff_deliveries_status", table_name="dsar_handoff_deliveries")
    op.drop_index("ix_dsar_handoff_deliveries_request_type", table_name="dsar_handoff_deliveries")
    op.drop_index("ix_dsar_handoff_deliveries_dsar_id", table_name="dsar_handoff_deliveries")
    op.drop_index(
        "ix_dsar_handoff_deliveries_correlation_id", table_name="dsar_handoff_deliveries"
    )
    op.drop_index("ix_dsar_handoff_deliveries_delivery_id", table_name="dsar_handoff_deliveries")
    op.drop_table("dsar_handoff_deliveries")
