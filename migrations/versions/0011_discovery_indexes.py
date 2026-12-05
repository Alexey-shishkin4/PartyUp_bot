"""Index reaction windows and both sides of mutual matches."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_events_actor_created_at", "events", ["actor_id", "created_at"])
    op.drop_index("ix_events_actor_id", table_name="events")
    op.create_index("ix_matches_high_id", "matches", ["high_id"])


def downgrade():
    op.drop_index("ix_matches_high_id", table_name="matches")
    op.create_index("ix_events_actor_id", "events", ["actor_id"])
    op.drop_index("ix_events_actor_created_at", table_name="events")
