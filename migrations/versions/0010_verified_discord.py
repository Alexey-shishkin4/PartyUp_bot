"""Store verified Discord accounts and contact preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("discord_id", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("discord_username", sa.String(32), nullable=True))
    op.add_column("users", sa.Column("share_discord", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_unique_constraint("uq_users_discord_id", "users", ["discord_id"])
    op.drop_column("party_members", "discord")
    op.drop_column("party_offers", "discord")
    op.execute("DELETE FROM fsm_records WHERE state = 'PartyForm:discord'")


def downgrade():
    op.add_column("party_offers", sa.Column("discord", sa.String(32), nullable=True))
    op.add_column("party_members", sa.Column("discord", sa.String(32), nullable=True))
    op.drop_constraint("uq_users_discord_id", "users", type_="unique")
    op.drop_column("users", "share_discord")
    op.drop_column("users", "discord_username")
    op.drop_column("users", "discord_id")
