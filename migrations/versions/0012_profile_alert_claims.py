"""Store a temporary delivery claim for discovery alerts."""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("profile_alert_claimed_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("users", "profile_alert_claimed_at")
