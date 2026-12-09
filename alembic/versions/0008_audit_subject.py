"""The person an audit entry is about (the one approved, given a role, removed from a band...).

The Mini App's journal links that person and filters by them. A plain integer with an index, no foreign key: SQLite
cannot add a constrained column without rebuilding the table, and the journal only reads it.

Revision ID: 0008_audit_subject
Revises: 0007_mini_app_club
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_audit_subject"
down_revision = "0007_mini_app_club"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("audit_logs")}
    if "subject_user_id" not in columns:
        op.add_column("audit_logs", sa.Column("subject_user_id", sa.Integer(), nullable=True))
        op.create_index("ix_audit_logs_subject_user_id", "audit_logs", ["subject_user_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_subject_user_id", table_name="audit_logs")
    op.drop_column("audit_logs", "subject_user_id")
