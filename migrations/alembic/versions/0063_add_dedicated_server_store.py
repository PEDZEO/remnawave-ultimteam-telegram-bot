"""Store exclusive dedicated host inventory and paid leases."""

import sqlalchemy as sa
from alembic import op


revision = '0063'
down_revision = '0062'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'dedicated_servers',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('squad_uuid', sa.String(36), nullable=False, unique=True),
        sa.Column('host_ids', sa.JSON(), nullable=False),
        sa.Column('host_names', sa.JSON(), nullable=False),
        sa.Column('price_kopeks', sa.Integer(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_server_price'),
    )
    op.create_table(
        'dedicated_server_leases',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'server_id', sa.Integer(), sa.ForeignKey('dedicated_servers.id', ondelete='RESTRICT'), nullable=False
        ),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('request_key', sa.String(36), nullable=False),
        sa.Column('panel_user', sa.String(255), nullable=False),
        sa.Column('price_kopeks', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('refund_required', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('provision_by', sa.DateTime(timezone=True), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'revoking', 'refunded', 'expired')",
            name='ck_dedicated_lease_status',
        ),
        sa.CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_lease_price'),
        sa.UniqueConstraint('user_id', 'request_key', name='uq_dedicated_lease_request'),
    )
    occupied = sa.text("status IN ('pending', 'active', 'revoking')")
    for column in ('server_id', 'user_id', 'panel_user'):
        op.create_index(
            f'uq_dedicated_lease_{column.removesuffix("_id")}',
            'dedicated_server_leases',
            [column],
            unique=True,
            postgresql_where=occupied,
            sqlite_where=occupied,
        )
    op.create_index('ix_dedicated_lease_pending_action', 'dedicated_server_leases', ['status', 'next_attempt_at'])
    op.create_index('ix_dedicated_lease_external_user', 'dedicated_server_leases', ['panel_user', 'status'])
    op.create_table(
        'dedicated_server_renewals',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'lease_id', sa.Integer(), sa.ForeignKey('dedicated_server_leases.id', ondelete='RESTRICT'), nullable=False
        ),
        sa.Column('request_key', sa.String(36), nullable=False),
        sa.Column('price_kopeks', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_renewal_price'),
        sa.UniqueConstraint('lease_id', 'request_key', name='uq_dedicated_renewal_request'),
    )


def downgrade() -> None:
    op.drop_table('dedicated_server_renewals')
    op.drop_table('dedicated_server_leases')
    op.drop_table('dedicated_servers')
