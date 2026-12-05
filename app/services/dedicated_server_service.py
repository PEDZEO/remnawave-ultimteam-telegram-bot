import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import structlog
from sqlalchemy import Text, cast, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import create_transaction
from app.database.database import AsyncSessionLocal
from app.database.dedicated_servers import OCCUPIED, DedicatedServer, DedicatedServerLease, DedicatedServerRenewal
from app.database.models import (
    PaymentMethod,
    ServerSquad,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TransactionType,
    User,
)
from app.external.remnawave_api import RemnaWaveAPI, UserStatus
from app.services.dedicated_server_notifications import send_private_server_notice
from app.services.remnawave_service import RemnaWaveService


logger = structlog.get_logger(__name__)
TERM = timedelta(days=30)
PROVISION_WINDOW = timedelta(minutes=5)
RETRY_DELAY = timedelta(seconds=30)
AUDIT_DELAY = timedelta(minutes=5)
PAUSED_AUDIT_DELAY = timedelta(minutes=1)


class PrivateServerError(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


async def active_paid_subscription_end(
    db: AsyncSession,
    user_id: int | None,
    now: datetime,
) -> datetime | None:
    if user_id is None:
        return None
    return await db.scalar(
        select(Subscription.end_date)
        .where(
            Subscription.user_id == user_id,
            Subscription.is_trial.is_(False),
            Subscription.status == SubscriptionStatus.ACTIVE.value,
            Subscription.end_date > now,
        )
        .order_by(Subscription.end_date.desc())
        .limit(1)
    )


def squad_ids(items: list) -> list[str]:
    result = []
    for item in items:
        uuid = item.get('uuid') if isinstance(item, dict) else item
        if not isinstance(uuid, str) or not uuid:
            raise ValueError('Invalid squad in RemnaWave response')
        result.append(uuid)
    return list(dict.fromkeys(result))


async def selectable_hosts(api: RemnaWaveAPI) -> list[dict[str, str]]:
    result = []
    for host in await api.get_hosts():
        inbound = (host.get('inbound') or {}).get('configProfileInboundUuid')
        identifier = host.get('uuid')
        if inbound and identifier and not host.get('isDisabled') and not host.get('isHidden'):
            result.append({'id': identifier, 'inbound': inbound, 'name': str(host.get('remark') or 'VPN')[:120]})
    return result


async def is_managed_squad(squad_uuid: str) -> bool:
    if not settings.DEDICATED_SERVERS_ENABLED:
        return False
    async with AsyncSessionLocal() as db:
        return await db.scalar(select(DedicatedServer.id).where(DedicatedServer.squad_uuid == squad_uuid)) is not None


def stock_display_name(squad_name: str, host_names: list[str]) -> str:
    name = squad_name.strip()
    lowered = name.casefold()
    if len(name) >= 2 and lowered != 'private' and not re.fullmatch(r'private-[0-9a-f]{16}', lowered):
        return name[:120]
    labels = [host.split(' · ', 1)[0].strip() for host in host_names]
    return (' / '.join(dict.fromkeys(label for label in labels if len(label) >= 2)) or 'Private VPN')[:120]


async def prepare_stock(db: AsyncSession, api: RemnaWaveAPI, ids: list[str]) -> tuple[str, list[str], str]:
    hosts = await selectable_hosts(api)
    desired = set(ids)
    chosen = [host for host in hosts if host['id'] in desired]
    if not chosen or len(chosen) != len(desired):
        raise PrivateServerError('private_missing_hosts')
    inbounds = {host['inbound'] for host in chosen}
    if any(host['inbound'] in inbounds and host['id'] not in desired for host in hosts):
        raise PrivateServerError('private_select_all_linked')

    squads = await api.get_internal_squads()
    touching = [squad for squad in squads if inbounds.intersection(item.uuid for item in squad.inbounds)]
    if touching:
        if len(touching) != 1 or {item.uuid for item in touching[0].inbounds} != inbounds:
            raise PrivateServerError('private_shared_inbound')
        squad = touching[0]
        if await db.scalar(select(DedicatedServer.id).where(DedicatedServer.squad_uuid == squad.uuid)) is not None:
            raise PrivateServerError('private_stock_conflict')
    else:
        # Stable name makes a retry after a lost panel response discover the same squad.
        tag = sha256(','.join(sorted(inbounds)).encode()).hexdigest()[:16]
        squad = await api.create_internal_squad(f'Private-{tag}', sorted(inbounds))
    host_names = await validate_stock(db, api, squad.uuid, expected_hosts=desired)
    names = [host_names[host_id] for host_id in ids]
    return squad.uuid, names, stock_display_name(squad.name, names)


async def validate_stock(
    db: AsyncSession,
    api: RemnaWaveAPI,
    squad_uuid: str,
    *,
    is_member: bool = False,
    expected_hosts: set[str] | None = None,
    test_panel_user: str | None = None,
) -> dict[str, str]:
    squads = await api.get_internal_squads()
    squad = next((item for item in squads if item.uuid == squad_uuid), None)
    if not squad or not squad.inbounds:
        raise PrivateServerError('private_missing_squad')
    if squad.members_count > int(is_member):
        tester = await api.get_dedicated_user(test_panel_user) if test_panel_user else None
        tester_is_member = tester is not None and squad_uuid in squad_ids(tester.active_internal_squads)
        if not tester_is_member or squad.members_count != int(is_member) + 1:
            raise PrivateServerError('private_squad_occupied')
    inbounds = {item.uuid for item in squad.inbounds}
    if any(item.uuid != squad_uuid and inbounds.intersection(x.uuid for x in item.inbounds) for item in squads):
        raise PrivateServerError('private_shared_inbound')

    # A host is derived from the stock squad's inbounds, not from arbitrary URLs.
    # Snapshot names only; never expose addresses, keys or raw panel host data.
    hosts = await api.get_hosts()
    eligible_hosts = [
        host
        for host in hosts
        if (host.get('inbound') or {}).get('configProfileInboundUuid') in inbounds
        and not host.get('isDisabled')
        and not host.get('isHidden')
        and squad_uuid not in (host.get('excludedInternalSquads') or [])
    ]
    linked_inbounds = {host['inbound']['configProfileInboundUuid'] for host in eligible_hosts}
    if linked_inbounds != inbounds or (
        expected_hosts and not expected_hosts.issubset(host.get('uuid') for host in eligible_hosts)
    ):
        raise PrivateServerError('private_missing_hosts')
    nodes = await api.get_internal_squad_accessible_nodes(squad_uuid)
    # Current panel versions return inbound tags; older contracts may return UUIDs.
    by_tag = {(item.profile_uuid, item.tag): item.uuid for item in squad.inbounds}
    by_node = {
        node.uuid: {
            entry if entry in inbounds else by_tag.get((node.config_profile_uuid, entry))
            for entry in node.active_inbounds
        }
        for node in nodes
    }
    if {entry for entries in by_node.values() for entry in entries} != inbounds:
        raise PrivateServerError('private_shared_or_missing_node')
    for host in eligible_hosts:
        pinned = host.get('nodes') or []
        inbound = host['inbound']['configProfileInboundUuid']
        if pinned and not any(inbound in by_node.get(node_id, ()) for node_id in pinned):
            raise PrivateServerError('private_shared_or_missing_node')
    for node in nodes:
        live_node = await api.get_node_by_uuid(node.uuid)
        if live_node is None or live_node.is_disabled or not live_node.is_connected:
            raise PrivateServerError('private_node_unavailable', 503)

    if (
        await db.scalar(
            select(ServerSquad.id)
            .where(
                ServerSquad.squad_uuid == squad_uuid,
                or_(ServerSquad.is_available.is_(True), ServerSquad.is_trial_eligible.is_(True)),
            )
            .limit(1)
        )
        is not None
    ):
        raise PrivateServerError('private_public_catalog')
    needle = f'"{squad_uuid}"'
    if any(
        awaited is not None
        for awaited in (
            await db.scalar(select(Tariff.id).where(cast(Tariff.allowed_squads, Text).contains(needle)).limit(1)),
            await db.scalar(
                select(Subscription.id).where(cast(Subscription.connected_squads, Text).contains(needle)).limit(1)
            ),
        )
    ):
        raise PrivateServerError('private_public_catalog')
    return {host['uuid']: str(host.get('remark') or 'VPN')[:120] for host in eligible_hosts if host.get('uuid')}


async def reserve(
    db: AsyncSession,
    user_id: int,
    server_id: int,
    expected_price: int,
    request_key: str,
) -> DedicatedServerLease:
    now = datetime.now(UTC)
    # The lock also serializes balance debits with ordinary purchases in Postgres.
    panel_user = await db.scalar(select(User.remnawave_uuid).where(User.id == user_id).with_for_update())
    existing = await db.scalar(
        select(DedicatedServerLease).where(
            DedicatedServerLease.user_id == user_id,
            DedicatedServerLease.request_key == request_key,
        )
    )
    if existing is not None:
        if existing.server_id != server_id or existing.price_kopeks != expected_price:
            raise PrivateServerError('private_request_conflict')
        return existing
    if not panel_user or not await active_paid_subscription_end(db, user_id, now):
        raise PrivateServerError('private_subscription_required', 403)
    if (
        await db.scalar(
            select(DedicatedServerLease.id).where(
                or_(DedicatedServerLease.user_id == user_id, DedicatedServerLease.panel_user == panel_user),
                DedicatedServerLease.status.in_(OCCUPIED),
            )
        )
        is not None
    ):
        raise PrivateServerError('private_already_owned')
    server = await db.scalar(select(DedicatedServer).where(DedicatedServer.id == server_id).with_for_update())
    if not server or not server.enabled:
        raise PrivateServerError('private_unavailable')
    if server.price_kopeks != expected_price:
        raise PrivateServerError('private_price_changed')
    if (
        await db.scalar(
            select(DedicatedServerLease.id).where(
                DedicatedServerLease.server_id == server_id,
                DedicatedServerLease.status.in_(OCCUPIED),
            )
        )
        is not None
    ):
        raise PrivateServerError('private_unavailable')
    lease = DedicatedServerLease(
        user_id=user_id,
        server_id=server_id,
        panel_user=panel_user,
        request_key=request_key,
        price_kopeks=expected_price,
        status='pending',
        provision_by=now + PROVISION_WINDOW,
        next_attempt_at=now,
    )
    db.add(lease)
    try:
        # Unique partial indexes (user, stock row) are the final reservation gate.
        await db.flush()
        result = await db.execute(
            update(User)
            .where(
                User.id == user_id,
                User.balance_kopeks >= expected_price,
            )
            .values(balance_kopeks=User.balance_kopeks - expected_price, updated_at=now)
        )
        if result.rowcount != 1:
            raise PrivateServerError('private_insufficient_balance', 402)
        await create_transaction(
            db,
            user_id,
            TransactionType.WITHDRAWAL,
            -expected_price,
            'Покупка приватного сервера',
            payment_method=PaymentMethod.BALANCE,
            external_id=f'private:{lease.id}:charge',
            commit=False,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        # A concurrent replay is successful if its original price and item match.
        duplicate = await db.scalar(
            select(DedicatedServerLease).where(
                DedicatedServerLease.user_id == user_id,
                DedicatedServerLease.request_key == request_key,
            )
        )
        if duplicate and duplicate.server_id == server_id and duplicate.price_kopeks == expected_price:
            return duplicate
        raise PrivateServerError('private_unavailable') from exc
    except Exception:
        await db.rollback()
        raise
    return lease


async def renew(
    db: AsyncSession,
    user_id: int,
    lease_id: int,
    price: int,
    request_key: str,
) -> tuple[DedicatedServerLease, bool]:
    now = datetime.now(UTC)
    await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
    lease = await db.scalar(
        select(DedicatedServerLease)
        .where(DedicatedServerLease.id == lease_id, DedicatedServerLease.user_id == user_id)
        .with_for_update()
    )
    if lease is None:
        raise PrivateServerError('private_unavailable')
    previous = await db.scalar(
        select(DedicatedServerRenewal).where(
            DedicatedServerRenewal.lease_id == lease_id,
            DedicatedServerRenewal.request_key == request_key,
        )
    )
    if previous is not None:
        if previous.price_kopeks != price:
            raise PrivateServerError('private_request_conflict')
        return lease, False
    if lease.status != 'active' or lease.expires_at is None or lease.expires_at <= now:
        raise PrivateServerError('private_unavailable')
    server = await db.scalar(select(DedicatedServer).where(DedicatedServer.id == lease.server_id).with_for_update())
    if not server or not server.enabled:
        raise PrivateServerError('private_unavailable')
    if price != server.price_kopeks:
        raise PrivateServerError('private_price_changed')
    until = lease.expires_at + TERM
    if not await active_paid_subscription_end(db, user_id, now):
        raise PrivateServerError('private_renew_subscription_required', 403)
    renewed = DedicatedServerRenewal(lease_id=lease_id, request_key=request_key, price_kopeks=price, expires_at=until)
    try:
        changed = await db.execute(
            update(DedicatedServerLease)
            .where(
                DedicatedServerLease.id == lease_id,
                DedicatedServerLease.status == 'active',
                DedicatedServerLease.expires_at == lease.expires_at,
            )
            .values(expires_at=until)
        )
        if changed.rowcount != 1:
            raise PrivateServerError('private_request_conflict')
        debited = await db.execute(
            update(User)
            .where(
                User.id == user_id,
                User.remnawave_uuid == lease.panel_user,
                User.balance_kopeks >= price,
            )
            .values(balance_kopeks=User.balance_kopeks - price, updated_at=now)
        )
        if debited.rowcount != 1:
            raise PrivateServerError('private_insufficient_balance', 402)
        db.add(renewed)
        await db.flush()
        await create_transaction(
            db,
            user_id,
            TransactionType.WITHDRAWAL,
            -price,
            'Продление приватного сервера',
            payment_method=PaymentMethod.BALANCE,
            external_id=f'private:renew:{renewed.id}',
            commit=False,
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise PrivateServerError('private_request_conflict') from exc
    except Exception:
        await db.rollback()
        raise
    await db.refresh(lease)
    return lease, True


async def _detach_private_squad(api: RemnaWaveAPI, panel_user: str, squad: str, current: list[str]) -> None:
    if squad in current:
        await api.replace_dedicated_user_squads(panel_user, [item for item in current if item != squad])
        observed = await api.get_dedicated_user(panel_user)
        if observed is not None and squad in squad_ids(observed.active_internal_squads):
            raise PrivateServerError('private_revocation_unconfirmed', 503)


def _test_panel_user(lease: DedicatedServerLease) -> str | None:
    user_id = settings.DEDICATED_SERVER_TEST_PANEL_USER_ID
    if user_id and lease.id == settings.DEDICATED_SERVER_TEST_LEASE_ID and str(user_id) != lease.panel_user:
        return str(user_id)
    return None


async def _detach_test_user(api: RemnaWaveAPI, lease: DedicatedServerLease, squad: str) -> None:
    test_user = _test_panel_user(lease)
    if test_user is not None:
        panel = await api.get_dedicated_user(test_user)
        if panel is not None:
            await _detach_private_squad(api, test_user, squad, squad_ids(panel.active_internal_squads))


async def _revoke(db: AsyncSession, api: RemnaWaveAPI, lease: DedicatedServerLease, server: DedicatedServer):
    panel_user = await api.get_dedicated_user(lease.panel_user)
    if panel_user is not None:
        await _detach_private_squad(
            api, lease.panel_user, server.squad_uuid, squad_ids(panel_user.active_internal_squads)
        )
    await _detach_test_user(api, lease, server.squad_uuid)
    squad = await api.get_internal_squad_by_uuid(server.squad_uuid)
    if not squad or squad.members_count:
        # Never offer the inventory again when panel ownership is uncertain.
        server.enabled = False
    if lease.refund_required and lease.user_id is not None:
        updated = await db.execute(
            update(User)
            .where(User.id == lease.user_id)
            .values(
                balance_kopeks=User.balance_kopeks + lease.price_kopeks,
                updated_at=datetime.now(UTC),
            )
        )
        if updated.rowcount:
            await create_transaction(
                db,
                lease.user_id,
                TransactionType.REFUND,
                lease.price_kopeks,
                'Возврат за приватный сервер',
                payment_method=PaymentMethod.BALANCE,
                external_id=f'private:{lease.id}:refund',
                commit=False,
            )
    lease.status = 'refunded' if lease.refund_required else 'expired'


async def advance_lease(db: AsyncSession, api: RemnaWaveAPI, lease_id: int) -> bool:
    # Keep wallet, grant and refund paths in the same lock order (user, then lease).
    owner = await db.scalar(select(DedicatedServerLease.user_id).where(DedicatedServerLease.id == lease_id))
    if owner is not None:
        await db.scalar(select(User.id).where(User.id == owner).with_for_update())
    lease = await db.scalar(
        select(DedicatedServerLease)
        .where(DedicatedServerLease.id == lease_id, DedicatedServerLease.status.in_(OCCUPIED))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if lease is None or lease.next_attempt_at > datetime.now(UTC):
        return False
    server = await db.get(DedicatedServer, lease.server_id)
    now = datetime.now(UTC)
    live_identifier = await db.scalar(select(User.remnawave_uuid).where(User.id == lease.user_id))
    if lease.status != 'revoking' and (
        (lease.status == 'pending' and lease.provision_by <= now)
        or (lease.status == 'active' and (not lease.expires_at or lease.expires_at <= now))
        or live_identifier != lease.panel_user
    ):
        lease.refund_required = lease.status == 'pending' or lease.refund_required
        lease.status = 'revoking'
        await db.commit()
        await advance_lease(db, api, lease_id)
        return False
    if lease.status == 'revoking':
        await _revoke(db, api, lease, server)
        await db.commit()
        return False

    panel = await api.get_dedicated_user(lease.panel_user)
    current = squad_ids(panel.active_internal_squads) if panel else []
    base_until = await active_paid_subscription_end(db, lease.user_id, now)
    if base_until is None or panel is None or panel.status != UserStatus.ACTIVE or panel.expire_at <= now:
        if lease.status == 'active':
            # Pause only access. Preserve the reservation, wallet and original paid end date.
            await _detach_private_squad(api, lease.panel_user, server.squad_uuid, current)
            await _detach_test_user(api, lease, server.squad_uuid)
            lease.next_attempt_at = min(now + PAUSED_AUDIT_DELAY, lease.expires_at)
            await db.commit()
        else:
            lease.refund_required = True
            lease.status = 'revoking'
            await db.commit()
            await advance_lease(db, api, lease_id)
        return False
    try:
        names = await validate_stock(
            db,
            api,
            server.squad_uuid,
            is_member=server.squad_uuid in current,
            expected_hosts=set(server.host_ids),
            test_panel_user=_test_panel_user(lease) if lease.status == 'active' else None,
        )
    except PrivateServerError as exc:
        if lease.status == 'active':
            # A stock check is not proof that a paid lease ended. Keep its
            # reservation and existing membership; never grant against invalid stock.
            retry_delay = RETRY_DELAY if exc.status == 503 else AUDIT_DELAY
            lease.next_attempt_at = min(now + retry_delay, lease.expires_at, base_until, panel.expire_at)
            logger.warning('Paid private server validation deferred', lease_id=lease.id, reason=exc.code)
            await db.commit()
            return False
        if exc.status == 503:
            raise
        # Invalid stock must not be granted to a pending purchase or re-sold.
        server.enabled = False
        lease.refund_required = True
        lease.status = 'revoking'
        await db.commit()
        await advance_lease(db, api, lease_id)
        return False

    if server.squad_uuid not in current:
        managed = set(await db.scalars(select(DedicatedServer.squad_uuid)))
        desired = [item for item in current if item not in managed] + [server.squad_uuid]
        await api.replace_dedicated_user_squads(lease.panel_user, desired)
        observed = await api.get_dedicated_user(lease.panel_user)
        if observed is None or not set(desired).issubset(squad_ids(observed.active_internal_squads)):
            raise PrivateServerError('private_issue_unconfirmed', 503)
    activated = lease.status == 'pending'
    if activated:
        lease.status = 'active'
        # Start the paid term only after successful readback.
        lease.expires_at = datetime.now(UTC) + TERM
    lease.next_attempt_at = min(datetime.now(UTC) + AUDIT_DELAY, lease.expires_at, base_until, panel.expire_at)
    server.host_names = [names[host_id] for host_id in server.host_ids]
    await db.commit()
    return activated


@asynccontextmanager
async def squad_write_guard(identifier: str | None, desired: list[str]) -> AsyncIterator[list[str]]:
    """Preserve paid squads across ordinary full-list writes and block public assignment."""
    if not settings.DEDICATED_SERVERS_ENABLED:
        yield desired
        return
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        assigned = []
        row = None
        test_row = None
        if identifier is not None:
            owned = await db.execute(
                select(DedicatedServerLease, DedicatedServer.squad_uuid)
                .join(DedicatedServer, DedicatedServer.id == DedicatedServerLease.server_id)
                .join(User, User.id == DedicatedServerLease.user_id)
                .where(
                    DedicatedServerLease.panel_user == identifier,
                    User.remnawave_uuid == identifier,
                    DedicatedServerLease.status.in_(OCCUPIED),
                )
                .with_for_update(of=DedicatedServerLease)
            )
            row = owned.first()
            if row:
                lease, private_squad = row
                if (
                    lease.status == 'active'
                    and lease.expires_at
                    and lease.expires_at > now
                    and await active_paid_subscription_end(db, lease.user_id, now)
                ):
                    assigned.append(private_squad)
            test_user_id = settings.DEDICATED_SERVER_TEST_PANEL_USER_ID
            if test_user_id and identifier == str(test_user_id) and settings.DEDICATED_SERVER_TEST_LEASE_ID:
                tested = await db.execute(
                    select(DedicatedServerLease, DedicatedServer.squad_uuid)
                    .join(DedicatedServer, DedicatedServer.id == DedicatedServerLease.server_id)
                    .where(
                        DedicatedServerLease.id == settings.DEDICATED_SERVER_TEST_LEASE_ID,
                        DedicatedServerLease.status == 'active',
                        DedicatedServerLease.expires_at > now,
                    )
                    .with_for_update(of=DedicatedServerLease)
                )
                test_row = tested.first()
                if test_row:
                    lease, private_squad = test_row
                    if _test_panel_user(lease) == identifier:
                        async with RemnaWaveService().get_api_client() as api:
                            panel = await api.get_dedicated_user(identifier)
                        if panel is not None and private_squad in squad_ids(panel.active_internal_squads):
                            assigned.append(private_squad)
        managed = set(await db.scalars(select(DedicatedServer.squad_uuid)))
        merged = [item for item in desired if item not in managed]
        merged.extend(assigned)
        if row is None and test_row is None:
            await db.rollback()
        yield list(dict.fromkeys(merged))


async def process_due_leases() -> None:
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        ids = list(
            await db.scalars(
                select(DedicatedServerLease.id)
                .where(DedicatedServerLease.status.in_(OCCUPIED), DedicatedServerLease.next_attempt_at <= now)
                .order_by(DedicatedServerLease.next_attempt_at, DedicatedServerLease.id)
                .limit(16)
            )
        )
    if not ids:
        return
    async with RemnaWaveService().get_api_client() as api:
        for lease_id in ids:
            activated = False
            async with AsyncSessionLocal() as db:
                try:
                    activated = await advance_lease(db, api, lease_id)
                except Exception:
                    await db.rollback()
                    logger.warning('Private server operation will be retried', lease_id=lease_id, exc_info=True)
                    await db.execute(
                        update(DedicatedServerLease)
                        .where(
                            DedicatedServerLease.id == lease_id,
                            DedicatedServerLease.status.in_(OCCUPIED),
                            DedicatedServerLease.next_attempt_at <= now,
                        )
                        .values(next_attempt_at=datetime.now(UTC) + RETRY_DELAY)
                    )
                    await db.commit()
            if activated:
                await send_private_server_notice(lease_id, 'purchase')


async def run_worker() -> None:
    while True:
        try:
            await process_due_leases()
        except Exception:
            logger.warning('Private server cycle failed', exc_info=True)
        await asyncio.sleep(10)
