"""Index reverse block lookups."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_blocks_target_actor", "blocks", ["target_id", "actor_id"])


def downgrade():
    op.drop_index("ix_blocks_target_actor", table_name="blocks")
