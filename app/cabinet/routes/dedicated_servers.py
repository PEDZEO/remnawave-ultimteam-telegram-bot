import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.dedicated_servers import OCCUPIED, DedicatedServer, DedicatedServerLease
from app.database.models import ServerSquad, User
from app.external.remnawave_api import RemnaWaveAPIError
from app.services.dedicated_server_notifications import send_private_server_notice
from app.services.dedicated_server_service import (
    PrivateServerError,
    active_paid_subscription_end,
    prepare_stock,
    renew,
    reserve,
    run_worker,
    selectable_hosts,
    validate_stock,
)
from app.services.remnawave_service import RemnaWaveService

from ..dependencies import get_cabinet_db, get_current_cabinet_user, require_permission


@asynccontextmanager
async def _lifespan(_app):
    task = asyncio.create_task(run_worker(), name='dedicated-servers') if settings.DEDICATED_SERVERS_ENABLED else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


router = APIRouter(prefix='/dedicated-servers', tags=['Cabinet Dedicated Servers'], lifespan=_lifespan)
admin_router = APIRouter(prefix='/admin/dedicated-servers', tags=['Cabinet Admin Dedicated Servers'])
can_read = require_permission('servers:read')
can_edit = require_permission('servers:edit')
Price = Annotated[int, Field(gt=0, le=100_000_000, strict=True)]
StorefrontLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LeaseStatus = Literal['pending', 'active', 'revoking', 'refunded', 'expired']


class StockInput(BaseModel):
    id: Annotated[int | None, Field(gt=0)] = None
    host_ids: Annotated[list[UUID], Field(max_length=32)] = Field(default_factory=list)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)] | None = None
    display_name_override: StorefrontLabel | None = None
    price_kopeks: Price
    enabled: bool = True


class StockInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    price_kopeks: int
    host_names: list[str]


class AdminStockInfo(StockInfo):
    squad_uuid: str
    enabled: bool
    occupied: bool
    auto_name: str
    display_name_override: str | None


class HostLabelInfo(BaseModel):
    id: str
    source_name: str
    alias: str | None


class StockLabelsInput(BaseModel):
    display_name_override: StorefrontLabel | None = None
    host_aliases: Annotated[dict[UUID, StorefrontLabel], Field(max_length=32)]


class ChargeInput(BaseModel):
    price_kopeks: Price
    request_key: UUID


class PurchaseInput(ChargeInput):
    server_id: Annotated[int, Field(gt=0, strict=True)]


class LeaseInfo(BaseModel):
    id: int
    server: StockInfo
    status: LeaseStatus
    price_kopeks: int
    expires_at: datetime | None
    renewal_price_kopeks: int | None


class StoreStatus(BaseModel):
    enabled: bool
    eligible: bool = False
    balance_kopeks: int = 0
    available: list[StockInfo] = Field(default_factory=list)
    lease: LeaseInfo | None = None


class AdminStatus(BaseModel):
    enabled: bool
    stock: list[AdminStockInfo] = Field(default_factory=list)


def _require_enabled() -> None:
    if not settings.DEDICATED_SERVERS_ENABLED:
        raise HTTPException(404, 'private_disabled')


def _customer_stock_info(server: DedicatedServer, group_name: str | None) -> StockInfo:
    return StockInfo(
        id=server.id,
        name=server.storefront_name(group_name),
        price_kopeks=server.price_kopeks,
        host_names=server.storefront_host_names(),
    )


def _admin_stock_info(server: DedicatedServer, group_name: str | None, occupied: bool) -> AdminStockInfo:
    return AdminStockInfo(
        **_customer_stock_info(server, group_name).model_dump(),
        squad_uuid=server.squad_uuid,
        enabled=server.enabled,
        occupied=occupied,
        auto_name=group_name if group_name and group_name.strip() else server.name,
        display_name_override=server.display_name_override,
    )


def _named_stock():
    return select(DedicatedServer, ServerSquad.display_name).outerjoin(
        ServerSquad, ServerSquad.squad_uuid == DedicatedServer.squad_uuid
    )


def _lease_info(lease: DedicatedServerLease, server: DedicatedServer, group_name: str | None) -> LeaseInfo:
    return LeaseInfo(
        id=lease.id,
        server=_customer_stock_info(server, group_name),
        status=lease.status,
        price_kopeks=lease.price_kopeks,
        expires_at=lease.expires_at,
        renewal_price_kopeks=server.price_kopeks if lease.status == 'active' and server.enabled else None,
    )


