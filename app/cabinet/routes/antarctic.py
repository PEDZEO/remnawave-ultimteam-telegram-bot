"""Fixed-price Antarctic Wallet checkout and RemnaWave delivery."""

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import jwt
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
from app.database.crud.user import create_user_by_oauth
from app.database.models import (
    AntarcticAccount,
    AntarcticOrder,
    AntarcticTopUp,
    PaymentMethod,
    Subscription,
    SubscriptionStatus,
    Tariff,
    TransactionType,
    User,
)
from app.external.remnawave_api import RemnaWaveAPIError, TrafficLimitStrategy
from app.services.metered_traffic_policy import (
    build_subscription_squads,
    is_metered_traffic_enabled,
    reset_metered_cycle,
)
from app.services.subscription_service import SubscriptionService, get_traffic_reset_strategy
from app.utils.currency_converter import currency_converter

from ..dependencies import get_cabinet_db, get_current_cabinet_user
from ..schemas.auth import AuthResponse
from .auth import _create_auth_response, _store_refresh_token


router = APIRouter(prefix='/antarctic', tags=['Antarctic Wallet'])
logger = structlog.get_logger(__name__)
INTENTS = '/api/apps/v1/intents'
PLAN_DAYS = 30
TOPUP_MIN = 1_000
TOPUP_MAX = 1_000_000
TOPUP_REUSE_WINDOW = timedelta(minutes=30)


class WalletTopUpRequest(BaseModel):
    amount_kopeks: int = Field(ge=TOPUP_MIN, le=TOPUP_MAX, strict=True)


def _https_origin(value: str) -> bool:
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return bool(
        parts.scheme == 'https' and parts.hostname and value == f'https://{parts.netloc}' and not parts.username
    )


def _wallet_config() -> dict:
    origins = settings.ANTARCTIC_WALLET_ORIGINS.split()
    if not (
        re.fullmatch(r'[A-Za-z0-9_-]{1,40}', settings.ANTARCTIC_APP_ID)
        and settings.ANTARCTIC_APP_SECRET
        and _https_origin(settings.ANTARCTIC_API_BASE)
        and origins
        and all(map(_https_origin, origins))
        and settings.REMNAWAVE_API_URL
        and settings.REMNAWAVE_API_KEY
    ):
        raise HTTPException(503, 'Antarctic checkout is unavailable')
    return {
        'app_id': settings.ANTARCTIC_APP_ID,
        'origins': origins,
    }


async def _offer(db: AsyncSession) -> dict:
    query = select(Tariff).where(Tariff.is_active.is_(True), Tariff.is_daily.is_(False))
    if settings.ANTARCTIC_TARIFF_ID is not None:
        query = query.where(Tariff.id == settings.ANTARCTIC_TARIFF_ID)
    tariffs = [tariff for tariff in await db.scalars(query) if (tariff.get_price_for_period(PLAN_DAYS) or 0) > 0]
    if len(tariffs) != 1:
        raise HTTPException(503, 'Select one active monthly tariff for Antarctic')
    tariff = tariffs[0]
    if not tariff.allowed_squads or tariff.server_traffic_limits:
        raise HTTPException(503, 'Monthly tariff requires compatible RemnaWave limits')
    if tariff.special_servers_enabled and not is_metered_traffic_enabled():
        raise HTTPException(503, 'Special servers are unavailable')
    rate = Decimal(str(await currency_converter.get_usd_to_rub_rate()))
    if not rate.is_finite() or rate <= 0:
        raise HTTPException(503, 'Currency conversion is unavailable')
    price = (Decimal(tariff.get_price_for_period(PLAN_DAYS)) / (rate * 100)).quantize(Decimal('0.01'))
    if price <= 0:
        raise HTTPException(503, 'Invalid monthly tariff price')
    return {
        'amount': str(price),
        'plan_name': tariff.name,
        'days': PLAN_DAYS,
        'device_limit': tariff.device_limit,
        'plan_config': {
            'metered_tariff_id': tariff.id if tariff.special_servers_enabled else None,
            'squads': tariff.allowed_squads,
            'external_squad': tariff.external_squad_uuid,
            'traffic_bytes': tariff.traffic_limit_gb * 1024**3,
            'traffic_strategy': get_traffic_reset_strategy(tariff).value,
        },
    }


