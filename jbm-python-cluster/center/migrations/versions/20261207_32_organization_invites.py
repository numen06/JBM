"""Store single-use invitations addressed to an existing JBM account."""

from alembic import op
import sqlalchemy as sa


revision = "20261207_32"
down_revision = "20261207_31"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "base_organization_invite",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.BigInteger, nullable=False),
        sa.Column("app_id", sa.BigInteger, nullable=False),
        sa.Column("invitee_id", sa.BigInteger, nullable=False),
        sa.Column("issuer_id", sa.BigInteger, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("accepted_at", sa.DateTime),
    )


def downgrade():
    op.drop_table("base_organization_invite")
