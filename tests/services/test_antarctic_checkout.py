import hashlib
import hmac
import json
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cabinet.routes import antarctic
from app.database.models import AntarcticAccount, AntarcticOrder, Base, Subscription, Tariff, Transaction, User
from app.services.metered_traffic_policy import disable_metered_access


@pytest.mark.asyncio
async def test_offer_uses_existing_tariff_monthly_price_and_limits(monkeypatch):
    squad = str(uuid4())
    external_squad = str(uuid4())
    tariff = Tariff(
        name='Working tariff',
        period_prices={'30': 42500, '90': 100000},
        device_limit=3,
        traffic_limit_gb=12,
        allowed_squads=[squad],
        external_squad_uuid=external_squad,
        traffic_reset_mode='NO_RESET',
    )
    db = SimpleNamespace(scalars=AsyncMock(return_value=[tariff]))
    monkeypatch.setattr(antarctic.currency_converter, 'get_usd_to_rub_rate', AsyncMock(return_value=85))

    offer = await antarctic._offer(db)

    assert offer['plan_name'] == tariff.name
    assert offer['amount'] == '5.00'
    assert offer['days'] == 30
    assert offer['device_limit'] == 3
    assert offer['plan_config'] == {
        'metered_tariff_id': None,
        'squads': [squad],
        'external_squad': external_squad,
        'traffic_bytes': 12 * 1024**3,
        'traffic_strategy': 'NO_RESET',
    }


@pytest.mark.asyncio
async def test_special_tariff_delivery_persists_subscription_for_traffic_monitor(monkeypatch):
    standard = str(uuid4())
    special = str(uuid4())
    monkeypatch.setattr(antarctic.settings, 'ULTIMA_METERED_TRAFFIC_ENABLED', True)
    monkeypatch.setattr(antarctic.settings, 'ULTIMA_METERED_SQUAD_UUID', special)
    monkeypatch.setattr(antarctic.settings, 'ULTIMA_METERED_NODE_UUIDS', str(uuid4()))
    monkeypatch.setattr(antarctic.currency_converter, 'get_usd_to_rub_rate', AsyncMock(return_value=90))
    tariff = Tariff(
        id=3,
        name='Monthly',
        special_servers_enabled=True,
        period_prices={'30': 18000},
        allowed_squads=[standard],
        traffic_limit_gb=10,
        device_limit=3,
    )
    offer_db = SimpleNamespace(scalars=AsyncMock(return_value=[tariff]))
    offer = await antarctic._offer(offer_db)
    assert offer['plan_config']['metered_tariff_id'] == 3
    order = AntarcticOrder(
        id=str(uuid4()),
        owner='test-app:0123456789abcdef',
        status='paid',
        expires_at=datetime(2026, 12, 21, tzinfo=UTC),
        **offer,
    )
    remna_user = SimpleNamespace(
        uuid=str(uuid4()),
        short_uuid='test',
        subscription_url='https://sub.example/vpn',
        happ_crypto_link=None,
        used_traffic_bytes=25,
    )
    panel = SimpleNamespace(
        get_user_by_username=AsyncMock(return_value=None),
        create_user=AsyncMock(return_value=remna_user),
    )

    @asynccontextmanager
    async def panel_client():
        yield panel

    monkeypatch.setattr(antarctic, 'SubscriptionService', lambda: SimpleNamespace(get_api_client=panel_client))
    create_customer = AsyncMock(return_value=User(promo_group_id=1))
    monkeypatch.setattr(antarctic, 'create_user_by_oauth', create_customer)
    saved = []
    db = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite')),
        scalar=AsyncMock(side_effect=[order, None]),
        get=AsyncMock(return_value=tariff),
        add=saved.append,
        commit=AsyncMock(),
    )
    await antarctic._deliver(db, order)
    await antarctic._deliver(db, order)

    panel.create_user.assert_awaited_once()
    create_customer.assert_awaited_once()
    parameters = panel.create_user.await_args.kwargs
    assert parameters['active_internal_squads'] == [standard, special]
    assert parameters['traffic_limit_bytes'] == 0
    (subscription,) = saved
    assert subscription.tariff_id == 3
    assert subscription.traffic_limit_gb == 10
    assert subscription.metered_traffic_baseline_bytes == 25
    assert subscription.user.remnawave_uuid == remna_user.uuid
    assert subscription.user.promo_group_id == 1
    assert subscription.end_date == order.expires_at
    assert order.status == 'delivered'
    assert disable_metered_access(subscription)
    assert subscription.connected_squads == [standard]


