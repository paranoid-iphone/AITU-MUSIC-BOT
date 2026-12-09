"""Extend existing events with concert selection and private history photos."""

import sqlalchemy as sa
from alembic import op

revision = "0008_webapp_concerts"
down_revision = "0007_webapp_member"
branch_labels = None
depends_on = None

COLUMNS = {
    "events": {
        "concert_stage": sa.String(20), "concert_start": sa.Time(), "concert_limits": sa.JSON(),
        "dress_start": sa.DateTime(), "dress_end": sa.DateTime(), "draft_order": sa.JSON(), "published_order": sa.JSON(),
    },
    "event_applications": {"video_url": sa.String(2048), "decision": sa.String(20), "decision_comment": sa.String(500)},
}


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, additions in COLUMNS.items():
        names = {column["name"] for column in inspector.get_columns(table)}
        for name, kind in additions.items():
            if name not in names:
                op.add_column(table, sa.Column(name, kind, nullable=True))
    if any(row["name"] == "uq_event_band_application" for row in inspector.get_unique_constraints("event_applications")):
        with op.batch_alter_table("event_applications") as batch:
            batch.drop_constraint("uq_event_band_application", type_="unique")
    if "history_photos" not in inspector.get_table_names():
        op.create_table(
            "history_photos",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("history_id", sa.Integer(), sa.ForeignKey("personal_event_history.id", ondelete="CASCADE"), nullable=False),
            sa.Column("content", sa.LargeBinary(), nullable=False),
        )
        op.create_index("ix_history_photos_history_id", "history_photos", ["history_id"])


def downgrade():
    with op.batch_alter_table("event_applications") as batch:
        batch.create_unique_constraint("uq_event_band_application", ["event_id", "band_id"])
    op.drop_table("history_photos")
    for table, additions in COLUMNS.items():
        for name in additions:
            op.drop_column(table, name)
