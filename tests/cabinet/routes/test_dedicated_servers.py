import asyncio
import importlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes import dedicated_servers
from app.database.crud.server_squad import get_all_server_squads
from app.database.dedicated_servers import DedicatedServer, DedicatedServerLease
from app.database.models import ServerSquad, Transaction, User
from app.external.remnawave_api import RemnaWaveAPI, RemnaWaveAPIError, TrafficLimitStrategy, UserStatus
from app.services import dedicated_server_service as service
from app.services.permission_service import PermissionService


FIRST = {'x-test-account': '1'}
SECOND = {'x-test-account': '2'}
ADMIN = {'x-test-account': '3'}
USER_URL = '/dedicated-servers'
ADMIN_URL = '/admin/dedicated-servers'
PRIVATE = '11111111-2222-4333-8444-555555555555'
ANOTHER = '11111111-2222-4333-8444-555555555556'
REGULAR = 'regular'
SPECIAL = 'special'
HOSTS = [f'22222222-2222-4333-8444-{index:012d}' for index in (1, 2, 3)]


class Panel:
    def __init__(self):
        self.squads = {PRIVATE: ['in1', 'in2'], ANOTHER: ['in3'], REGULAR: ['base'], SPECIAL: ['special']}
        self.squad_names = {PRIVATE: 'Japan Private', ANOTHER: 'Finland Private'}
        self.members = {'1001': [REGULAR, SPECIAL], '1002': [REGULAR]}
        self.expires_at = {}
        self.fail_after_write = False
        self.ignore_revoke = False
        self.writes = []
        self.created = []
        self.reverse_hosts = False
        self.notice = AsyncMock()

    async def get_internal_squads(self):
        return [
            SimpleNamespace(
                uuid=uuid,
                name=self.squad_names.get(uuid, uuid),
                inbounds=[SimpleNamespace(uuid=item, tag=f'tag-{item}', profile_uuid='profile') for item in ids],
                members_count=sum(uuid in member for member in self.members.values()),
            )
            for uuid, ids in self.squads.items()
        ]

    async def get_internal_squad_by_uuid(self, uuid):
        return next((item for item in await self.get_internal_squads() if item.uuid == uuid), None)

    async def create_internal_squad(self, name, inbounds):
        self.created.append((name, inbounds))
        self.squads[PRIVATE] = inbounds
        self.squad_names[PRIVATE] = name
        return await self.get_internal_squad_by_uuid(PRIVATE)

    async def get_hosts(self):
        hosts = [
            {
                'uuid': identifier,
                'remark': name,
                'inbound': {'configProfileInboundUuid': inbound},
                'isDisabled': False,
                'isHidden': False,
            }
            for identifier, (name, inbound) in zip(
                HOSTS, [('Tokyo', 'in1'), ('Osaka', 'in2'), ('Finland', 'in3')], strict=True
            )
        ]
        return list(reversed(hosts)) if self.reverse_hosts else hosts

    async def get_internal_squad_accessible_nodes(self, uuid):
        return [
            SimpleNamespace(
                uuid='node-' + uuid,
                config_profile_uuid='profile',
                active_inbounds=[f'tag-{item}' for item in self.squads[uuid]],
            )
        ]

    async def get_node_by_uuid(self, _uuid):
        return SimpleNamespace(is_disabled=False, is_connected=True)

    async def get_dedicated_user(self, uuid):
        if uuid not in self.members:
            return None
        return SimpleNamespace(
            status=UserStatus.ACTIVE,
            expire_at=self.expires_at.get(uuid, datetime.now(UTC) + timedelta(days=60)),
            active_internal_squads=[{'uuid': item} for item in self.members[uuid]],
        )

    async def replace_dedicated_user_squads(self, uuid, squads):
        self.writes.append((uuid, squads))
        if self.ignore_revoke and PRIVATE in self.members[uuid] and PRIVATE not in squads:
            return
        self.members[uuid] = squads
        if self.fail_after_write:
            self.fail_after_write = False
            raise OSError('simulated dropped response after the panel persisted a write')