@pytest.mark.asyncio
async def test_monthly_checkout_validates_payment_and_issues_subscription_once(monkeypatch):
    app = FastAPI()
    app.include_router(antarctic.router)
    owner = 'test-app:0123456789abcdef'
    actor = [owner]
    operation = str(uuid4())
    internal_squad = str(uuid4())
    secret = 'test-secret'
    # The default test bootstrap stubs this driver. This test uses real SQLite.
    if not hasattr(sys.modules.get('aiosqlite'), 'Connection'):
        monkeypatch.delitem(sys.modules, 'aiosqlite', raising=False)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def db_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[antarctic.get_cabinet_db] = db_override
    app.dependency_overrides[antarctic._owner] = lambda: actor[0]
    monkeypatch.setattr(antarctic, '_wallet_config', dict)
    monkeypatch.setattr(antarctic.settings, 'ANTARCTIC_APP_ID', 'test-app')
    monkeypatch.setattr(antarctic.settings, 'ANTARCTIC_APP_SECRET', secret)
    offer = {
        'amount': '4.25',
        'plan_name': 'Monthly',
        'days': 30,
        'device_limit': 3,
        'plan_config': {
            'squads': [internal_squad],
            'external_squad': None,
            'traffic_bytes': 10 * 1024**3,
            'traffic_strategy': 'NO_RESET',
        },
    }
    monkeypatch.setattr(antarctic, '_offer', AsyncMock(return_value=offer))
    intent = AsyncMock(return_value={'operation_id': operation, 'status': 'pending'})
    monkeypatch.setattr(antarctic, '_intent', intent)
    panel = SimpleNamespace(
        get_user_by_username=AsyncMock(return_value=None),
        create_user=AsyncMock(return_value=SimpleNamespace(subscription_url='https://sub.example/vpn')),
    )

    @asynccontextmanager
    async def panel_client():
        yield panel

    monkeypatch.setattr(antarctic, 'SubscriptionService', lambda: SimpleNamespace(get_api_client=panel_client))

    def migrate(connection):
        migration = import_module('migrations.alembic.versions.0061_add_antarctic_orders')
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    try:
        async with engine.begin() as connection:
            await connection.run_sync(migrate)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            created = await client.post('/antarctic/checkout')
            assert created.status_code == 200
            assert created.json()['operation_id'] == operation
            assert (await client.post('/antarctic/checkout')).json() == created.json()
            intent.assert_awaited_once()
            request = intent.await_args.kwargs['json']
            assert request['data']['amount'] == '4.25'

            async def webhook(amount, signed=True):
                data = {
                    'event': 'intent.approved',
                    'data': {
                        'type': 'pay',
                        'status': 'approved',
                        'operation_id': operation,
                        'reference_id': request['reference_id'],
                        'user_app_login': owner.split(':')[1],
                        'approved_at': datetime.now(UTC).isoformat(),
                        'data': {'amount': amount},
                    },
                }
                raw = json.dumps(data).encode()
                timestamp = str(int(time.time()))
                signature = hmac.digest(
                    secret.encode(), f'{timestamp}.{hashlib.sha256(raw).hexdigest()}'.encode(), 'sha256'
                )
                return await client.post(
                    '/antarctic/webhook',
                    content=raw,
                    headers={
                        'X-Sdk-Webhook-Timestamp': timestamp,
                        'X-Sdk-Webhook-Signature': signature.hex() if signed else '',
                    },
                )

            assert (await webhook('4.25', signed=False)).status_code == 401
            assert (await webhook('1.00')).status_code == 409
            panel.create_user.assert_not_awaited()
            assert (await webhook('4.25')).status_code == 204
            assert (await webhook('4.25')).status_code == 204
            panel.create_user.assert_awaited_once()
            assert panel.create_user.await_args.kwargs['active_internal_squads'] == [internal_squad]
            assert panel.create_user.await_args.kwargs['traffic_limit_bytes'] == 10 * 1024**3
            status = await client.post('/antarctic/status')
            assert status.json()['subscription_url'] == 'https://sub.example/vpn'
            actor[0] = 'test-app:1111111111111111'
            assert (await client.post('/antarctic/status')).json() is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_wallet_session_reuses_accounts_and_credits_topup_once(monkeypatch):
    app = FastAPI()
    app.include_router(antarctic.router)
    owner = 'test-app:0123456789abcdef'
    legacy_owner = 'test-app:1111111111111111'
    legacy_order_id = uuid4()
    operation_id = str(uuid4())
    secret = 'test-secret'
    if not hasattr(sys.modules.get('aiosqlite'), 'Connection'):
        monkeypatch.delitem(sys.modules, 'aiosqlite', raising=False)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def db_override():
        async with sessions() as db:
            yield db

    async def verified_wallet(authorization: str = Header(default='')) -> str:
        identities = {'Bearer new-wallet': owner, 'Bearer legacy-wallet': legacy_owner}
        if authorization not in identities:
            raise HTTPException(401)
        return identities[authorization]

    async def read_cabinet_user(authorization: str = Header(default=''), db=Depends(db_override)):
        claims = antarctic_auth.get_token_payload(authorization.removeprefix('Bearer '), expected_type='access')
        if not claims:
            raise HTTPException(401)
        return await db.get(User, int(claims['sub']))

    antarctic_auth = import_module('app.cabinet.routes.auth')
    app.dependency_overrides[antarctic.get_cabinet_db] = db_override
    app.dependency_overrides[antarctic._owner] = verified_wallet
    app.dependency_overrides[antarctic.get_current_cabinet_user] = read_cabinet_user
    monkeypatch.setattr(antarctic, '_owner', verified_wallet)
    monkeypatch.setattr(antarctic, '_wallet_config', dict)
    monkeypatch.setattr(antarctic.settings, 'ANTARCTIC_APP_ID', 'test-app')
    monkeypatch.setattr(antarctic.settings, 'ANTARCTIC_APP_SECRET', secret)
    monkeypatch.setattr(antarctic.currency_converter, 'get_usd_to_rub_rate', AsyncMock(return_value=90))
    side_effects = AsyncMock()
    monkeypatch.setattr(antarctic, 'emit_transaction_side_effects', side_effects)
    monkeypatch.setattr(import_module('app.services.event_emitter').event_emitter, 'emit', AsyncMock())
    provider_state = {'status': 'pending'}
    intent_bodies = []

    async def provider(method, suffix='', **kwargs):
        if method == 'POST':
            intent_bodies.append(kwargs['json'])
            return {'operation_id': operation_id}
        assert suffix == f'/{operation_id}'
        return intent_bodies[-1] | provider_state | {'operation_id': operation_id}

    monkeypatch.setattr(antarctic, '_intent', provider)

    try:
        async with engine.begin() as connection:

            def migrate(sync_conn):
                names = (
                    'promo_groups',
                    'server_squads',
                    'server_squad_promo_groups',
                    'users',
                    'tariffs',
                    'subscriptions',
                    'transactions',
                    'cabinet_refresh_tokens',
                    'user_roles',
                )
                Base.metadata.create_all(sync_conn, tables=[Base.metadata.tables[name] for name in names])
                with Operations.context(MigrationContext.configure(sync_conn)):
                    import_module('migrations.alembic.versions.0061_add_antarctic_orders').upgrade()
                    import_module('migrations.alembic.versions.0062_add_antarctic_cabinet').upgrade()

            await connection.run_sync(migrate)
        async with sessions() as db:
            legacy = await antarctic.create_user_by_oauth(
                db, 'antarctic', str(legacy_order_id), username='aw_' + legacy_order_id.hex[:24]
            )
            db.add(
                AntarcticOrder(
                    id=str(legacy_order_id),
                    owner=legacy_owner,
                    amount='2.00',
                    plan_name='Monthly',
                    days=30,
                    device_limit=2,
                    plan_config={},
                    status='delivered',
                    created_at=datetime.now(UTC),
                    expires_at=datetime(2025, 1, 1, tzinfo=UTC),
                )
            )
            legacy_id = legacy.id
            await db.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.get('/antarctic/bootstrap')).json()['min_amount_kopeks'] == 1000
            assert (await client.post('/antarctic/session')).status_code == 401
            session = await client.post('/antarctic/session', headers={'Authorization': 'Bearer new-wallet'})
            assert session.status_code == 200, session.text
            user = session.json()['user']
            assert user['balance_kopeks'] == 0
            assert user['id'] != legacy_id
            again = await client.post('/antarctic/session', headers={'Authorization': 'Bearer new-wallet'})
            assert again.json()['user']['id'] == user['id']
            legacy_session = await client.post('/antarctic/session', headers={'Authorization': 'Bearer legacy-wallet'})
            assert legacy_session.json()['user']['id'] == legacy_id

            authorization = {'Authorization': 'Bearer ' + session.json()['access_token']}
            wallet_headers = authorization | {'X-Antarctic-Token': 'new-wallet'}
            path = '/antarctic/balance/topups'
            amount_kopeks = {'amount_kopeks': 18000}
            assert (await client.post(path, json=amount_kopeks, headers=authorization)).status_code == 401
            assert (
                await client.post(
                    path, json=amount_kopeks, headers=authorization | {'X-Antarctic-Token': 'legacy-wallet'}
                )
            ).status_code == 403
            assert (await client.post(path, json={'amount_kopeks': -1}, headers=wallet_headers)).status_code == 422
            assert not intent_bodies
            created = await client.post(path, json=amount_kopeks, headers=wallet_headers)
            assert created.status_code == 200, created.text
            assert created.json()['status'] == 'pending'
            assert (await client.post(path, json=amount_kopeks, headers=wallet_headers)).json() == created.json()
            assert len(intent_bodies) == 1
            notice = intent_bodies[0] | {'operation_id': operation_id, 'status': 'approved'}
            assert notice['data']['amount'] == '2.00'

            async def webhook(data):
                raw = json.dumps({'event': 'intent.approved', 'data': data}).encode()
                timestamp = str(int(time.time()))
                signature = hmac.digest(
                    secret.encode(), f'{timestamp}.{hashlib.sha256(raw).hexdigest()}'.encode(), 'sha256'
                ).hex()
                return await client.post(
                    '/antarctic/webhook',
                    content=raw,
                    headers={
                        'X-Sdk-Webhook-Timestamp': timestamp,
                        'X-Sdk-Webhook-Signature': signature,
                    },
                )

            assert (await webhook(notice | {'data': {'amount': '0.99'}})).status_code == 409
            status_path = f'{path}/{created.json()["id"]}'
            legacy_headers = {
                'Authorization': 'Bearer ' + legacy_session.json()['access_token'],
                'X-Antarctic-Token': 'legacy-wallet',
            }
            assert (await client.get(status_path, headers=legacy_headers)).status_code == 404
            provider_state['status'] = 'approved'
            assert (await client.get(status_path, headers=wallet_headers)).json()['status'] == 'credited'
            assert (await webhook(notice)).status_code == 204
            assert (await webhook(notice)).status_code == 204
            side_effects.assert_awaited_once()
            async with sessions() as db:
                assert (await db.get(User, user['id'])).balance_kopeks == 18000
                assert (await db.get(AntarcticAccount, owner)).user_id == user['id']
                assert await db.scalar(select(func.count()).select_from(Subscription)) == 0
                (transaction,) = await db.scalars(select(Transaction))
                assert (transaction.payment_method, transaction.external_id) == ('antarctic', operation_id)
    finally:
        await engine.dispose()
