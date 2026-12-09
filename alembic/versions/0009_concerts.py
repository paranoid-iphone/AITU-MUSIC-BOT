"""Concerts of the Mini App: selection by video, the running order, the dress rehearsal and photos in the history.

- `events`: start time, dress rehearsal (day, from, to), `stage`, numbers per person by instrument (`limits`), the
  running order and the order people were last told about.
- `event_applications`: a number now has a video, a selection status and a comment, and keeps the name of its band
  once the band is deleted (`band_title`; numbers of past concerts stay in people's history). A band may submit several numbers
  and a person may submit a solo one, so `band_id` is nullable and the one-application-per-band constraint goes.
  Existing applications count as passed when their event is closed and as submitted while it is open.
- `history_photos`: photos a person keeps with their performance history.

`event_applications` is rebuilt in batch mode on SQLite (nothing references it from itself, unlike `users`).

Revision ID: 0009_concerts
Revises: 0008_audit_subject
"""

import sqlalchemy as sa
from alembic import op

revision = "0009_concerts"
down_revision = "0008_audit_subject"
branch_labels = None
depends_on = None

EVENT_COLUMNS = (
    ("start_time", lambda: sa.Column("start_time", sa.Time(), nullable=True)),
    ("dress_date", lambda: sa.Column("dress_date", sa.Date(), nullable=True)),
    ("dress_from", lambda: sa.Column("dress_from", sa.Time(), nullable=True)),
    ("dress_to", lambda: sa.Column("dress_to", sa.Time(), nullable=True)),
    ("stage", lambda: sa.Column("stage", sa.String(length=20), nullable=False, server_default="applications")),
    ("limits", lambda: sa.Column("limits", sa.JSON(), nullable=True)),
    ("running_order", lambda: sa.Column("running_order", sa.JSON(), nullable=True)),
    ("announced_order", lambda: sa.Column("announced_order", sa.JSON(), nullable=True)),
)
APPLICATION_COLUMNS = (
    ("video", lambda: sa.Column("video", sa.String(length=500), nullable=True)),
    ("status", lambda: sa.Column("status", sa.String(length=20), nullable=False, server_default="submitted")),
    ("comment", lambda: sa.Column("comment", sa.String(length=300), nullable=True)),
    ("band_title", lambda: sa.Column("band_title", sa.String(length=150), nullable=True)),
)
UNIQUE = "uq_event_band_application"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {column["name"] for column in inspector.get_columns("events")}
    for name, column in EVENT_COLUMNS:
        if name not in existing:
            op.add_column("events", column())

    existing = {column["name"] for column in inspector.get_columns("event_applications")}
    uniques = {constraint["name"] for constraint in inspector.get_unique_constraints("event_applications")}
    with op.batch_alter_table("event_applications") as batch:
        for name, column in APPLICATION_COLUMNS:
            if name not in existing:
                batch.add_column(column())
        batch.alter_column("band_id", existing_type=sa.Integer(), nullable=True)
        if UNIQUE in uniques:
            batch.drop_constraint(UNIQUE, type_="unique")

    events = sa.table("events", sa.column("id", sa.Integer), sa.column("status", sa.String), sa.column("stage", sa.String))
    applications = sa.table("event_applications", sa.column("event_id", sa.Integer), sa.column("status", sa.String))
    closed = sa.select(events.c.id).where(events.c.status == "closed")
    bind.execute(applications.update().where(applications.c.event_id.in_(closed)).values(status="passed"))
    bind.execute(events.update().where(events.c.status == "closed").values(stage="published"))

    if "history_photos" not in set(inspector.get_table_names()):
        op.create_table(
            "history_photos",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("token", sa.String(length=40), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("application_id", sa.Integer(), nullable=True),
            sa.Column("record_id", sa.Integer(), nullable=True),
            sa.Column("content_type", sa.String(length=30), nullable=False),
            sa.Column("data", sa.LargeBinary(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["application_id"], ["event_applications.id"]),
            sa.ForeignKeyConstraint(["record_id"], ["personal_event_history.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("token"),
        )
        op.create_index(op.f("ix_history_photos_user_id"), "history_photos", ["user_id"], unique=False)


def downgrade() -> None:
    """Solo numbers are deleted; the one-application-per-band constraint is not restored (bands may have several)."""
    op.drop_index(op.f("ix_history_photos_user_id"), table_name="history_photos")
    op.drop_table("history_photos")
    op.execute("DELETE FROM event_application_members WHERE application_id IN (SELECT id FROM event_applications WHERE band_id IS NULL)")
    op.execute("DELETE FROM event_applications WHERE band_id IS NULL")
    with op.batch_alter_table("event_applications") as batch:
        batch.alter_column("band_id", existing_type=sa.Integer(), nullable=False)
        for name, _ in reversed(APPLICATION_COLUMNS):
            batch.drop_column(name)
    for name, _ in reversed(EVENT_COLUMNS):
        op.drop_column("events", name)
