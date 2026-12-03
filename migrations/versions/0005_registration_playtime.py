"""Store reported playtime and include Mini App achievements in the schema."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_games", sa.Column("reported_hours", sa.Integer()))
    op.add_column("user_games", sa.Column("playtime_level", sa.String(6)))
    op.execute("""
        CREATE TABLE IF NOT EXISTS user_achievements (
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            code VARCHAR(32),
            unlocked_at TIMESTAMP NOT NULL,
            PRIMARY KEY (user_id, code)
        )
    """)


def downgrade():
    op.drop_table("user_achievements")
    op.drop_column("user_games", "playtime_level")
    op.drop_column("user_games", "reported_hours")
