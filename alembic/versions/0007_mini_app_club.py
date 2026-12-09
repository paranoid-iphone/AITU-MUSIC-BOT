"""The Mini App of the approved club mockup: registration in the app, notices on the schedule, chosen reminder times.

- `users`: `band_notifications_enabled`, `reminder_offsets`, and the registration sent from the Mini App
  (`applied_at`, the band to join or create on approval: `pending_band_*`).
- `app_notices`: copies of important bot messages shown in the app until dismissed.
- `reminder_sends`: which reminder (evening / N minutes before) went to whom, one row per booking, person and moment.

Plain ADD COLUMN, no batch mode (see 0006: SQLite cannot rebuild `users`).

Revision ID: 0007_mini_app_club
Revises: 0006_rehearsal_reminders
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_mini_app_club"
down_revision = "0006_rehearsal_reminders"
branch_labels = None
depends_on = None

USER_COLUMNS = (
    ("band_notifications_enabled", lambda: sa.Column("band_notifications_enabled", sa.Boolean(), nullable=False, server_default=sa.true())),
    ("reminder_offsets", lambda: sa.Column("reminder_offsets", sa.String(length=60), nullable=False, server_default="evening,120")),
    ("applied_at", lambda: sa.Column("applied_at", sa.DateTime(), nullable=True)),
    ("pending_band_action", lambda: sa.Column("pending_band_action", sa.String(length=10), nullable=True)),
    ("pending_band_id", lambda: sa.Column("pending_band_id", sa.Integer(), nullable=True)),
    ("pending_band_name", lambda: sa.Column("pending_band_name", sa.String(length=150), nullable=True)),
    ("pending_band_role", lambda: sa.Column("pending_band_role", sa.String(length=80), nullable=True)),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns("users")}
    for name, column in USER_COLUMNS:
        if name not in existing:
            op.add_column("users", column())
    tables = set(inspector.get_table_names())  # a database adopted from create_all may have them already
    if "app_notices" not in tables:
        _create_notices()
    if "reminder_sends" not in tables:
        _create_reminder_sends()


def _create_notices() -> None:
    op.create_table(
        "app_notices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("text", sa.String(length=1000), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("dismissed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_app_notices_user_id"), "app_notices", ["user_id"], unique=False)


def _create_reminder_sends() -> None:
    op.create_table(
        "reminder_sends",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("booking_id", "user_id", "kind", name="uq_reminder_send"),
    )
    op.create_index(op.f("ix_reminder_sends_booking_id"), "reminder_sends", ["booking_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_reminder_sends_booking_id"), table_name="reminder_sends")
    op.drop_table("reminder_sends")
    op.drop_index(op.f("ix_app_notices_user_id"), table_name="app_notices")
    op.drop_table("app_notices")
    for name, _ in reversed(USER_COLUMNS):
        op.drop_column("users", name)
