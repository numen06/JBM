"""Allow invitations to a mobile number before the recipient registers."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_34"
down_revision = "20261209_33"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "base_organization_invite",
        sa.Column("invitee_mobile_digest", sa.String(64), nullable=True),
    )


def downgrade():
    op.drop_column("base_organization_invite", "invitee_mobile_digest")