async def _owner(authorization: str = Header(default='')) -> str:
    _wallet_config()
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not token or len(token) > 8192:
        raise HTTPException(401, 'Wallet authorization required')
    try:
        header = jwt.get_unverified_header(token)
        if header.get('alg') not in ('RS256', 'ES256', 'EdDSA') or not header.get('kid'):
            raise jwt.InvalidTokenError
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(f'{settings.ANTARCTIC_API_BASE}/api/v2/sdk/jwks')
            response.raise_for_status()
        key = next(jwk for jwk in response.json()['keys'] if jwk.get('kid') == header['kid'])
        signing_key = jwt.PyJWK.from_dict(key)
        if signing_key.algorithm_name != header['alg']:
            raise jwt.InvalidTokenError
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=[header['alg']],
            issuer='aw',
            audience=settings.ANTARCTIC_APP_ID,
            options={'require': ['exp', 'iss', 'aud', 'sub']},
        )
        if not re.fullmatch(r'[0-9a-f]{16}', claims['sub']):
            raise jwt.InvalidTokenError
    except httpx.HTTPError as exc:
        raise HTTPException(502, 'Wallet authorization unavailable') from exc
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, StopIteration) as exc:
        raise HTTPException(401, 'Invalid wallet session') from exc
    return f'{settings.ANTARCTIC_APP_ID}:{claims["sub"]}'


async def _intent(method: str, suffix: str = '', **kwargs) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.request(
                method,
                f'{settings.ANTARCTIC_API_BASE}{INTENTS}{suffix}',
                headers={
                    'X-AW-App-Id': settings.ANTARCTIC_APP_ID,
                    'Authorization': f'Bearer {settings.ANTARCTIC_APP_SECRET}',
                },
                **kwargs,
            )
        if method == 'POST' and response.status_code == 409:
            return await _intent('GET', f'/{kwargs["json"]["reference_id"]}')
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError
        nested = payload.get('data')
        return nested if isinstance(nested, dict) and ('operation_id' in nested or 'operationId' in nested) else payload
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, 'Wallet payment service unavailable') from exc


def _order_response(order: AntarcticOrder | None) -> dict | None:
    if order is None:
        return None
    return {
        'status': order.status,
        'operation_id': order.operation_id,
        'subscription_url': order.subscription_url,
        'expires_at': order.expires_at,
        'amount': order.amount,
        'plan_name': order.plan_name,
        'days': order.days,
        'device_limit': order.device_limit,
    }


async def _latest(db: AsyncSession, owner: str) -> AntarcticOrder | None:
    return await db.scalar(
        select(AntarcticOrder)
        .where(AntarcticOrder.owner == owner)
        .order_by(AntarcticOrder.created_at.desc(), AntarcticOrder.id.desc())
        .limit(1)
    )


async def _lock_wallet_owner(db: AsyncSession, owner: str) -> None:
    if db.get_bind().dialect.name == 'postgresql':
        lock_id = int.from_bytes(hashlib.sha256(f'antarctic:{owner}'.encode()).digest()[:8], 'big', signed=True)
        await db.execute(text('SELECT pg_advisory_xact_lock(:lock_id)'), {'lock_id': lock_id})


async def _account_user(db: AsyncSession, owner: str, *, lock: bool = False) -> User | None:
    query = select(User).join(AntarcticAccount).where(AntarcticAccount.owner == owner)
    return await db.scalar(query.with_for_update(of=User) if lock else query)


