"""Store accounts and balance top-ups for the Antarctic mini app."""

import sqlalchemy as sa
from alembic import op


revision = '0062'
down_revision = '0061'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'antarctic_accounts',
        sa.Column('owner', sa.String(64), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True),
    )
    op.create_table(
        'antarctic_topups',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('owner', sa.String(64), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('amount_kopeks', sa.Integer(), nullable=False),
        sa.Column('amount', sa.String(24), nullable=False),
        sa.Column('operation_id', sa.String(36), unique=True),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_antarctic_topups_owner_created', 'antarctic_topups', ['owner', 'created_at'])


def downgrade() -> None:
    op.drop_table('antarctic_topups')
    op.drop_table('antarctic_accounts')
