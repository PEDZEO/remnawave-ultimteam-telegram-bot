from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)

from app.database.models import AwareDateTime, Base


OCCUPIED = ('pending', 'active', 'revoking')
OCCUPIED_SQL = text("status IN ('pending', 'active', 'revoking')")


class DedicatedServer(Base):
    __tablename__ = 'dedicated_servers'
    __table_args__ = (CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_server_price'),)

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    squad_uuid = Column(String(36), nullable=False, unique=True)
    host_ids = Column(JSON, nullable=False, default=list)
    host_names = Column(JSON, nullable=False, default=list)
    display_name_override = Column(String(120), nullable=True)
    host_aliases = Column(JSON(none_as_null=True), nullable=True)
    price_kopeks = Column(Integer, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)

    def storefront_name(self, group_name: str | None) -> str:
        return self.display_name_override or (group_name if group_name and group_name.strip() else self.name)

    def storefront_host_names(self) -> list[str]:
        if not self.host_aliases:
            return self.host_names
        return [
            self.host_aliases.get(host_id, name) for host_id, name in zip(self.host_ids, self.host_names, strict=True)
        ]


class DedicatedServerLease(Base):
    __tablename__ = 'dedicated_server_leases'
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'active', 'revoking', 'refunded', 'expired')",
            name='ck_dedicated_lease_status',
        ),
        CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_lease_price'),
        UniqueConstraint('user_id', 'request_key', name='uq_dedicated_lease_request'),
        Index(
            'uq_dedicated_lease_server',
            'server_id',
            unique=True,
            postgresql_where=OCCUPIED_SQL,
            sqlite_where=OCCUPIED_SQL,
        ),
        Index(
            'uq_dedicated_lease_user', 'user_id', unique=True, postgresql_where=OCCUPIED_SQL, sqlite_where=OCCUPIED_SQL
        ),
        Index(
            'uq_dedicated_lease_panel_user',
            'panel_user',
            unique=True,
            postgresql_where=OCCUPIED_SQL,
            sqlite_where=OCCUPIED_SQL,
        ),
        Index('ix_dedicated_lease_pending_action', 'status', 'next_attempt_at'),
        Index('ix_dedicated_lease_external_user', 'panel_user', 'status'),
    )

    id = Column(Integer, primary_key=True)
    server_id = Column(Integer, ForeignKey('dedicated_servers.id', ondelete='RESTRICT'), nullable=False)
    # Deleting a cabinet account must not make its host available before panel revocation.
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    request_key = Column(String(36), nullable=False)
    panel_user = Column(String(255), nullable=False)
    price_kopeks = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    refund_required = Column(Boolean, nullable=False, default=False)
    created_at = Column(AwareDateTime(), server_default=func.now(), nullable=False)
    provision_by = Column(AwareDateTime(), nullable=False)
    next_attempt_at = Column(AwareDateTime(), nullable=False)
    expires_at = Column(AwareDateTime(), nullable=True)


class DedicatedServerRenewal(Base):
    __tablename__ = 'dedicated_server_renewals'
    __table_args__ = (
        CheckConstraint('price_kopeks BETWEEN 1 AND 100000000', name='ck_dedicated_renewal_price'),
        UniqueConstraint('lease_id', 'request_key', name='uq_dedicated_renewal_request'),
    )

    id = Column(Integer, primary_key=True)
    lease_id = Column(Integer, ForeignKey('dedicated_server_leases.id', ondelete='RESTRICT'), nullable=False)
    request_key = Column(String(36), nullable=False)
    price_kopeks = Column(Integer, nullable=False)
    expires_at = Column(AwareDateTime(), nullable=False)
