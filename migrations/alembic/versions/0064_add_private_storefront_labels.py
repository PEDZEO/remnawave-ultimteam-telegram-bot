"""Add optional customer-facing names to private server listings."""

import sqlalchemy as sa
from alembic import op


revision = '0064'
down_revision = '0063'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('dedicated_servers', sa.Column('display_name_override', sa.String(120), nullable=True))
    op.add_column('dedicated_servers', sa.Column('host_aliases', sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column('dedicated_servers', 'host_aliases')
    op.drop_column('dedicated_servers', 'display_name_override')
