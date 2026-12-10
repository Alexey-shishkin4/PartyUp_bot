"""Store bounded proposal history for the lobby rate limit."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "party_offer_activity",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("submitted_at", ARRAY(sa.DateTime()), nullable=False),
    )


def downgrade():
    op.drop_table("party_offer_activity")