async def _wallet_user(db: AsyncSession, owner: str) -> User:
    user = await _account_user(db, owner)
    if user is None:
        await _lock_wallet_owner(db, owner)
        user = await _account_user(db, owner)
    if user is None:
        # The previous checkout created a cabinet user per delivered order. Keep
        # that user's subscription and history, even if the subscription expired.
        order_ids = await db.scalars(
            select(AntarcticOrder.id)
            .where(AntarcticOrder.owner == owner, AntarcticOrder.status == 'delivered')
            .order_by(AntarcticOrder.created_at.desc(), AntarcticOrder.id.desc())
        )
        for order_id in order_ids:
            user = await db.scalar(
                select(User).where(User.auth_type == 'antarctic', User.username == 'aw_' + UUID(order_id).hex[:24])
            )
            if user is not None:
                break
        if user is None:
            username = 'aw_' + uuid5(NAMESPACE_URL, f'antarctic:account:{owner}').hex[:24]
            user = await create_user_by_oauth(
                db, provider='antarctic', provider_id=username, username=username, first_name='Antarctic Wallet'
            )
        db.add(AntarcticAccount(owner=owner, user_id=user.id))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            user = await _account_user(db, owner)
            if user is None:
                raise
    if user.status != 'active':
        raise HTTPException(403, 'Antarctic cabinet account is not active')
    return user


@router.get('/bootstrap')
async def wallet_bootstrap(response: Response) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    return _wallet_config() | {'min_amount_kopeks': TOPUP_MIN, 'max_amount_kopeks': TOPUP_MAX}


@router.post('/session', response_model=AuthResponse)
async def open_cabinet_session(
    response: Response,
    owner: str = Depends(_owner),
    db: AsyncSession = Depends(get_cabinet_db),
) -> AuthResponse:
    response.headers['Cache-Control'] = 'no-store'
    user = await _wallet_user(db, owner)
    auth = await _create_auth_response(user, db)
    await _store_refresh_token(db, user.id, auth.refresh_token, 'Antarctic Wallet')
    return auth


def _closed(order: AntarcticOrder) -> bool:
    return order.status in ('rejected', 'expired', 'failed') or (
        order.status == 'delivered' and order.expires_at <= datetime.now(UTC)
    )


