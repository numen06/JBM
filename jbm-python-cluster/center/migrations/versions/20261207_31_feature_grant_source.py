"""Record the origin of self-service feature activation."""

from alembic import op
import sqlalchemy as sa


revision = "20261207_31"
down_revision = "20261105_30"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("base_tenant_feature")
    if not any(column["name"] == "grant_source" for column in columns):
        op.add_column("base_tenant_feature", sa.Column("grant_source", sa.String(32)))


def downgrade():
    op.drop_column("base_tenant_feature", "grant_source")