@pytest_asyncio.fixture
async def store(monkeypatch, tmp_path):
    # The global conftest may stub the driver for tests without a database.
    if getattr(sys.modules.get('aiosqlite'), '__spec__', None) is None:
        monkeypatch.delitem(sys.modules, 'aiosqlite', raising=False)
        importlib.import_module('aiosqlite')
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "store.sqlite"}')
    previous = importlib.import_module('migrations.alembic.versions.0062_add_antarctic_cabinet')
    migration = importlib.import_module('migrations.alembic.versions.0063_add_dedicated_server_store')
    labels_migration = importlib.import_module('migrations.alembic.versions.0064_add_private_storefront_labels')
    assert migration.down_revision == previous.revision
    assert labels_migration.down_revision == migration.revision

    def run_migration(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    async with engine.begin() as conn:
        await conn.execute(text('PRAGMA foreign_keys = ON'))
        await conn.execute(
            text(
                'CREATE TABLE users (id INTEGER PRIMARY KEY, remnawave_uuid TEXT, balance_kopeks INTEGER, updated_at TIMESTAMP)'
            )
        )
        await conn.execute(
            text("INSERT INTO users VALUES (1, '1001', 500000, NULL), (2, '1002', 500000, NULL), (3, NULL, 0, NULL)")
        )
        await conn.execute(text('CREATE TABLE tariffs (id INTEGER PRIMARY KEY, allowed_squads JSON)'))
        await conn.execute(
            text(
                'CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, user_id INTEGER, '
                'is_trial INTEGER, status TEXT, end_date TIMESTAMP, connected_squads JSON)'
            )
        )
        await conn.execute(
            text(
                "INSERT INTO subscriptions VALUES (1, 1, 0, 'active', :expires, '[]'),"
                "(2, 2, 0, 'active', :expires, '[]')"
            ),
            {'expires': (datetime.now(UTC) + timedelta(days=40)).isoformat(sep=' ')},
        )
        await conn.run_sync(Transaction.__table__.create)
        await conn.run_sync(ServerSquad.__table__.create)
        await conn.run_sync(run_migration, previous.upgrade)
        await conn.run_sync(run_migration, migration.upgrade)
        await conn.run_sync(run_migration, labels_migration.upgrade)

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    panel = Panel()

    async def session():
        async with sessions() as db:
            yield db

    async def account(request: Request):
        account_id = request.headers.get('x-test-account')
        if not account_id:
            raise HTTPException(401)
        async with sessions() as db:
            return (
                await db.execute(
                    select(User.id, User.remnawave_uuid, User.balance_kopeks).where(User.id == int(account_id))
                )
            ).one()

    async def check_permission(_db, user, permission, **_kwargs):
        return (user.id == 3 and permission in {'servers:read', 'servers:edit'}, 'test account')

    @asynccontextmanager
    async def mock_api(_self):
        yield panel

    monkeypatch.setattr(dedicated_servers.settings, 'DEDICATED_SERVERS_ENABLED', True)
    monkeypatch.setattr(service, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(service, 'send_private_server_notice', panel.notice)
    monkeypatch.setattr(dedicated_servers, 'send_private_server_notice', panel.notice)
    monkeypatch.setattr(service.RemnaWaveService, 'get_api_client', mock_api)
    monkeypatch.setattr(PermissionService, 'check_permission', check_permission)
    monkeypatch.setattr(PermissionService, 'log_action', AsyncMock())
    app = FastAPI()
    app.include_router(dedicated_servers.router)
    app.include_router(dedicated_servers.admin_router)
    app.dependency_overrides.update({get_cabinet_db: session, get_current_cabinet_user: account})
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            yield client, sessions, panel
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(run_migration, labels_migration.downgrade)
            await conn.run_sync(run_migration, migration.downgrade)
            assert await conn.scalar(text('SELECT COUNT(*) FROM antarctic_accounts')) == 0
            await conn.run_sync(run_migration, previous.downgrade)
        await engine.dispose()


async def _add(client, squad=PRIVATE, price=200_000, name='Personal access'):
    response = await client.put(
        f'{ADMIN_URL}/stock',
        headers=ADMIN,
        json={
            'host_ids': HOSTS[:2] if squad == PRIVATE else HOSTS[2:],
            **({'name': name} if name is not None else {}),
            'price_kopeks': price,
            'enabled': True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _buy(client, stock, account=FIRST, key=None):
    return await client.post(
        f'{USER_URL}/purchase',
        headers=account,
        json={
            'server_id': stock['id'],
            'price_kopeks': stock['price_kopeks'],
            'request_key': key or str(uuid4()),
        },
    )


async def _balance(sessions, user_id):
    async with sessions() as db:
        return await db.scalar(select(User.balance_kopeks).where(User.id == user_id))


async def _set_base_end(sessions, user_id, until):
    async with sessions() as db:
        await db.execute(
            text('UPDATE subscriptions SET end_date = :until WHERE user_id = :user_id'),
            {'until': until.isoformat(sep=' '), 'user_id': user_id},
        )
        await db.commit()


async def _due(sessions, lease_id, **values):
    async with sessions() as db:
        await db.execute(
            update(DedicatedServerLease)
            .where(DedicatedServerLease.id == lease_id)
            .values(
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
                **values,
            )
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('squad_name', 'expected'),
    [('Japan Private', 'Japan Private'), ('private', 'Tokyo / Osaka'), (None, 'Tokyo / Osaka')],
)
async def test_default_stock_name_uses_visible_group_not_technical_name(store, squad_name, expected):
    client, _sessions, panel = store
    if squad_name is None:
        panel.squads.pop(PRIVATE)
    else:
        panel.squad_names[PRIVATE] = squad_name
    stock = await _add(client, name=None)
    assert stock['name'] == expected
    result = await _buy(client, stock)
    assert result.status_code == 202
    assert result.json()['server']['name'] == expected


@pytest.mark.asyncio
async def test_storefront_labels_are_uuid_scoped_and_do_not_change_access(store):
    client, sessions, panel = store
    stock = await _add(client)
    stock_id = stock['id']
    async with sessions() as db:
        db.add(ServerSquad(squad_uuid=PRIVATE, display_name='Название группы', is_available=False))
        # Reproduce a legacy cached array that arrived in the opposite API order.
        await db.execute(
            update(DedicatedServer).where(DedicatedServer.id == stock_id).values(host_names=['Osaka', 'Tokyo'])
        )
        await db.commit()
    panel.reverse_hosts = True
    url = f'{ADMIN_URL}/stock/{stock_id}/labels'
    restricted = await client.put(url, headers=FIRST, json={'host_aliases': {HOSTS[0]: 'A'}})
    assert restricted.status_code == 403
    source = (await client.get(url, headers=ADMIN)).json()
    assert [(host['id'], host['source_name']) for host in source] == [(HOSTS[0], 'Tokyo'), (HOSTS[1], 'Osaka')]
    assert (
        await client.put(url, headers=ADMIN, json={'host_aliases': {HOSTS[2]: 'Not this listing'}})
    ).status_code == 422

    partial = {'display_name_override': 'Мой сервер', 'host_aliases': {HOSTS[0]: 'Первый хост'}}
    assert (await client.put(url, headers=ADMIN, json=partial)).status_code == 204
    available = (await client.get(USER_URL, headers=FIRST)).json()['available'][0]
    assert available['name'] == 'Мой сервер'
    assert available['host_names'] == ['Первый хост', 'Osaka']
    assert available['price_kopeks'] == stock['price_kopeks']
    assert panel.writes == [] and await _balance(sessions, 1) == 500000

    complete = {
        'display_name_override': 'Мой сервер',
        'host_aliases': {HOSTS[0]: 'Первый хост', HOSTS[1]: 'Второй хост'},
    }
    assert (await client.put(url, headers=ADMIN, json=complete)).status_code == 204
    assert (await _buy(client, stock)).json()['server']['host_names'] == ['Первый хост', 'Второй хост']
    await service.process_due_leases()
    lease = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    assert lease['server']['host_names'] == ['Первый хост', 'Второй хост']
    assert lease['status'] == 'active'
    assert panel.members['1001'] == [REGULAR, SPECIAL, PRIVATE]
    assert (
        await client.put(url, headers=ADMIN, json={'display_name_override': None, 'host_aliases': {}})
    ).status_code == 204
    reset = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    assert reset['server']['name'] == 'Название группы'
    assert reset['server']['host_names'] == ['Tokyo', 'Osaka']
    assert reset['expires_at'] == lease['expires_at']
    assert len(panel.writes) == 1 and await _balance(sessions, 1) == 300000


@pytest.mark.asyncio
async def test_group_title_and_short_base_term_suspend_and_resume_without_releasing_stock(store):
    client, sessions, panel = store
    stock = await _add(client, name='Old host-derived title')
    group_title = '🇳🇱 Нидерланды'
    async with sessions() as db:
        db.add(ServerSquad(squad_uuid=PRIVATE, display_name=group_title, is_available=False))
        await db.commit()

    short_end = datetime.now(UTC) + timedelta(hours=3)
    panel.expires_at['1001'] = short_end
    await _set_base_end(sessions, 1, short_end)
    await _set_base_end(sessions, 2, datetime.now(UTC) - timedelta(hours=1))
    guest_store = (await client.get(USER_URL, headers=SECOND)).json()
    assert guest_store['eligible'] is False
    assert guest_store['available'][0]['name'] == group_title
    assert (await _buy(client, stock, SECOND)).status_code == 403
    assert await _balance(sessions, 2) == 500000

    assert (await client.get(USER_URL, headers=FIRST)).json()['eligible'] is True
    bought = await _buy(client, stock)
    assert bought.status_code == 202
    assert bought.json()['server']['name'] == group_title
    lease_id = bought.json()['id']
    await service.process_due_leases()
    active = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    assert active['status'] == 'active'
    assert datetime.fromisoformat(active['expires_at']) > short_end
    assert panel.members['1001'] == [REGULAR, SPECIAL, PRIVATE]
    async with sessions() as db:
        scheduled = await db.get(DedicatedServerLease, lease_id)
        assert scheduled.next_attempt_at <= short_end
        await db.execute(update(ServerSquad).where(ServerSquad.squad_uuid == PRIVATE).values(display_name='NL renamed'))
        await db.commit()

    await _set_base_end(sessions, 1, datetime.now(UTC) - timedelta(seconds=1))
    await _due(sessions, lease_id)
    await service.process_due_leases()
    paused = (await client.get(USER_URL, headers=FIRST)).json()
    assert paused['eligible'] is False
    assert paused['lease']['expires_at'] == active['expires_at']
    assert paused['lease']['server']['name'] == 'NL renamed'
    assert panel.members['1001'] == [REGULAR, SPECIAL]
    assert (await client.get(USER_URL, headers=SECOND)).json()['available'] == []
    assert await _balance(sessions, 1) == 300000
    async with service.squad_write_guard('1001', [REGULAR, SPECIAL, PRIVATE]) as merged:
        assert merged == [REGULAR, SPECIAL]

    await _set_base_end(sessions, 1, short_end)
    await _due(sessions, lease_id)
    await service.process_due_leases()
    assert panel.members['1001'] == [REGULAR, SPECIAL, PRIVATE]
    assert (await client.get(USER_URL, headers=FIRST)).json()['lease']['expires_at'] == active['expires_at']
    assert await _balance(sessions, 1) == 300000
    result = await client.post(
        f'{USER_URL}/leases/{lease_id}/renew',
        headers=FIRST,
        json={'price_kopeks': stock['price_kopeks'], 'request_key': str(uuid4())},
    )
    assert result.status_code == 200
    assert result.json()['server']['name'] == 'NL renamed'
    assert (
        datetime.fromisoformat(result.json()['expires_at'])
        == datetime.fromisoformat(active['expires_at']) + service.TERM
    )


@pytest.mark.asyncio
async def test_multiple_hosts_sold_once_preserve_others_and_expire(store):
    client, sessions, panel = store
    panel.squads.pop(PRIVATE)
    assert [item['name'] for item in (await client.get(f'{ADMIN_URL}/hosts', headers=ADMIN)).json()] == [
        'Tokyo',
        'Osaka',
        'Finland',
    ]
    stock = await _add(client)
    assert stock['squad_uuid'] == PRIVATE
    assert len(panel.created) == 1 and panel.created[0][1] == ['in1', 'in2']
    alternate = await _add(client, ANOTHER)
    assert stock['host_names'] == ['Tokyo', 'Osaka']

    key = str(uuid4())
    first, second = await asyncio.gather(_buy(client, stock, FIRST, key), _buy(client, stock, SECOND))
    assert sorted([first.status_code, second.status_code]) == [202, 409]
    winner, loser = (FIRST, SECOND) if first.status_code == 202 else (SECOND, FIRST)
    winner_id = int(winner['x-test-account'])
    winner_panel = str(1000 + winner_id)
    other_squads = panel.members[winner_panel].copy()
    lease = (first if first.status_code == 202 else second).json()
    assert await _balance(sessions, winner_id) == 300000
    if winner == FIRST:
        assert (await _buy(client, stock, winner, key)).json()['id'] == lease['id']
    assert (await _buy(client, alternate, winner)).json()['detail'] == 'private_already_owned'
    assert [row['id'] for row in (await client.get(USER_URL, headers=loser)).json()['available']] == [alternate['id']]

    started = datetime.now(UTC)
    await service.process_due_leases()
    latest = (await client.get(USER_URL, headers=winner)).json()['lease']
    assert latest['status'] == 'active'
    assert timedelta(days=30) <= datetime.fromisoformat(latest['expires_at']) - started < timedelta(days=30, seconds=5)
    assert panel.members[winner_panel] == [*other_squads, PRIVATE]
    async with service.squad_write_guard(winner_panel, [*other_squads, ANOTHER]) as merged:
        assert merged == [*other_squads, PRIVATE]
    async with service.squad_write_guard('unrelated-user', [REGULAR, PRIVATE]) as merged:
        assert merged == [REGULAR]

    panel.ignore_revoke = True
    await _due(sessions, lease['id'], expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await service.process_due_leases()
    assert stock['id'] not in [row['id'] for row in (await client.get(USER_URL, headers=loser)).json()['available']]
    panel.ignore_revoke = False
    await _due(sessions, lease['id'])
    await service.process_due_leases()
    assert panel.members[winner_panel] == other_squads
    assert (await client.get(USER_URL, headers=winner)).json()['lease']['status'] == 'expired'
    assert stock['id'] in [row['id'] for row in (await client.get(USER_URL, headers=loser)).json()['available']]
    async with sessions() as db:
        assert list(await db.scalars(select(Transaction.amount_kopeks))) == [-200000]


@pytest.mark.asyncio
async def test_configured_owner_test_access_survives_sync_and_ends_with_lease(store, monkeypatch):
    client, sessions, panel = store
    stock = await _add(client)
    purchase = await _buy(client, stock)
    assert purchase.status_code == 202
    lease_id = purchase.json()['id']
    await service.process_due_leases()
    active = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    assert active['status'] == 'active'

    monkeypatch.setattr(service.settings, 'DEDICATED_SERVER_TEST_LEASE_ID', lease_id)
    monkeypatch.setattr(service.settings, 'DEDICATED_SERVER_TEST_PANEL_USER_ID', 5)
    panel.members['5'] = [REGULAR, PRIVATE]
    async with service.squad_write_guard('5', [REGULAR]) as merged:
        assert merged == [REGULAR, PRIVATE]
    async with service.squad_write_guard('1002', [REGULAR, PRIVATE]) as merged:
        assert merged == [REGULAR]

    async with sessions() as db:
        assert set(await service.validate_stock(db, panel, PRIVATE, is_member=True, test_panel_user='5')) == set(
            HOSTS[:2]
        )
        panel.members['1002'].append(PRIVATE)
        with pytest.raises(service.PrivateServerError, match='private_squad_occupied'):
            await service.validate_stock(db, panel, PRIVATE, is_member=True, test_panel_user='5')
        panel.members['1002'].remove(PRIVATE)

    await _due(sessions, lease_id)
    await service.process_due_leases()
    assert (await client.get(USER_URL, headers=FIRST)).json()['lease'] == active
    assert panel.members['1001'] == [REGULAR, SPECIAL, PRIVATE]
    assert panel.members['5'] == [REGULAR, PRIVATE]

    await _due(sessions, lease_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await service.process_due_leases()
    assert panel.members['1001'] == [REGULAR, SPECIAL]
    assert panel.members['5'] == [REGULAR]
    assert await _balance(sessions, 1) == 300000
    assert (await client.get(USER_URL, headers=SECOND)).json()['available']


@pytest.mark.asyncio
@pytest.mark.parametrize('already_has_access', [True, False])
async def test_paid_lease_survives_invalid_stock_and_recovers_without_another_purchase(
    store, monkeypatch, already_has_access
):
    client, sessions, panel = store
    stock = await _add(client)
    purchase = await _buy(client, stock)
    assert purchase.status_code == 202
    await service.process_due_leases()
    active = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    assert active['status'] == 'active'

    if not already_has_access:
        panel.members['1001'].remove(PRIVATE)
    initial_squads = panel.members['1001'].copy()
    issued_writes = len(panel.writes)
    get_hosts = panel.get_hosts

    async def with_disabled_host():
        hosts = await get_hosts()
        next(item for item in hosts if item['uuid'] == HOSTS[0])['isDisabled'] = True
        return hosts

    monkeypatch.setattr(panel, 'get_hosts', with_disabled_host)
    for _ in range(2):
        await _due(sessions, active['id'])
        await service.process_due_leases()
        assert (await client.get(USER_URL, headers=FIRST)).json()['lease'] == active
        assert (await client.get(USER_URL, headers=SECOND)).json()['available'] == []
        assert panel.members['1001'] == initial_squads
        assert len(panel.writes) == issued_writes
        async with sessions() as db:
            lease = await db.get(DedicatedServerLease, active['id'])
            assert lease.next_attempt_at > datetime.now(UTC)

    monkeypatch.setattr(panel, 'get_hosts', get_hosts)
    await _due(sessions, active['id'])
    await service.process_due_leases()
    assert (await client.get(USER_URL, headers=FIRST)).json()['lease'] == active
    assert panel.members['1001'] == [REGULAR, SPECIAL, PRIVATE]
    assert len(panel.writes) == issued_writes + int(not already_has_access)
    assert [item.args[1] for item in panel.notice.await_args_list] == ['purchase']
    async with sessions() as db:
        assert list(await db.scalars(select(Transaction.amount_kopeks))) == [-200000]


@pytest.mark.asyncio
async def test_panel_timeout_after_grant_then_deadline_refunds_only_after_revoke(store):
    client, sessions, panel = store
    stock = await _add(client)
    key = str(uuid4())
    lease = (await _buy(client, stock, key=key)).json()
    assert (await _buy(client, stock, key=key)).json()['id'] == lease['id']
    panel.fail_after_write = True
    await service.process_due_leases()
    assert PRIVATE in panel.members['1001']
    assert (await client.get(USER_URL, headers=FIRST)).json()['lease']['status'] == 'pending'
    assert await _balance(sessions, 1) == 300000
    await _due(sessions, lease['id'], provision_by=datetime.now(UTC) - timedelta(seconds=1))
    await service.process_due_leases()
    await service.process_due_leases()
    assert panel.members['1001'] == [REGULAR, SPECIAL]
    assert (await _buy(client, stock, key=key)).json()['status'] == 'refunded'
    assert await _balance(sessions, 1) == 500000
    async with sessions() as db:
        assert list(await db.scalars(select(Transaction.amount_kopeks).order_by(Transaction.id))) == [-200000, 200000]


@pytest.mark.asyncio
async def test_admin_permissions_shared_squad_price_and_balance_guards(store, monkeypatch):
    client, sessions, panel = store
    assert (await client.get(ADMIN_URL)).status_code == 401
    assert (await client.get(ADMIN_URL, headers=FIRST)).status_code == 403
    panel.squads[REGULAR].append('in1')
    response = await client.put(
        f'{ADMIN_URL}/stock',
        headers=ADMIN,
        json={
            'host_ids': HOSTS[:2],
            'name': 'Private',
            'price_kopeks': 200_000,
        },
    )
    assert response.status_code == 409 and response.json()['detail'] == 'private_shared_inbound'
    panel.squads[REGULAR].remove('in1')
    stock = await _add(client, price=700000)
    assert (await _buy(client, {**stock, 'price_kopeks': 1})).json()['detail'] == 'private_price_changed'
    assert (await _buy(client, stock)).status_code == 402
    assert await _balance(sessions, 1) == 500000
    async with sessions() as db:
        assert list(await db.scalars(select(DedicatedServerLease.id))) == []
    monkeypatch.setattr(dedicated_servers.settings, 'DEDICATED_SERVERS_ENABLED', False)
    assert (await client.get(USER_URL, headers=FIRST)).json()['enabled'] is False
    assert (await _buy(client, stock)).status_code == 404


@pytest.mark.asyncio
async def test_manual_renewal_adds_30_days_once_without_granting_again(store):
    client, sessions, panel = store
    stock = await _add(client)
    lease = (await _buy(client, stock)).json()
    await service.process_due_leases()
    current = (await client.get(USER_URL, headers=FIRST)).json()['lease']
    first_end = datetime.fromisoformat(current['expires_at'])
    path = f'{USER_URL}/leases/{lease["id"]}/renew'
    payload = {'price_kopeks': 200_000, 'request_key': str(uuid4())}
    assert (await client.post(path, headers=SECOND, json=payload)).status_code == 409
    await _set_base_end(sessions, 1, datetime.now(UTC) - timedelta(hours=1))
    result = await client.post(path, headers=FIRST, json=payload)
    assert result.status_code == 403
    assert result.json()['detail'] == 'private_renew_subscription_required'
    assert await _balance(sessions, 1) == 300000
    await _set_base_end(sessions, 1, datetime.now(UTC) + timedelta(hours=1))
    changed = (await client.post(path, headers=FIRST, json=payload)).json()
    replay = (await client.post(path, headers=FIRST, json=payload)).json()
    assert datetime.fromisoformat(changed['expires_at']) == first_end + timedelta(days=30)
    assert replay['expires_at'] == changed['expires_at']
    assert len(panel.writes) == 1
    assert await _balance(sessions, 1) == 100000
    assert [entry.args for entry in panel.notice.await_args_list] == [
        (lease['id'], 'purchase'),
        (lease['id'], 'renewal', 200_000),
    ]


@pytest.mark.asyncio
async def test_metered_reconcile_skips_identical_patch_with_paid_private_squad(store, monkeypatch):
    client, _sessions, panel = store
    stock = await _add(client)
    assert (await _buy(client, stock)).status_code == 202
    await service.process_due_leases()
    current = await panel.get_dedicated_user('1001')
    current.uuid = '1001'
    current.traffic_limit_bytes = 0
    current.traffic_limit_strategy = TrafficLimitStrategy.NO_RESET
    api = object.__new__(RemnaWaveAPI)
    send = AsyncMock(return_value={'response': {}})
    monkeypatch.setattr(api, '_make_request', send)
    new_state = SimpleNamespace(hwid_device_limit=None)
    monkeypatch.setattr(api, '_parse_user', lambda _response: new_state)

    async def reconcile(squads: list[str]):
        return await api.update_user(
            uuid='1001',
            traffic_limit_bytes=0,
            traffic_limit_strategy=TrafficLimitStrategy.NO_RESET,
            active_internal_squads=squads,
            current_traffic_state=current,
        )

    for _ in range(3):
        assert await reconcile([SPECIAL, REGULAR]) is current
    send.assert_not_awaited()

    assert await reconcile([REGULAR]) is new_state
    send.assert_awaited_once_with(
        'PATCH',
        '/api/users',
        {
            'id': 1001,
            'trafficLimitBytes': 0,
            'trafficLimitStrategy': 'NO_RESET',
            'activeInternalSquads': [REGULAR, PRIVATE],
        },
    )
    assert [item.args[1] for item in panel.notice.await_args_list] == ['purchase']


@pytest.mark.asyncio
async def test_private_stock_is_excluded_from_ordinary_catalog_and_bulk_assignment(store, monkeypatch):
    client, sessions, _panel = store
    await _add(client)
    async with sessions() as db:
        # A stale entry from a previous import must never appear in the ordinary shop.
        db.add(ServerSquad(squad_uuid=PRIVATE, display_name='stale private row', is_available=True))
        await db.commit()
        assert await get_all_server_squads(db, available_only=True) == ([], 0)
    api = object.__new__(RemnaWaveAPI)
    send = AsyncMock()
    monkeypatch.setattr(api, '_make_request', send)
    with pytest.raises(RemnaWaveAPIError) as error:
        await api.add_users_to_internal_squad(PRIVATE)
    assert error.value.status_code == 409
    send.assert_not_awaited()