async def _deliver(db: AsyncSession, order: AntarcticOrder) -> None:
    if order.status != 'paid':
        return
    order = await db.scalar(
        select(AntarcticOrder)
        .where(AntarcticOrder.id == order.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None or order.status != 'paid':
        return

    await _lock_wallet_owner(db, order.owner)
    plan = order.plan_config
    tariff_id = plan.get('metered_tariff_id')
    tariff = await db.get(Tariff, tariff_id) if tariff_id is not None else None
    metered_subscription = None
    squads = plan['squads']
    if tariff_id is not None:
        if not (tariff and tariff.special_servers_enabled and is_metered_traffic_enabled()):
            raise HTTPException(503, 'Special servers are unavailable')
        metered_subscription = Subscription(
            tariff_id=tariff_id,
            status=SubscriptionStatus.ACTIVE.value,
            is_trial=False,
            start_date=order.expires_at - timedelta(days=order.days),
            end_date=order.expires_at,
            traffic_limit_gb=plan['traffic_bytes'] // 1024**3,
            device_limit=order.device_limit,
            connected_squads=squads,
            autopay_enabled=False,
        )
        squads = build_subscription_squads(metered_subscription, tariff=tariff)

    username = 'aw_' + UUID(order.id).hex[:24]
    try:
        async with SubscriptionService().get_api_client() as api:
            user = await api.get_user_by_username(username)
            if user is None:
                user = await api.create_user(
                    username=username,
                    expire_at=order.expires_at,
                    hwid_device_limit=order.device_limit,
                    active_internal_squads=squads,
                    external_squad_uuid=plan['external_squad'],
                    traffic_limit_bytes=0 if metered_subscription is not None else plan['traffic_bytes'],
                    traffic_limit_strategy=(
                        TrafficLimitStrategy.NO_RESET
                        if metered_subscription is not None
                        else TrafficLimitStrategy(plan['traffic_strategy'])
                    ),
                    enforce_native_traffic_limit=metered_subscription is None,
                    description=f'Antarctic Wallet order {order.id}',
                )
    except (RemnaWaveAPIError, httpx.HTTPError) as exc:
        raise HTTPException(503, 'Subscription delivery will be retried') from exc
    subscription = urlsplit(user.subscription_url or '')
    if not subscription.hostname or subscription.scheme != 'https':
        raise HTTPException(503, 'RemnaWave subscription URL is unavailable')
    if metered_subscription is not None:
        reset_metered_cycle(metered_subscription, panel_counter_bytes=user.used_traffic_bytes, tariff=tariff)
        account = await _account_user(db, order.owner, lock=True)
        if (
            account is not None
            and account.remnawave_uuid is None
            and not await db.scalar(select(Subscription.id).where(Subscription.user_id == account.id).limit(1))
        ):
            customer = account
        else:
            customer = await create_user_by_oauth(
                db, provider='antarctic', provider_id=order.id, username=username, first_name='Antarctic Wallet'
            )
        customer.has_had_paid_subscription = True
        customer.remnawave_uuid = user.uuid
        metered_subscription.user = customer
        metered_subscription.remnawave_short_uuid = user.short_uuid
        metered_subscription.subscription_url = user.subscription_url
        metered_subscription.subscription_crypto_link = user.happ_crypto_link
        db.add(metered_subscription)
    order.subscription_url = user.subscription_url
    order.status = 'delivered'
    await db.commit()


def _matches_payment(order: AntarcticOrder | AntarcticTopUp, data: dict) -> bool:
    try:
        return (
            data['type'] == 'pay'
            and data['reference_id'] == order.id
            and data['user_app_login'] == order.owner.split(':', 1)[1]
            and Decimal(str(data['data']['amount'])) == Decimal(order.amount)
        )
    except (KeyError, TypeError, InvalidOperation):
        return False


async def _settle(db: AsyncSession, order: AntarcticOrder, data: dict) -> None:
    state = data.get('status')
    try:
        operation_id = str(UUID(data.get('operation_id') or data.get('operationId')))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(409, 'Invalid payment operation') from None
    if not _matches_payment(order, data) or order.operation_id not in (None, operation_id):
        raise HTTPException(409, 'Payment does not match order')
    if state == 'approved':
        try:
            approved_at = datetime.fromisoformat(data['approved_at'])
            if approved_at.utcoffset() is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise HTTPException(409, 'Invalid approval time') from None
        changes = {'status': 'paid', 'expires_at': approved_at.astimezone(UTC) + timedelta(days=order.days)}
    elif state in ('rejected', 'expired', 'failed'):
        changes = {'status': state}
    else:
        return
    await db.execute(
        update(AntarcticOrder)
        .where(
            AntarcticOrder.id == order.id,
            AntarcticOrder.status == 'pending',
        )
        .values(operation_id=operation_id, **changes)
    )
    await db.commit()
    await db.refresh(order)
    await _deliver(db, order)


async def _payment_owner(
    x_antarctic_token: str = Header(default=''),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> str:
    owner = await _owner(f'Bearer {x_antarctic_token}')
    if await db.scalar(select(AntarcticAccount.user_id).where(AntarcticAccount.owner == owner)) != user.id:
        raise HTTPException(403, 'Wallet does not match the cabinet account')
    return owner


def _topup_response(order: AntarcticTopUp) -> dict:
    return {'id': order.id, 'operation_id': order.operation_id, 'status': order.status}


def _operation_id(data: dict) -> str:
    try:
        return str(UUID(data.get('operation_id') or data.get('operationId')))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(502, 'Invalid wallet operation') from None


async def _settle_topup(db: AsyncSession, order: AntarcticTopUp, data: dict) -> None:
    operation_id = _operation_id(data)
    if not _matches_payment(order, data) or order.operation_id not in (None, operation_id):
        raise HTTPException(409, 'Payment does not match the top-up')

    state = data.get('status')
    if state not in ('approved', 'rejected', 'expired', 'failed'):
        return
    result = await db.execute(
        update(AntarcticTopUp)
        .where(
            AntarcticTopUp.id == order.id,
            AntarcticTopUp.status == 'pending',
            (AntarcticTopUp.operation_id == operation_id) | AntarcticTopUp.operation_id.is_(None),
        )
        .values(status='credited' if state == 'approved' else state, operation_id=operation_id)
        .returning(AntarcticTopUp.id)
    )
    if result.scalar_one_or_none() is None or state != 'approved':
        await db.commit()
        return

    # The pending → credited transition, balance and ledger entry commit together.
    # A status poll and the provider's signed webhook may both try to settle.
    user_id = order.user_id
    amount = order.amount_kopeks
    result = await db.execute(
        update(User)
        .where(
            User.id == user_id,
            User.id == select(AntarcticAccount.user_id).where(AntarcticAccount.owner == order.owner).scalar_subquery(),
        )
        .values(balance_kopeks=User.balance_kopeks + amount, updated_at=datetime.now(UTC))
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(409, 'Cabinet account for this payment no longer exists')
    description = 'Пополнение через Antarctic Wallet'
    transaction = await create_transaction(
        db,
        user_id,
        TransactionType.DEPOSIT,
        amount,
        description,
        PaymentMethod.ANTARCTIC,
        operation_id,
        commit=False,
    )
    await db.commit()

    try:
        await emit_transaction_side_effects(
            db,
            transaction,
            amount_kopeks=amount,
            user_id=user_id,
            type=TransactionType.DEPOSIT,
            payment_method=PaymentMethod.ANTARCTIC,
            external_id=operation_id,
            description=description,
        )
    except Exception:
        logger.exception('Antarctic deposit follow-up failed', user_id=user_id)
        await db.rollback()


async def _refresh_topup(db: AsyncSession, order: AntarcticTopUp) -> None:
    if order.status != 'pending' or not order.operation_id:
        return
    data = await _intent('GET', f'/{order.operation_id}')
    if data.get('status') in ('approved', 'rejected', 'expired', 'failed'):
        await _settle_topup(db, order, data)
        await db.refresh(order)


@router.post('/balance/topups')
async def create_wallet_topup(
    body: WalletTopUpRequest,
    response: Response,
    owner: str = Depends(_payment_owner),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    if user.restriction_topup:
        raise HTTPException(403, 'Balance top-up is restricted for this account')
    now = datetime.now(UTC)
    await _lock_wallet_owner(db, owner)
    order = await db.scalar(
        select(AntarcticTopUp)
        .where(
            AntarcticTopUp.owner == owner,
            AntarcticTopUp.user_id == user.id,
            AntarcticTopUp.status == 'pending',
            AntarcticTopUp.amount_kopeks == body.amount_kopeks,
            AntarcticTopUp.created_at > now - TOPUP_REUSE_WINDOW,
        )
        .order_by(AntarcticTopUp.created_at.desc())
        .limit(1)
    )
    if order is None:
        rate = Decimal(str(await currency_converter.get_usd_to_rub_rate()))
        if not rate.is_finite() or rate <= 0:
            raise HTTPException(503, 'Currency conversion is unavailable')
        amount = (Decimal(body.amount_kopeks) / (rate * 100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if amount <= 0:
            raise HTTPException(503, 'Invalid wallet top-up amount')
        order = AntarcticTopUp(
            id=str(uuid4()),
            owner=owner,
            user_id=user.id,
            amount_kopeks=body.amount_kopeks,
            amount=str(amount),
            status='pending',
            created_at=now,
        )
        db.add(order)
    await db.commit()

    if order.operation_id is None:
        data = await _intent(
            'POST',
            json={
                'type': 'pay',
                'user_app_login': owner.split(':', 1)[1],
                'reference_id': order.id,
                'data': {'amount': order.amount},
            },
        )
        await db.execute(
            update(AntarcticTopUp)
            .where(AntarcticTopUp.id == order.id, AntarcticTopUp.operation_id.is_(None))
            .values(operation_id=_operation_id(data))
        )
        await db.commit()
        await db.refresh(order)
    else:
        await _refresh_topup(db, order)
    return _topup_response(order)


@router.get('/balance/topups/{topup_id}')
async def wallet_topup_status(
    topup_id: UUID,
    response: Response,
    owner: str = Depends(_payment_owner),
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    order = await db.get(AntarcticTopUp, str(topup_id))
    if order is None or (order.owner, order.user_id) != (owner, user.id):
        raise HTTPException(404, 'Top-up not found')
    await _refresh_topup(db, order)
    return _topup_response(order)


@router.get('/config')
async def checkout_config(response: Response, db: AsyncSession = Depends(get_cabinet_db)) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    return _wallet_config() | {key: value for key, value in (await _offer(db)).items() if key != 'plan_config'}


@router.post('/status')
async def checkout_status(
    response: Response,
    owner: str = Depends(_owner),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict | None:
    response.headers['Cache-Control'] = 'no-store'
    order = await _latest(db, owner)
    if order and order.status == 'pending' and order.operation_id:
        data = await _intent('GET', f'/{order.operation_id}')
        if data.get('status') in ('approved', 'rejected', 'expired', 'failed'):
            await _settle(db, order, data)
    if order and order.status == 'paid':
        await _deliver(db, order)
    return _order_response(order)


@router.post('/checkout')
async def checkout(
    response: Response,
    owner: str = Depends(_owner),
    db: AsyncSession = Depends(get_cabinet_db),
) -> dict:
    response.headers['Cache-Control'] = 'no-store'
    order = await _latest(db, owner)
    if order is None or _closed(order):
        reference = str(uuid5(NAMESPACE_URL, f'antarctic:{owner}:{order.id if order else "first"}'))
        order = AntarcticOrder(
            id=reference,
            owner=owner,
            status='pending',
            created_at=datetime.now(UTC),
            **await _offer(db),
        )
        db.add(order)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            order = await db.get(AntarcticOrder, reference)
            if order is None:
                raise

    if order.status == 'pending' and not order.operation_id:
        data = await _intent(
            'POST',
            json={
                'type': 'pay',
                'user_app_login': owner.split(':', 1)[1],
                'reference_id': order.id,
                'data': {'amount': order.amount},
            },
        )
        try:
            operation_id = str(UUID(data.get('operationId') or data.get('operation_id')))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(502, 'Wallet did not return a payment operation') from None
        await db.execute(
            update(AntarcticOrder)
            .where(
                AntarcticOrder.id == order.id,
                AntarcticOrder.operation_id.is_(None),
            )
            .values(operation_id=operation_id)
        )
        await db.commit()
        await db.refresh(order)
    return _order_response(order)


def _valid_signature(raw: bytes, timestamp: str, signature: str, secret: str) -> bool:
    if not re.fullmatch(r'[0-9]{1,12}', timestamp) or abs(time.time() - int(timestamp)) > 300:
        return False
    message = f'{timestamp}.{hashlib.sha256(raw).hexdigest()}'.encode()
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(re.fullmatch(r'[a-f0-9]{64}', signature) and hmac.compare_digest(expected, signature))


@router.post('/webhook', status_code=204)
async def wallet_webhook(request: Request, db: AsyncSession = Depends(get_cabinet_db)) -> Response:
    _wallet_config()
    raw = await request.body()
    if not _valid_signature(
        raw,
        request.headers.get('X-Sdk-Webhook-Timestamp', ''),
        request.headers.get('X-Sdk-Webhook-Signature', ''),
        settings.ANTARCTIC_APP_SECRET,
    ):
        raise HTTPException(401, 'Invalid wallet webhook signature')
    try:
        payload = json.loads(raw)
        expected_status = {'intent.approved': 'approved', 'intent.rejected': 'rejected'}.get(payload['event'])
        if expected_status is None:
            return Response(status_code=204)
        data = payload['data']
        if data['status'] != expected_status:
            raise ValueError
        order_id = str(UUID(data['reference_id']))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(400, 'Invalid wallet event') from exc
    order = await db.get(AntarcticOrder, order_id)
    if order is not None and order.owner.startswith(f'{settings.ANTARCTIC_APP_ID}:'):
        await _settle(db, order, data)
    elif order is None:
        topup = await db.get(AntarcticTopUp, order_id)
        if topup is not None and topup.owner.startswith(f'{settings.ANTARCTIC_APP_ID}:'):
            await _settle_topup(db, topup, data)
    return Response(status_code=204)
