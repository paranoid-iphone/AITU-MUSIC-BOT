"""Store closure receipts and quota metadata for rehearsal fragments."""

import sqlalchemy as sa
from alembic import op

revision = "0007_room_closure"
down_revision = "0006_rehearsal_reminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("bookings")}
    indexes = {index["name"] for index in inspector.get_indexes("bookings")}
    for column in (
        sa.Column("quota_start_time", sa.Time(), nullable=True),
        sa.Column("split_from_id", sa.Integer(), nullable=True),
        sa.Column("closure_preview_token", sa.String(160), nullable=True),
    ):
        if column.name not in columns:
            op.add_column("bookings", column)
    if "ix_bookings_closure_preview_token" not in indexes:
        op.create_index("ix_bookings_closure_preview_token", "bookings", ["closure_preview_token"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_bookings_closure_preview_token", table_name="bookings")
    op.drop_column("bookings", "closure_preview_token")
    op.drop_column("bookings", "split_from_id")
    op.drop_column("bookings", "quota_start_time")