async def _load_lease_info(db: AsyncSession, lease: DedicatedServerLease) -> LeaseInfo:
    server, group_name = (await db.execute(_named_stock().where(DedicatedServer.id == lease.server_id))).one()
    return _lease_info(lease, server, group_name)


@router.get('', response_model=StoreStatus)
async def get_store(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    if not settings.DEDICATED_SERVERS_ENABLED:
        return StoreStatus(enabled=False)
    lease_row = (
        await db.execute(
            select(DedicatedServerLease, DedicatedServer, ServerSquad.display_name)
            .select_from(DedicatedServerLease)
            .join(DedicatedServer, DedicatedServer.id == DedicatedServerLease.server_id)
            .outerjoin(ServerSquad, ServerSquad.squad_uuid == DedicatedServer.squad_uuid)
            .where(DedicatedServerLease.user_id == user.id)
            .order_by(DedicatedServerLease.id.desc())
            .limit(1)
        )
    ).first()
    occupied = select(DedicatedServerLease.server_id).where(DedicatedServerLease.status.in_(OCCUPIED))
    available = await db.execute(
        _named_stock()
        .where(DedicatedServer.enabled.is_(True), DedicatedServer.id.not_in(occupied))
        .order_by(DedicatedServer.price_kopeks, DedicatedServer.id)
    )
    return StoreStatus(
        enabled=True,
        balance_kopeks=user.balance_kopeks or 0,
        eligible=bool(user.remnawave_uuid)
        and await active_paid_subscription_end(db, user.id, datetime.now(UTC)) is not None,
        available=[_customer_stock_info(server, group_name) for server, group_name in available],
        lease=_lease_info(*lease_row) if lease_row else None,
    )


@router.post('/purchase', response_model=LeaseInfo, status_code=202)
async def purchase(
    payload: PurchaseInput,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    try:
        lease = await reserve(db, user.id, payload.server_id, payload.price_kopeks, str(payload.request_key))
    except PrivateServerError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    return await _load_lease_info(db, lease)


@router.post('/leases/{lease_id}/renew', response_model=LeaseInfo)
async def renew_lease(
    lease_id: int,
    payload: ChargeInput,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    try:
        lease, renewed = await renew(db, user.id, lease_id, payload.price_kopeks, str(payload.request_key))
    except PrivateServerError as exc:
        raise HTTPException(exc.status, exc.code) from exc
    if renewed:
        await send_private_server_notice(lease.id, 'renewal', payload.price_kopeks)
    return await _load_lease_info(db, lease)


@admin_router.get('', response_model=AdminStatus)
async def list_stock(
    _admin: User = Depends(can_read),
    db: AsyncSession = Depends(get_cabinet_db),
):
    if not settings.DEDICATED_SERVERS_ENABLED:
        return AdminStatus(enabled=False)
    busy = set(
        await db.scalars(select(DedicatedServerLease.server_id).where(DedicatedServerLease.status.in_(OCCUPIED)))
    )
    rows = await db.execute(_named_stock().order_by(DedicatedServer.id))
    return AdminStatus(
        enabled=True,
        stock=[_admin_stock_info(server, group_name, server.id in busy) for server, group_name in rows],
    )


@admin_router.put('/stock', response_model=AdminStockInfo)
async def save_stock(
    payload: StockInput,
    _admin: User = Depends(can_edit),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    record = None
    # Serialise publish calls so two admins cannot create two panel squads for the same inbound.
    if payload.id is None and db.get_bind().dialect.name == 'postgresql':
        await db.execute(text('SELECT pg_advisory_xact_lock(1909331451739271169)'))
    if payload.id is not None:
        record = await db.scalar(select(DedicatedServer).where(DedicatedServer.id == payload.id).with_for_update())
        if record is None:
            raise HTTPException(404, 'private_unavailable')
        if payload.host_ids:
            raise HTTPException(409, 'private_stock_conflict')
    occupied = (
        record is not None
        and await db.scalar(
            select(DedicatedServerLease.id).where(
                DedicatedServerLease.server_id == record.id,
                DedicatedServerLease.status.in_(OCCUPIED),
            )
        )
        is not None
    )
    # Toggling off only removes stock from sale; it never terminates an existing lease.
    if record is None or (payload.enabled and not occupied):
        try:
            async with RemnaWaveService().get_api_client() as api:
                if record is None:
                    ids = [str(identifier) for identifier in dict.fromkeys(payload.host_ids)]
                    squad_uuid, names, default_name = await prepare_stock(db, api, ids)
                    record = DedicatedServer(squad_uuid=squad_uuid, host_ids=ids, name=default_name)
                    db.add(record)
                else:
                    validated = await validate_stock(db, api, record.squad_uuid, expected_hosts=set(record.host_ids))
                    names = [validated[host_id] for host_id in record.host_ids]
        except PrivateServerError as exc:
            raise HTTPException(exc.status, exc.code) from exc
        except (RemnaWaveAPIError, OSError, RuntimeError) as exc:
            raise HTTPException(503, 'private_panel_unavailable') from exc
    else:
        names = record.host_names
    if payload.name is not None:
        record.name = payload.name
    if 'display_name_override' in payload.model_fields_set:
        record.display_name_override = payload.display_name_override
    record.price_kopeks = payload.price_kopeks
    record.enabled = payload.enabled
    record.host_names = names
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, 'private_stock_conflict') from exc
    group_name = await db.scalar(select(ServerSquad.display_name).where(ServerSquad.squad_uuid == record.squad_uuid))
    return _admin_stock_info(record, group_name, occupied)


async def _stock_source_names(host_ids: list[str]) -> dict[str, str]:
    try:
        async with RemnaWaveService().get_api_client() as api:
            panel_hosts = await api.get_hosts()
    except (RemnaWaveAPIError, OSError, RuntimeError) as exc:
        raise HTTPException(503, 'private_panel_unavailable') from exc
    names = {host.get('uuid'): str(host.get('remark') or 'VPN')[:120] for host in panel_hosts}
    if not all(host_id in names for host_id in host_ids):
        raise HTTPException(409, 'private_missing_hosts')
    return {host_id: names[host_id] for host_id in host_ids}


@admin_router.get('/stock/{stock_id}/labels', response_model=list[HostLabelInfo])
async def get_stock_labels(
    stock_id: int,
    _admin: User = Depends(can_read),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    stock = await db.get(DedicatedServer, stock_id)
    if stock is None:
        raise HTTPException(404, 'private_unavailable')
    sources = await _stock_source_names(stock.host_ids)
    aliases = stock.host_aliases or {}
    return [
        HostLabelInfo(id=host_id, source_name=source_name, alias=aliases.get(host_id))
        for host_id, source_name in sources.items()
    ]


@admin_router.put('/stock/{stock_id}/labels', status_code=204)
async def save_stock_labels(
    stock_id: int,
    payload: StockLabelsInput,
    _admin: User = Depends(can_edit),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    stock = await db.scalar(select(DedicatedServer).where(DedicatedServer.id == stock_id).with_for_update())
    if stock is None:
        raise HTTPException(404, 'private_unavailable')
    aliases = {str(host_id): alias for host_id, alias in payload.host_aliases.items()}
    if not set(aliases).issubset(stock.host_ids):
        raise HTTPException(422, 'private_unknown_host_alias')
    if aliases and aliases != (stock.host_aliases or {}):
        # The old snapshot did not guarantee array order. Align it before the
        # first override so aliases always identify an actual host by UUID.
        sources = await _stock_source_names(stock.host_ids)
        stock.host_names = list(sources.values())
    stock.display_name_override = payload.display_name_override
    stock.host_aliases = aliases or None
    await db.commit()


@admin_router.get('/hosts', response_model=list[dict[str, str]])
async def list_hosts(
    _admin: User = Depends(can_read),
    db: AsyncSession = Depends(get_cabinet_db),
):
    _require_enabled()
    used = {identifier for ids in await db.scalars(select(DedicatedServer.host_ids)) for identifier in ids}
    try:
        async with RemnaWaveService().get_api_client() as api:
            hosts = await selectable_hosts(api)
    except (RemnaWaveAPIError, OSError, RuntimeError) as exc:
        raise HTTPException(503, 'private_panel_unavailable') from exc
    unavailable_inbounds = {host['inbound'] for host in hosts if host['id'] in used}
    return [host for host in hosts if host['inbound'] not in unavailable_inbounds]
