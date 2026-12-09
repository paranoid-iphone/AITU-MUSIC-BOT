"""Persist Mini App registration and notification preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0007_webapp_member"
down_revision = "0006_rehearsal_reminders"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {table: {col["name"] for col in inspector.get_columns(table)} for table in ("users", "bookings")}
    if "registration_band" not in columns["users"]:
        op.add_column("users", sa.Column("registration_band", sa.JSON(), nullable=True))
    if "tour_pending" not in columns["users"]:
        op.add_column("users", sa.Column("tour_pending", sa.Boolean(), server_default=sa.false(), nullable=False))
    if "band_notifications_enabled" not in columns["users"]:
        op.add_column("users", sa.Column("band_notifications_enabled", sa.Boolean(), server_default=sa.true(), nullable=False))
    if "reminder_minutes" not in columns["users"]:
        op.add_column("users", sa.Column("reminder_minutes", sa.JSON(), nullable=True))
    if "reminder_deliveries" not in columns["bookings"]:
        op.add_column("bookings", sa.Column("reminder_deliveries", sa.JSON(), nullable=True))

def downgrade():
    op.drop_column("bookings", "reminder_deliveries")
    for name in ("reminder_minutes", "band_notifications_enabled", "tour_pending", "registration_band"):
        op.drop_column("users", name)
