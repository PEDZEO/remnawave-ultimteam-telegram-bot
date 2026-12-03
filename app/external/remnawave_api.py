import asyncio
import base64
import json
import ssl
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any
from urllib.parse import urlparse

import aiohttp
import structlog

from app.config import settings
from app.services.metered_traffic_policy import extract_squad_uuids, is_metered_traffic_enabled


logger = structlog.get_logger(__name__)


_HAPP_CRYPTO_V5_DEEP_LINK = 'happ://crypt5/'
_HAPP_CRYPTO_V5_ENDPOINT = 'https://crypto.happ.su/api-v2.php'


class UserStatus(Enum):
    ACTIVE = 'ACTIVE'
    DISABLED = 'DISABLED'
    LIMITED = 'LIMITED'
    EXPIRED = 'EXPIRED'


class TrafficLimitStrategy(Enum):
    NO_RESET = 'NO_RESET'
    DAY = 'DAY'
    WEEK = 'WEEK'
    MONTH = 'MONTH'
    MONTH_ROLLING = 'MONTH_ROLLING'


@dataclass
class UserTraffic:
    """Данные о трафике пользователя (новая структура API)"""

    used_traffic_bytes: int
    lifetime_used_traffic_bytes: int
    online_at: datetime | None = None
    first_connected_at: datetime | None = None
    last_connected_node_uuid: str | None = None


@dataclass
class RemnaWaveUser:
    uuid: str
    short_uuid: str
    username: str
    status: UserStatus
    traffic_limit_bytes: int
    traffic_limit_strategy: TrafficLimitStrategy
    expire_at: datetime
    telegram_id: int | None
    email: str | None
    hwid_device_limit: int | None
    description: str | None
    tag: str | None
    subscription_url: str
    active_internal_squads: list[dict[str, str]]
    created_at: datetime
    updated_at: datetime
    user_traffic: UserTraffic | None = None
    sub_last_user_agent: str | None = None
    sub_last_opened_at: datetime | None = None
    sub_revoked_at: datetime | None = None
    last_traffic_reset_at: datetime | None = None
    trojan_password: str | None = None
    vless_uuid: str | None = None
    ss_password: str | None = None
    last_triggered_threshold: int = 0
    happ_link: str | None = None
    happ_crypto_link: str | None = None
    external_squad_uuid: str | None = None
    id: int | None = None

    @property
    def used_traffic_bytes(self) -> int:
        """Обратная совместимость: получение used_traffic_bytes из user_traffic"""
        if self.user_traffic:
            return self.user_traffic.used_traffic_bytes
        return 0

    @property
    def lifetime_used_traffic_bytes(self) -> int:
        """Обратная совместимость: получение lifetime_used_traffic_bytes из user_traffic"""
        if self.user_traffic:
            return self.user_traffic.lifetime_used_traffic_bytes
        return 0

    @property
    def online_at(self) -> datetime | None:
        """Обратная совместимость: получение online_at из user_traffic"""
        if self.user_traffic:
            return self.user_traffic.online_at
        return None

    @property
    def first_connected_at(self) -> datetime | None:
        """Обратная совместимость: получение first_connected_at из user_traffic"""
        if self.user_traffic:
            return self.user_traffic.first_connected_at
        return None


@dataclass
class RemnaWaveInbound:
    """Структура inbound для Internal Squad"""

    uuid: str
    profile_uuid: str
    tag: str
    type: str
    network: str | None = None
    security: str | None = None
    port: int | None = None
    raw_inbound: Any | None = None


@dataclass
class RemnaWaveInternalSquad:
    uuid: str
    name: str
    members_count: int
    inbounds_count: int
    inbounds: list[RemnaWaveInbound]
    view_position: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class RemnaWaveAccessibleNode:
    """Доступная нода для Internal Squad"""

    uuid: str
    node_name: str
    country_code: str
    config_profile_uuid: str
    config_profile_name: str
    active_inbounds: list[str]


@dataclass
class RemnaWaveNode:
    uuid: str
    name: str
    address: str
    country_code: str
    is_connected: bool
    is_disabled: bool
    users_online: int | None
    traffic_used_bytes: int | None
    traffic_limit_bytes: int | None
    port: int | None = None
    is_connecting: bool = False
    xray_version: str | None = None
    node_version: str | None = None
    view_position: int = 0
    tags: list[str] | None = None
    # Новые поля API
    last_status_change: datetime | None = None
    last_status_message: str | None = None
    xray_uptime: int | float | str | None = None
    is_traffic_tracking_active: bool = False
    traffic_reset_day: int | None = None
    notify_percent: int | None = None
    consumption_multiplier: float = 1.0
    node_consumption_multiplier: float = 1.0
    note: str | None = None
    proxy_url: str | None = None
    cpu_count: int | None = None
    cpu_model: str | None = None
    total_ram: int | str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    provider_uuid: str | None = None

    @property
    def is_node_online(self) -> bool:
        """Обратная совместимость: is_node_online = is_connected"""
        return self.is_connected

    @property
    def is_xray_running(self) -> bool:
        """Обратная совместимость: xray работает если нода подключена"""
        return self.is_connected


@dataclass
class SubscriptionInfo:
    is_found: bool
    user: dict[str, Any] | None
    links: list[str]
    ss_conf_links: dict[str, str]
    subscription_url: str
    happ: dict[str, str] | None
    happ_link: str | None = None
    happ_crypto_link: str | None = None


@dataclass
class SubscriptionPageConfig:
    """Конфигурация страницы подписки"""

    uuid: str
    name: str
    view_position: int
    config: dict[str, Any] | None = None


@dataclass
class RemnaWaveExternalSquad:
    """Структура External Squad"""

    uuid: str
    name: str
    view_position: int
    members_count: int
    templates: list[dict[str, str]]
    subscription_settings: dict[str, Any] | None = None
    host_overrides: dict[str, Any] | None = None
    response_headers: dict[str, str] | None = None
    response_headers_remove: list[str] | None = None
    hwid_settings: dict[str, Any] | None = None
    custom_remarks: dict[str, Any] | None = None
    subpage_config_uuid: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class RemnaWaveAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None, response_data: dict[Any, Any] | None = None):
        self.message = message
        self.status_code = status_code
        self.response_data = response_data
        super().__init__(self.message)


def _int_from_api_number(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _is_numeric_identifier(value: str | int) -> bool:
    return str(value).strip().isdigit()


def _normalize_stats_date(value: str) -> str:
    """Remnawave 3.x accepts dates, while 2.x also accepted ISO datetimes."""
    return value[:10] if len(value) >= 10 else value


def _delete_succeeded(response: dict[str, Any]) -> bool:
    payload = response.get('response')
    if payload is None:
        return True
    if isinstance(payload, bool):
        return payload
    if isinstance(payload, dict):
        return bool(payload.get('isDeleted', True))
    return True


def _event_succeeded(response: dict[str, Any]) -> bool:
    payload = response.get('response')
    if payload is None:
        return True
    if isinstance(payload, bool):
        return payload
    if isinstance(payload, dict):
        return bool(payload.get('eventSent', True))
    return True


class RemnaWaveAPI:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        secret_key: str | None = None,
        username: str | None = None,
        password: str | None = None,
        caddy_token: str | None = None,
        auth_type: str = 'api_key',
    ):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.secret_key = secret_key
        self.username = username
        self.password = password
        self.caddy_token = caddy_token
        self.auth_type = auth_type.lower() if auth_type else 'api_key'
        self.session: aiohttp.ClientSession | None = None
        self.authenticated = False

    @staticmethod
    def _normalize_mutable_user_status(
        status: UserStatus | str | None, *, allow_none: bool = False
    ) -> UserStatus | None:
        """
        RemnaWave now allows mutating only ACTIVE/DISABLED via create/update APIs.
        EXPIRED/LIMITED are panel-managed states and must be mapped to DISABLED.
        """
        if status is None:
            return None if allow_none else UserStatus.ACTIVE

        if isinstance(status, UserStatus):
            parsed_status = status
        elif isinstance(status, str):
            normalized = status.strip().upper()
            try:
                parsed_status = UserStatus(normalized)
            except ValueError:
                logger.warning('Unknown mutable user status provided, fallback to DISABLED', status=status)
                return UserStatus.DISABLED
        else:
            logger.warning(
                'Unsupported mutable user status type, fallback to DISABLED', status_type=type(status).__name__
            )
            return UserStatus.DISABLED

        if parsed_status in {UserStatus.ACTIVE, UserStatus.DISABLED}:
            return parsed_status

        logger.warning(
            'Panel-managed status mapped to DISABLED for mutable API call',
            provided_status=parsed_status.value,
        )
        return UserStatus.DISABLED

    def _detect_connection_type(self) -> str:
        parsed = urlparse(self.base_url)

        local_hosts = ['localhost', '127.0.0.1', 'remnawave', 'remnawave-backend', 'app', 'api']

        if parsed.hostname in local_hosts:
            return 'local'

        if parsed.hostname:
            if (
                parsed.hostname.startswith('192.168.')
                or parsed.hostname.startswith('10.')
                or parsed.hostname.startswith('172.')
                or parsed.hostname.endswith('.local')
            ):
                return 'local'

        return 'external'

    def _prepare_auth_headers(self) -> dict[str, str]:
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-Forwarded-Proto': 'https',
            'X-Forwarded-For': '127.0.0.1',
            'X-Real-IP': '127.0.0.1',
        }

        # Caddy авторизация — добавляется поверх основной
        if self.caddy_token:
            # Caddy Security: готовый base64 токен используется как есть
            headers['Authorization'] = f'Basic {self.caddy_token}'
            logger.debug('Используем Caddy Basic Auth')

        # Основная авторизация RemnaWave API
        if self.auth_type == 'basic' and self.username and self.password:
            credentials = f'{self.username}:{self.password}'
            encoded_credentials = base64.b64encode(credentials.encode()).decode()
            headers['X-Api-Key'] = f'Basic {encoded_credentials}'
            logger.debug('Используем Basic Auth в X-Api-Key заголовке')
        elif self.auth_type == 'caddy':
            # Для caddy auth_type основная авторизация уже в Authorization header
            # Но API ключ всё равно нужен для RemnaWave
            if self.api_key:
                headers['X-Api-Key'] = self.api_key
                logger.debug('Используем API ключ для RemnaWave + Caddy авторизацию')
        else:
            # api_key или bearer — стандартный режим
            headers['X-Api-Key'] = self.api_key
            if not self.caddy_token:
                headers['Authorization'] = f'Bearer {self.api_key}'
            logger.debug('Используем API ключ в X-Api-Key заголовке')

        return headers

    async def __aenter__(self):
        conn_type = self._detect_connection_type()

        logger.debug('Подключение к Remnawave: (тип: )', base_url=self.base_url, conn_type=conn_type)

        headers = self._prepare_auth_headers()

        cookies = None
        if self.secret_key:
            if ':' in self.secret_key:
                key_name, key_value = self.secret_key.split(':', 1)
                cookies = {key_name: key_value}
                logger.debug('Используем куки: =***', key_name=key_name)
            else:
                cookies = {self.secret_key: self.secret_key}
                logger.debug('Используем куки: =***', secret_key=self.secret_key)

        connector_kwargs = {}

        if conn_type == 'local':
            logger.debug('Используют локальные заголовки proxy')
            headers.update({'X-Forwarded-Host': 'localhost', 'Host': 'localhost'})

            if self.base_url.startswith('https://'):
                ssl_context = ssl.create_default_context()
                ssl_context.check_hostname = False
                ssl_context.verify_mode = ssl.CERT_NONE
                connector_kwargs['ssl'] = ssl_context
                logger.debug('SSL проверка отключена для локального HTTPS')

        elif conn_type == 'external':
            logger.debug('Используют внешнее подключение с полной SSL проверкой')

        connector = aiohttp.TCPConnector(**connector_kwargs)

        session_kwargs = {
            'timeout': aiohttp.ClientTimeout(total=60, connect=10),
            'headers': headers,
            'connector': connector,
        }

        if cookies:
            session_kwargs['cookies'] = cookies

        self.session = aiohttp.ClientSession(**session_kwargs)
        self.authenticated = True

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()

    async def _make_request(
        self,
        method: str,
        endpoint: str,
        data: dict | None = None,
        params: dict | None = None,
        quiet_statuses: tuple[int, ...] = (),
    ) -> dict:
        if not self.session:
            raise RemnaWaveAPIError('Session not initialized. Use async context manager.')

        url = f'{self.base_url}{endpoint}'
        max_retries = 3
        base_delay = 1.0

        for attempt in range(max_retries + 1):
            try:
                request_json = data or None
                async with self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    json=request_json,
                ) as response:
                    response_text = await response.text()

                    try:
                        response_data = json.loads(response_text) if response_text else {}
                    except json.JSONDecodeError:
                        response_data = {'raw_response': response_text}

                    if response.status == 429 and attempt < max_retries:
                        retry_after = float(response.headers.get('Retry-After', base_delay * (2**attempt)))
                        logger.warning(
                            'Rate limited (429) on , retry / after s',
                            method=method,
                            endpoint=endpoint,
                            attempt=attempt + 1,
                            max_retries=max_retries,
                            retry_after=retry_after,
                        )
                        await asyncio.sleep(retry_after)
                        continue

                    if response.status >= 400:
                        error_message = response_data.get('message', f'HTTP {response.status}')
                        # Downgrade known-harmless 400s to warning (caller handles them as success)
                        error_lower = str(error_message).lower()
                        is_harmless = response.status == 400 and (
                            'already enabled' in error_lower or 'already disabled' in error_lower
                        )
                        if response.status not in quiet_statuses:
                            log = logger.warning if response.status in (502, 503, 504) or is_harmless else logger.error
                            log('API Error %s: %s', response.status, error_message)
                            log('Response: %s', response_text[:500])
                        raise RemnaWaveAPIError(error_message, response.status, response_data)

                    return response_data

            except (aiohttp.ClientError, TimeoutError) as e:
                # A response timeout can leave a mutation applied in the panel.
                retry_safe = method.upper() in {'GET', 'HEAD', 'OPTIONS'} or not isinstance(e, TimeoutError)
                if attempt < max_retries and retry_safe:
                    delay = base_delay * (2**attempt)
                    logger.warning(
                        'Request failed on retry / after s',
                        method=method,
                        endpoint=endpoint,
                        e=e,
                        attempt=attempt + 1,
                        max_retries=max_retries,
                        delay=delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error('Request failed', error=e, method=method, endpoint=endpoint)
                raise RemnaWaveAPIError(f'Request failed: {str(e) or type(e).__name__}') from e

        raise RemnaWaveAPIError(f'Max retries exceeded for {method} {endpoint}')

    async def create_user(
        self,
        username: str,
        expire_at: datetime,
        status: UserStatus = UserStatus.ACTIVE,
        traffic_limit_bytes: int = 0,
        traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET,
        telegram_id: int | None = None,
        email: str | None = None,
        hwid_device_limit: int | None = None,
        description: str | None = None,
        tag: str | None = None,
        active_internal_squads: list[str] | None = None,
        *,
        external_squad_uuid: str | None = None,
        enforce_native_traffic_limit: bool = False,
    ) -> RemnaWaveUser:
        normalized_status = self._normalize_mutable_user_status(status)
        metered = not enforce_native_traffic_limit and is_metered_traffic_enabled()
        data: dict[str, Any] = {
            'username': username,
            'status': (normalized_status or UserStatus.ACTIVE).value,
            'expireAt': expire_at.isoformat(),
            'trafficLimitBytes': 0 if metered else traffic_limit_bytes,
            'trafficLimitStrategy': (TrafficLimitStrategy.NO_RESET.value if metered else traffic_limit_strategy.value),
        }

        if telegram_id:
            data['telegramId'] = telegram_id
        if email:
            data['email'] = email
        if hwid_device_limit is not None:
            data['hwidDeviceLimit'] = hwid_device_limit
        if description:
            data['description'] = description
        if tag:
            data['tag'] = tag
        if active_internal_squads:
            data['activeInternalSquads'] = active_internal_squads
        if external_squad_uuid:
            data['externalSquadUuid'] = external_squad_uuid

        logger.info(
            'POST /api/users payload',
            username=data.get('username'),
            hwidDeviceLimit=data.get('hwidDeviceLimit'),
            status=data.get('status'),
        )
        if active_internal_squads and settings.DEDICATED_SERVERS_ENABLED:
            from app.services.dedicated_server_service import squad_write_guard

            async with squad_write_guard(None, active_internal_squads) as squads:
                data['activeInternalSquads'] = squads
                response = await self._make_request('POST', '/api/users', data)
        else:
            response = await self._make_request('POST', '/api/users', data)
        user = self._parse_user(response['response'])
        logger.info(
            'POST /api/users response',
            uuid=user.uuid,
            response_hwidDeviceLimit=user.hwid_device_limit,
        )
        return user

    async def get_user_by_uuid(self, uuid: str) -> RemnaWaveUser | None:
        try:
            response = await self._make_request('GET', f'/api/users/{uuid}', quiet_statuses=(400, 404))
            user = self._parse_user(response['response'])
            return user
        except RemnaWaveAPIError as e:
            if e.status_code in (400, 404):
                return None
            raise

    async def _get_users_stream(self, **filters: str | int) -> list[RemnaWaveUser]:
        params: dict[str, str | int] = {'size': 100}
        params.update(filters)
        try:
            response = await self._make_request(
                'GET',
                '/api/users/stream',
                params=params,
                quiet_statuses=(404, 405),
            )
            users_data = response.get('response', {}).get('users', [])
            return [self._parse_user(user) for user in users_data]
        except RemnaWaveAPIError as error:
            if error.status_code in (404, 405):
                return []
            raise

    async def get_user_by_telegram_id(self, telegram_id: int) -> list[RemnaWaveUser]:
        try:
            response = await self._make_request(
                'GET',
                f'/api/users/by-telegram-id/{telegram_id}',
                quiet_statuses=(400, 404, 405),
            )
            users_data = response.get('response', [])
            if not users_data:
                return []
            if isinstance(users_data, dict):
                users_data = [users_data]
            users = [self._parse_user(user) for user in users_data]
            return users
        except RemnaWaveAPIError as e:
            if e.status_code in (400, 404, 405):
                return await self._get_users_stream(telegramId=telegram_id)
            raise

    async def get_user_by_id(self, user_id: int) -> RemnaWaveUser | None:
        try:
            response = await self._make_request(
                'GET',
                f'/api/users/{user_id}',
                quiet_statuses=(400, 404),
            )
            user = self._parse_user(response['response'])
            return user
        except RemnaWaveAPIError as e:
            if e.status_code not in (400, 404):
                raise

        try:
            response = await self._make_request(
                'GET',
                f'/api/users/by-id/{user_id}',
                quiet_statuses=(400, 404),
            )
            return self._parse_user(response['response'])
        except RemnaWaveAPIError as e:
            if e.status_code in (400, 404):
                return None
            raise

    async def get_user_by_username(self, username: str) -> RemnaWaveUser | None:
        try:
            response = await self._make_request('GET', f'/api/users/by-username/{username}')
            user = self._parse_user(response['response'])
            return user
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    async def get_user_by_email(self, email: str) -> list[RemnaWaveUser]:
        """Get users by email address."""
        try:
            response = await self._make_request(
                'GET',
                f'/api/users/by-email/{email}',
                quiet_statuses=(400, 404, 405),
            )
            users_data = response.get('response', [])
            if not users_data:
                return []
            # Handle both single object and array responses
            if isinstance(users_data, dict):
                users_data = [users_data]
            users = [self._parse_user(user) for user in users_data]
            return users
        except RemnaWaveAPIError as e:
            if e.status_code in (400, 404, 405):
                return await self._get_users_stream(email=email)
            raise

    async def update_user(
        self,
        uuid: str,
        status: UserStatus | None = None,
        traffic_limit_bytes: int | None = None,
        traffic_limit_strategy: TrafficLimitStrategy | None = None,
        expire_at: datetime | None = None,
        telegram_id: int | None = None,
        email: str | None = None,
        hwid_device_limit: int | None = None,
        description: str | None = None,
        tag: str | None = None,
        active_internal_squads: list[str] | None = None,
        *,
        current_traffic_state: RemnaWaveUser | None = None,
    ) -> RemnaWaveUser:
        identifier_field = 'id' if _is_numeric_identifier(uuid) else 'uuid'
        identifier_value: str | int = int(uuid) if identifier_field == 'id' else uuid
        data: dict[str, Any] = {identifier_field: identifier_value}

        if status:
            normalized_status = self._normalize_mutable_user_status(status, allow_none=True)
            if normalized_status is not None:
                data['status'] = normalized_status.value
        if is_metered_traffic_enabled():
            data['trafficLimitBytes'] = 0
        elif traffic_limit_bytes is not None:
            data['trafficLimitBytes'] = traffic_limit_bytes
        if is_metered_traffic_enabled():
            data['trafficLimitStrategy'] = TrafficLimitStrategy.NO_RESET.value
        elif traffic_limit_strategy:
            data['trafficLimitStrategy'] = traffic_limit_strategy.value
        if expire_at:
            data['expireAt'] = expire_at.isoformat()
        if telegram_id is not None:
            data['telegramId'] = telegram_id
        if email is not None:
            data['email'] = email
        if hwid_device_limit is not None:
            data['hwidDeviceLimit'] = hwid_device_limit
        if description is not None:
            data['description'] = description
        if tag is not None:
            data['tag'] = tag
        if active_internal_squads is not None:
            data['activeInternalSquads'] = active_internal_squads

        if active_internal_squads is not None and settings.DEDICATED_SERVERS_ENABLED:
            from app.services.dedicated_server_service import squad_write_guard

            async with squad_write_guard(uuid, active_internal_squads) as squads:
                data['activeInternalSquads'] = squads
                return await self._patch_user(uuid, data, identifier_field, current_traffic_state)
        return await self._patch_user(uuid, data, identifier_field, current_traffic_state)

    async def _patch_user(
        self,
        uuid: str,
        data: dict[str, Any],
        identifier_field: str,
        current_traffic_state: RemnaWaveUser | None,
    ) -> RemnaWaveUser:
        # Compare the final payload after the write guard has added any valid
        # private lease squad. An identical PATCH still emits user.modified.
        if (
            current_traffic_state is not None
            and current_traffic_state.uuid == uuid
            and data.keys() == {identifier_field, 'activeInternalSquads', 'trafficLimitBytes', 'trafficLimitStrategy'}
            and set(data['activeInternalSquads'])
            == set(extract_squad_uuids(current_traffic_state.active_internal_squads))
            and data['trafficLimitBytes'] == current_traffic_state.traffic_limit_bytes
            and data['trafficLimitStrategy'] == current_traffic_state.traffic_limit_strategy.value
        ):
            return current_traffic_state
        logger.info(
            'PATCH /api/users payload',
            uuid=uuid,
            hwidDeviceLimit=data.get('hwidDeviceLimit'),
            status=data.get('status'),
        )
        response = await self._make_request('PATCH', '/api/users', data)
        user = self._parse_user(response['response'])
        logger.info(
            'PATCH /api/users response',
            uuid=uuid,
            response_hwidDeviceLimit=user.hwid_device_limit,
        )
        return user

    async def delete_user(self, uuid: str) -> bool:
        response = await self._make_request('DELETE', f'/api/users/{uuid}')
        return _delete_succeeded(response)

    async def enable_user(self, uuid: str) -> RemnaWaveUser:
        response = await self._make_request('POST', f'/api/users/{uuid}/actions/enable')
        user = self._parse_user(response['response'])
        return user

    async def disable_user(self, uuid: str) -> RemnaWaveUser:
        response = await self._make_request('POST', f'/api/users/{uuid}/actions/disable')
        user = self._parse_user(response['response'])
        return user

    async def reset_user_traffic(self, uuid: str) -> RemnaWaveUser:
        response = await self._make_request('POST', f'/api/users/{uuid}/actions/reset-traffic')
        user = self._parse_user(response['response'])
        return user

    async def revoke_user_subscription(
        self, uuid: str, new_short_uuid: str | None = None, revoke_only_passwords: bool = False
    ) -> RemnaWaveUser:
        """
        Отзывает подписку пользователя (меняет ссылку/пароли).

        Args:
            uuid: UUID пользователя
            new_short_uuid: Новый короткий UUID (опционально, рекомендуется генерировать автоматически)
            revoke_only_passwords: Если True, меняются только пароли без изменения URL подписки
        """
        data: dict[str, Any] = {}
        if new_short_uuid:
            data['shortUuid'] = new_short_uuid
        if revoke_only_passwords:
            data['revokeOnlyPasswords'] = True

        response = await self._make_request('POST', f'/api/users/{uuid}/actions/revoke', data)
        user = self._parse_user(response['response'])
        return user

    async def get_user_accessible_nodes(self, uuid: str) -> list[RemnaWaveAccessibleNode]:
        """Получает список доступных нод для пользователя"""
        try:
            response = await self._make_request('GET', f'/api/users/{uuid}/accessible-nodes')
            nodes_data = response.get('response', {}).get('activeNodes', [])
            result = []
            for node in nodes_data:
                # Collect inbounds from activeSquads
                inbounds: list[str] = []
                for squad in node.get('activeSquads', []):
                    inbounds.extend(squad.get('activeInbounds', []))
                result.append(
                    RemnaWaveAccessibleNode(
                        uuid=node['uuid'],
                        node_name=node['nodeName'],
                        country_code=node['countryCode'],
                        config_profile_uuid=node.get('configProfileUuid', ''),
                        config_profile_name=node.get('configProfileName', ''),
                        active_inbounds=inbounds,
                    )
                )
            return result
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return []
            raise

    async def get_all_users(self, start: int = 0, size: int = 100, enrich_happ_links: bool = False) -> dict[str, Any]:
        params = {'start': start, 'size': size}
        response = await self._make_request('GET', '/api/users', params=params)

        users = [self._parse_user(user) for user in response['response']['users']]

        # The panel-provided link is returned as-is. crypt5 generation performs
        # an external request and is intentionally limited to explicit connect data.

        return {'users': users, 'total': response['response']['total']}

    async def get_all_users_complete(self, page_size: int = 1000) -> list[RemnaWaveUser]:
        users: list[RemnaWaveUser] = []
        start = 0
        safe_page_size = max(1, min(int(page_size), 1000))

        while True:
            page = await self.get_all_users(start=start, size=safe_page_size)
            page_users = page.get('users', [])
            users.extend(page_users)
            if not page_users or len(users) >= page.get('total', 0) or len(page_users) < safe_page_size:
                break
            start += len(page_users)

        return users

    async def get_hosts(self) -> list[dict[str, Any]]:
        response = await self._make_request('GET', '/api/hosts')
        return response['response']

    async def get_dedicated_user(self, uuid: str) -> RemnaWaveUser | None:
        # A 400 is not proof of revocation or deletion.
        try:
            response = await self._make_request('GET', f'/api/users/{uuid}', quiet_statuses=(404,))
        except RemnaWaveAPIError as exc:
            if exc.status_code == 404:
                return None
            raise
        return self._parse_user(response['response'])

    async def replace_dedicated_user_squads(self, uuid: str, squads: list[str]) -> None:
        # Lease worker holds the lease row lock. Update only membership, not traffic policy.
        identifier = {'id': int(uuid)} if _is_numeric_identifier(uuid) else {'uuid': uuid}
        await self._make_request('PATCH', '/api/users', {**identifier, 'activeInternalSquads': squads})

    async def get_internal_squads(self) -> list[RemnaWaveInternalSquad]:
        response = await self._make_request('GET', '/api/internal-squads')
        return [self._parse_internal_squad(squad) for squad in response['response']['internalSquads']]

    async def get_internal_squad_by_uuid(self, uuid: str) -> RemnaWaveInternalSquad | None:
        try:
            response = await self._make_request('GET', f'/api/internal-squads/{uuid}')
            return self._parse_internal_squad(response['response'])
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    async def create_internal_squad(self, name: str, inbounds: list[str]) -> RemnaWaveInternalSquad:
        data: dict[str, Any] = {'name': name, 'inbounds': inbounds}
        response = await self._make_request('POST', '/api/internal-squads', data)
        return self._parse_internal_squad(response['response'])

    async def update_internal_squad(
        self, uuid: str, name: str | None = None, inbounds: list[str] | None = None
    ) -> RemnaWaveInternalSquad:
        data: dict[str, Any] = {'uuid': uuid}
        if name:
            data['name'] = name
        if inbounds is not None:
            data['inbounds'] = inbounds

        response = await self._make_request('PATCH', '/api/internal-squads', data)
        return self._parse_internal_squad(response['response'])

    async def delete_internal_squad(self, uuid: str) -> bool:
        response = await self._make_request('DELETE', f'/api/internal-squads/{uuid}')
        return _delete_succeeded(response)

    async def get_internal_squad_accessible_nodes(self, uuid: str) -> list[RemnaWaveAccessibleNode]:
        """Получает список доступных нод для Internal Squad"""
        try:
            response = await self._make_request('GET', f'/api/internal-squads/{uuid}/accessible-nodes')
            return [self._parse_accessible_node(node) for node in response['response']['accessibleNodes']]
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return []
            raise

    async def add_users_to_internal_squad(self, uuid: str) -> bool:
        """Добавляет всех пользователей в Internal Squad (bulk action)"""
        if settings.DEDICATED_SERVERS_ENABLED:
            from app.services.dedicated_server_service import is_managed_squad

            if await is_managed_squad(uuid):
                raise RemnaWaveAPIError('Private store squads cannot be bulk-assigned', status_code=409)
        response = await self._make_request('POST', f'/api/internal-squads/{uuid}/bulk-actions/add-users')
        return _event_succeeded(response)

    async def remove_users_from_internal_squad(self, uuid: str) -> bool:
        """Удаляет всех пользователей из Internal Squad (bulk action)"""
        endpoint = f'/api/internal-squads/{uuid}/bulk-actions/remove-users'
        try:
            response = await self._make_request('DELETE', endpoint, quiet_statuses=(404, 405))
        except RemnaWaveAPIError as e:
            if e.status_code not in (404, 405):
                raise
            response = await self._make_request('POST', endpoint)
        return _event_succeeded(response)

    async def reorder_internal_squads(self, items: list[dict[str, Any]]) -> list[RemnaWaveInternalSquad]:
        """
        Изменяет порядок Internal Squads
        items: список словарей с uuid и viewPosition
        Пример: [{'uuid': '...', 'viewPosition': 0}, {'uuid': '...', 'viewPosition': 1}]
        """
        data: dict[str, Any] = {'items': items}
        response = await self._make_request('POST', '/api/internal-squads/actions/reorder', data)
        return [self._parse_internal_squad(squad) for squad in response['response']['internalSquads']]

    # ============== External Squads API ==============

    async def get_external_squads(self) -> list[RemnaWaveExternalSquad]:
        """Получает список всех External Squads"""
        response = await self._make_request('GET', '/api/external-squads')
        return [self._parse_external_squad(squad) for squad in response['response']['externalSquads']]

    async def get_external_squad_by_uuid(self, uuid: str) -> RemnaWaveExternalSquad | None:
        """Получает External Squad по UUID"""
        try:
            response = await self._make_request('GET', f'/api/external-squads/{uuid}')
            return self._parse_external_squad(response['response'])
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    async def create_external_squad(self, name: str) -> RemnaWaveExternalSquad:
        data: dict[str, Any] = {'name': name}
        response = await self._make_request('POST', '/api/external-squads', data)
        return self._parse_external_squad(response['response'])

    async def update_external_squad(
        self,
        uuid: str,
        name: str | None = None,
        templates: list[dict[str, str]] | None = None,
        subscription_settings: dict[str, Any] | None = None,
        host_overrides: dict[str, Any] | None = None,
        response_headers: dict[str, str] | None = None,
        response_headers_remove: list[str] | None = None,
        hwid_settings: dict[str, Any] | None = None,
        custom_remarks: dict[str, Any] | None = None,
        subpage_config_uuid: str | None = None,
    ) -> RemnaWaveExternalSquad:
        data: dict[str, Any] = {'uuid': uuid}
        if name is not None:
            data['name'] = name
        if templates is not None:
            data['templates'] = templates
        if subscription_settings is not None:
            data['subscriptionSettings'] = subscription_settings
        if host_overrides is not None:
            data['hostOverrides'] = host_overrides
        if response_headers is not None:
            # 2.x used responseHeaders, 3.x split it into add/remove fields.
            data['responseHeaders'] = response_headers
            data['responseHeadersAdd'] = response_headers
        if response_headers_remove is not None:
            data['responseHeadersRemove'] = response_headers_remove
        if hwid_settings is not None:
            data['hwidSettings'] = hwid_settings
        if custom_remarks is not None:
            data['customRemarks'] = custom_remarks
        if subpage_config_uuid is not None:
            data['subpageConfigUuid'] = subpage_config_uuid

        response = await self._make_request('PATCH', '/api/external-squads', data)
        return self._parse_external_squad(response['response'])

    async def delete_external_squad(self, uuid: str) -> bool:
        """Удаляет External Squad"""
        response = await self._make_request('DELETE', f'/api/external-squads/{uuid}')
        return _delete_succeeded(response)

    async def add_users_to_external_squad(self, uuid: str) -> bool:
        """Добавляет всех пользователей в External Squad (bulk action)"""
        response = await self._make_request('POST', f'/api/external-squads/{uuid}/bulk-actions/add-users')
        return _event_succeeded(response)

    async def remove_users_from_external_squad(self, uuid: str) -> bool:
        """Удаляет всех пользователей из External Squad (bulk action)"""
        endpoint = f'/api/external-squads/{uuid}/bulk-actions/remove-users'
        try:
            response = await self._make_request('DELETE', endpoint, quiet_statuses=(404, 405))
        except RemnaWaveAPIError as e:
            if e.status_code not in (404, 405):
                raise
            response = await self._make_request('POST', endpoint)
        return _event_succeeded(response)

    async def reorder_external_squads(self, items: list[dict[str, Any]]) -> list[RemnaWaveExternalSquad]:
        data: dict[str, Any] = {'items': items}
        response = await self._make_request('POST', '/api/external-squads/actions/reorder', data)
        return [self._parse_external_squad(squad) for squad in response['response']['externalSquads']]

    def _parse_external_squad(self, squad_data: dict) -> RemnaWaveExternalSquad:
        """Парсит данные External Squad"""
        info = squad_data.get('info', {})
        return RemnaWaveExternalSquad(
            uuid=squad_data['uuid'],
            name=squad_data['name'],
            view_position=squad_data.get('viewPosition', 0),
            members_count=info.get('membersCount', 0),
            templates=squad_data.get('templates', []),
            subscription_settings=squad_data.get('subscriptionSettings'),
            host_overrides=squad_data.get('hostOverrides'),
            response_headers=squad_data.get('responseHeaders') or squad_data.get('responseHeadersAdd'),
            response_headers_remove=squad_data.get('responseHeadersRemove'),
            hwid_settings=squad_data.get('hwidSettings'),
            custom_remarks=squad_data.get('customRemarks'),
            subpage_config_uuid=squad_data.get('subpageConfigUuid'),
            created_at=self._parse_optional_datetime(squad_data.get('createdAt')),
            updated_at=self._parse_optional_datetime(squad_data.get('updatedAt')),
        )

    async def get_all_nodes(self) -> list[RemnaWaveNode]:
        response = await self._make_request('GET', '/api/nodes')
        return [self._parse_node(node) for node in response['response']]

    async def get_node_by_uuid(self, uuid: str) -> RemnaWaveNode | None:
        try:
            response = await self._make_request('GET', f'/api/nodes/{uuid}')
            return self._parse_node(response['response'])
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    async def update_nodes_consumption_multiplier(self, uuids: list[str], multiplier: float) -> bool:
        """Update traffic accounting multiplier for a group of nodes."""
        unique_uuids = list(dict.fromkeys(uuid for uuid in uuids if uuid))
        if not unique_uuids:
            return True

        payload = {
            'uuids': unique_uuids,
            'fields': {'consumptionMultiplier': round(float(multiplier), 1)},
        }
        try:
            response = await self._make_request(
                'POST',
                '/api/nodes/bulk-actions/update',
                payload,
                quiet_statuses=(404, 405),
            )
            return _event_succeeded(response)
        except RemnaWaveAPIError as error:
            if error.status_code not in (404, 405):
                raise

        # Compatibility fallback for panel versions without the bulk endpoint.
        for node_uuid in unique_uuids:
            await self._make_request(
                'PATCH',
                '/api/nodes',
                {
                    'uuid': node_uuid,
                    'consumptionMultiplier': round(float(multiplier), 1),
                },
            )
        return True

    async def enable_node(self, uuid: str) -> RemnaWaveNode:
        response = await self._make_request('POST', f'/api/nodes/{uuid}/actions/enable')
        return self._parse_node(response['response'])

    async def disable_node(self, uuid: str) -> RemnaWaveNode:
        response = await self._make_request('POST', f'/api/nodes/{uuid}/actions/disable')
        return self._parse_node(response['response'])

    async def restart_node(self, uuid: str, force_restart: bool = False) -> bool:
        endpoint = f'/api/nodes/{uuid}/actions/restart'
        try:
            response = await self._make_request(
                'POST',
                endpoint,
                {'forceRestart': force_restart},
                quiet_statuses=(400, 405, 422),
            )
        except RemnaWaveAPIError as e:
            if e.status_code not in (400, 405, 422):
                raise
            response = await self._make_request('POST', endpoint)
        return _event_succeeded(response)

    async def restart_all_nodes(self, force_restart: bool = False) -> bool:
        endpoint = '/api/nodes/actions/restart-all'
        try:
            response = await self._make_request(
                'POST',
                endpoint,
                {'forceRestart': force_restart},
                quiet_statuses=(400, 405, 422),
            )
        except RemnaWaveAPIError as e:
            if e.status_code not in (400, 405, 422):
                raise
            response = await self._make_request('POST', endpoint)
        return _event_succeeded(response)

    async def get_subscription_info(self, short_uuid: str) -> SubscriptionInfo:
        response = await self._make_request('GET', f'/api/sub/{short_uuid}/info')
        info = self._parse_subscription_info(response['response'])
        # Обогащаем happ_crypto_link если его нет но есть subscription_url
        if not info.happ_crypto_link and info.subscription_url:
            encrypted = await self.encrypt_happ_crypto_link(info.subscription_url)
            if encrypted:
                info.happ_crypto_link = encrypted
        return info

    async def get_subscription_by_short_uuid(self, short_uuid: str) -> str:
        assert self.session is not None
        async with self.session.get(f'{self.base_url}/api/sub/{short_uuid}') as response:
            if response.status >= 400:
                raise RemnaWaveAPIError(f'Failed to get subscription: {response.status}')
            return await response.text()

    async def get_subscription_by_client_type(self, short_uuid: str, client_type: str) -> str:
        valid_types = ['stash', 'singbox', 'singbox-legacy', 'mihomo', 'json', 'v2ray-json', 'clash']
        if client_type not in valid_types:
            raise ValueError(f'Invalid client type. Must be one of: {valid_types}')

        assert self.session is not None
        async with self.session.get(f'{self.base_url}/api/sub/{short_uuid}/{client_type}') as response:
            if response.status >= 400:
                raise RemnaWaveAPIError(f'Failed to get subscription: {response.status}')
            return await response.text()

    async def get_subscription_links(self, short_uuid: str) -> dict[str, str]:
        base_url = f'{self.base_url}/api/sub/{short_uuid}'

        links = {
            'base': base_url,
            'stash': f'{base_url}/stash',
            'singbox': f'{base_url}/singbox',
            'singbox_legacy': f'{base_url}/singbox-legacy',
            'mihomo': f'{base_url}/mihomo',
            'json': f'{base_url}/json',
            'v2ray_json': f'{base_url}/v2ray-json',
            'clash': f'{base_url}/clash',
        }

        return links

    async def get_outline_subscription(self, short_uuid: str, encoded_tag: str) -> str:
        assert self.session is not None
        async with self.session.get(f'{self.base_url}/api/sub/outline/{short_uuid}/ss/{encoded_tag}') as response:
            if response.status >= 400:
                raise RemnaWaveAPIError(f'Failed to get outline subscription: {response.status}')
            return await response.text()

    async def get_system_stats(self) -> dict[str, Any]:
        response = await self._make_request('GET', '/api/system/stats')
        return response['response']

    async def get_system_metadata(self) -> dict[str, Any]:
        """
        Получает метаданные системы Remnawave.

        Returns:
            Dict с полями:
            - version: версия Remnawave
            - build: {time, number} - информация о сборке
            - git: {backend: {commitSha}, node: {commitSha}} - информация о коммитах
        """
        response = await self._make_request('GET', '/api/system/metadata')
        return response['response']

    async def get_bandwidth_stats(self) -> dict[str, Any]:
        response = await self._make_request('GET', '/api/system/stats/bandwidth')
        return response['response']

    async def get_nodes_statistics(self) -> dict[str, Any]:
        response = await self._make_request('GET', '/api/system/stats/nodes')
        return response['response']

    async def get_nodes_realtime_usage(self) -> list[dict[str, Any]]:
        return await self.get_bandwidth_stats_nodes_realtime()

    async def get_user_stats_usage(self, user_uuid: str, start_date: str, end_date: str) -> dict[str, Any]:
        if _is_numeric_identifier(user_uuid):
            return await self.get_bandwidth_stats_user(user_uuid, start_date, end_date)
        return await self.get_bandwidth_stats_user_legacy(user_uuid, start_date, end_date)

    # ============== Bandwidth Stats API ==============

    async def get_bandwidth_stats_nodes(self, start_date: str, end_date: str) -> dict[str, Any]:
        params = {'start': _normalize_stats_date(start_date), 'end': _normalize_stats_date(end_date)}
        response = await self._make_request('GET', '/api/bandwidth-stats/nodes', params=params)
        return response['response']

    async def get_bandwidth_stats_nodes_users(
        self,
        node_uuids: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        if not node_uuids:
            return {'categories': [], 'sparklineData': [], 'topUsers': []}

        params = {}
        if start_date:
            params['start'] = _normalize_stats_date(start_date)
        if end_date:
            params['end'] = _normalize_stats_date(end_date)

        response = await self._make_request(
            'POST',
            '/api/bandwidth-stats/nodes/users',
            {'nodesUuids': node_uuids},
            params=params or None,
        )
        return response['response']

    async def get_bandwidth_stats_nodes_realtime(self) -> list[dict[str, Any]]:
        endpoints = (
            '/api/bandwidth-stats/nodes/realtime',
            '/api/nodes/usage/realtime',
        )

        for endpoint in endpoints:
            try:
                response = await self._make_request('GET', endpoint, quiet_statuses=(404,))
            except RemnaWaveAPIError as e:
                if e.status_code == 404:
                    logger.debug('RemnaWave realtime node usage endpoint is unavailable', endpoint=endpoint)
                    continue
                raise

            response_data = response.get('response', response)
            if isinstance(response_data, list):
                return response_data

            if isinstance(response_data, dict):
                for key in ('nodes', 'usage', 'items', 'data'):
                    maybe_items = response_data.get(key)
                    if isinstance(maybe_items, list):
                        return maybe_items

            logger.warning(
                'Unexpected RemnaWave realtime node usage response format',
                endpoint=endpoint,
                response_type=type(response_data).__name__,
            )
            return []

        logger.debug('RemnaWave realtime node usage endpoints are unavailable')
        return []

    async def get_bandwidth_stats_node_users(
        self, node_uuid: str, start_date: str, end_date: str, top_users_limit: int = 10
    ) -> dict[str, Any]:
        params = {
            'start': _normalize_stats_date(start_date),
            'end': _normalize_stats_date(end_date),
            'topUsersLimit': top_users_limit,
        }
        response = await self._make_request('GET', f'/api/bandwidth-stats/nodes/{node_uuid}/users', params=params)
        return response['response']

    async def get_bandwidth_stats_node_users_legacy(
        self, node_uuid: str, start_date: str, end_date: str
    ) -> list[dict[str, Any]] | dict[str, Any]:
        params = {'start': _normalize_stats_date(start_date), 'end': _normalize_stats_date(end_date)}
        try:
            response = await self._make_request(
                'GET',
                f'/api/bandwidth-stats/nodes/{node_uuid}/users/legacy',
                params=params,
                quiet_statuses=(404, 405),
            )
            return response['response']
        except RemnaWaveAPIError as e:
            if e.status_code not in (404, 405):
                raise

        current = await self.get_bandwidth_stats_nodes_usage(
            [node_uuid],
            start_date,
            end_date,
        )
        result: list[dict[str, Any]] = []
        for node in current.get('nodes', []):
            for item in node.get('users', []):
                user_id = item.get('id')
                if user_id is None:
                    continue
                result.append(
                    {
                        'userUuid': str(user_id),
                        'username': '',
                        'nodeUuid': node.get('uuid', node_uuid),
                        'total': item.get('totalBytes', 0),
                    }
                )
        return result

    async def get_bandwidth_stats_nodes_usage(
        self,
        node_uuids: list[str],
        start_date: str,
        end_date: str,
        min_total_bytes: int = 0,
    ) -> dict[str, Any]:
        params = {
            'start': _normalize_stats_date(start_date),
            'end': _normalize_stats_date(end_date),
            'minTotalBytes': max(0, int(min_total_bytes)),
        }
        response = await self._make_request(
            'POST',
            '/api/bandwidth-stats/nodes/usage',
            data={'nodesUuids': list(dict.fromkeys(node_uuids))},
            params=params,
            quiet_statuses=(404, 405),
        )
        return response['response']

    async def get_bandwidth_stats_user(self, user_uuid: str, start_date: str, end_date: str) -> dict[str, Any]:
        params = {'start': _normalize_stats_date(start_date), 'end': _normalize_stats_date(end_date)}
        response = await self._make_request('GET', f'/api/bandwidth-stats/users/{user_uuid}', params=params)
        return response['response']

    async def get_bandwidth_stats_user_legacy(self, user_uuid: str, start_date: str, end_date: str) -> dict[str, Any]:
        params = {'start': _normalize_stats_date(start_date), 'end': _normalize_stats_date(end_date)}
        try:
            response = await self._make_request(
                'GET',
                f'/api/bandwidth-stats/users/{user_uuid}/legacy',
                params=params,
                quiet_statuses=(400, 404, 405),
            )
            return response
        except RemnaWaveAPIError as e:
            if e.status_code not in (400, 404, 405):
                raise
        return await self.get_bandwidth_stats_user(user_uuid, start_date, end_date)

    # ============== Subscription Page Configs API ==============

    async def get_subscription_page_configs(self) -> list[SubscriptionPageConfig]:
        response = await self._make_request('GET', '/api/subscription-page-configs')
        configs_data = response['response'].get('configs', [])
        return [self._parse_subscription_page_config(c) for c in configs_data]

    async def get_subscription_page_config(self, uuid: str) -> SubscriptionPageConfig | None:
        try:
            response = await self._make_request('GET', f'/api/subscription-page-configs/{uuid}')
            return self._parse_subscription_page_config(response['response'])
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    async def create_subscription_page_config(self, name: str) -> SubscriptionPageConfig:
        data: dict[str, Any] = {'name': name}
        response = await self._make_request('POST', '/api/subscription-page-configs', data)
        return self._parse_subscription_page_config(response['response'])

    async def update_subscription_page_config(
        self, uuid: str, name: str | None = None, config: dict[str, Any] | None = None
    ) -> SubscriptionPageConfig:
        data: dict[str, Any] = {'uuid': uuid}
        if name is not None:
            data['name'] = name
        if config is not None:
            data['config'] = config
        response = await self._make_request('PATCH', '/api/subscription-page-configs', data)
        return self._parse_subscription_page_config(response['response'])

    async def delete_subscription_page_config(self, uuid: str) -> bool:
        response = await self._make_request('DELETE', f'/api/subscription-page-configs/{uuid}')
        return _delete_succeeded(response)

    async def reorder_subscription_page_configs(self, items: list[dict[str, Any]]) -> list[SubscriptionPageConfig]:
        data: dict[str, Any] = {'items': items}
        response = await self._make_request('POST', '/api/subscription-page-configs/actions/reorder', data)
        configs_data = response['response'].get('configs', [])
        return [self._parse_subscription_page_config(c) for c in configs_data]

    async def clone_subscription_page_config(self, clone_from_uuid: str) -> SubscriptionPageConfig:
        data: dict[str, Any] = {'cloneFromUuid': clone_from_uuid}
        response = await self._make_request('POST', '/api/subscription-page-configs/actions/clone', data)
        return self._parse_subscription_page_config(response['response'])

    async def get_subpage_config_by_short_uuid(self, short_uuid: str) -> dict[str, Any] | None:
        try:
            response = await self._make_request('GET', f'/api/subscriptions/subpage-config/{short_uuid}')
            return response.get('response')
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return None
            raise

    def _parse_subscription_page_config(self, data: dict) -> SubscriptionPageConfig:
        """Парсит данные конфигурации страницы подписки"""
        return SubscriptionPageConfig(
            uuid=data['uuid'], name=data['name'], view_position=data['viewPosition'], config=data.get('config')
        )

    async def get_all_hwid_devices(self) -> dict[str, Any]:
        """GET /api/hwid/devices — all devices for all users (paginated, max 1000/page)."""
        all_devices: list[dict[str, Any]] = []
        start = 0
        page_size = 1000

        while True:
            response = await self._make_request('GET', '/api/hwid/devices', params={'start': start, 'size': page_size})
            data = response.get('response', {'devices': [], 'total': 0})
            devices = data.get('devices', [])
            total = data.get('total', 0)
            all_devices.extend(devices)

            if len(all_devices) >= total or not devices:
                break
            start += len(devices)

        return {'devices': all_devices, 'total': len(all_devices)}

    async def get_all_panel_subscriptions(self) -> list[dict[str, Any]]:
        """GET /api/subscriptions — all panel subscriptions."""
        subscriptions: list[dict[str, Any]] = []
        start = 0
        page_size = 500

        while True:
            response = await self._make_request(
                'GET',
                '/api/subscriptions',
                params={'start': start, 'size': page_size},
            )
            payload = response.get('response') or {}
            if isinstance(payload, list):
                return payload

            page = payload.get('subscriptions', [])
            subscriptions.extend(page)
            if not page or len(subscriptions) >= payload.get('total', 0) or len(page) < page_size:
                break
            start += len(page)

        return subscriptions

    async def get_user_devices(self, user_uuid: str) -> dict[str, Any]:
        try:
            response = await self._make_request('GET', f'/api/hwid/devices/{user_uuid}')
            return response['response']
        except RemnaWaveAPIError as e:
            if e.status_code == 404:
                return {'total': 0, 'devices': []}
            raise

    async def reset_user_devices(self, user_uuid: str) -> bool:
        try:
            devices_info = await self.get_user_devices(user_uuid)
            devices = devices_info.get('devices', [])

            if not devices:
                return True

            failed_count = 0
            for device in devices:
                device_hwid = device.get('hwid')
                if device_hwid:
                    try:
                        identifier_key = 'userId' if _is_numeric_identifier(user_uuid) else 'userUuid'
                        identifier_value: str | int = int(user_uuid) if identifier_key == 'userId' else user_uuid
                        delete_data = {identifier_key: identifier_value, 'hwid': device_hwid}
                        await self._make_request('POST', '/api/hwid/devices/delete', data=delete_data)
                    except Exception as device_error:
                        logger.error('Ошибка удаления устройства', device_hwid=device_hwid, device_error=device_error)
                        failed_count += 1

            return failed_count < len(devices) / 2

        except Exception as e:
            logger.error('Ошибка при сбросе устройств', error=e)
            return False

    async def remove_device(self, user_uuid: str, device_hwid: str) -> bool:
        try:
            identifier_key = 'userId' if _is_numeric_identifier(user_uuid) else 'userUuid'
            identifier_value: str | int = int(user_uuid) if identifier_key == 'userId' else user_uuid
            delete_data = {identifier_key: identifier_value, 'hwid': device_hwid}
            await self._make_request('POST', '/api/hwid/devices/delete', data=delete_data)
            return True
        except Exception as e:
            logger.error('Ошибка удаления устройства', device_hwid=device_hwid, error=e)
            return False

    async def encrypt_happ_crypto_link(self, link_to_encrypt: str) -> str | None:
        if not link_to_encrypt:
            return None
        if link_to_encrypt.startswith(_HAPP_CRYPTO_V5_DEEP_LINK):
            return link_to_encrypt

        timeout = aiohttp.ClientTimeout(total=12)
        try:
            # A separate session is intentional: panel API credentials must
            # never be forwarded to the external Happ crypto service.
            async with aiohttp.ClientSession(timeout=timeout) as crypto_session:
                async with crypto_session.post(
                    _HAPP_CRYPTO_V5_ENDPOINT,
                    json={'url': link_to_encrypt},
                    headers={'Accept': 'application/json'},
                ) as response:
                    if response.status >= 400:
                        logger.warning('Happ crypt5 service returned an error', status=response.status)
                        return None
                    payload = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logger.warning('Could not create Happ crypt5 link', error=type(exc).__name__)
            return None

        encrypted = payload.get('encrypted_link') if isinstance(payload, dict) else None
        if isinstance(encrypted, str) and encrypted.startswith(_HAPP_CRYPTO_V5_DEEP_LINK):
            return encrypted

        logger.warning('Happ crypt5 service returned an invalid payload')
        return None

    def _parse_user_traffic(self, traffic_data: dict | None) -> UserTraffic | None:
        """Парсит данные трафика из нового формата API"""
        if not traffic_data:
            return None

        return UserTraffic(
            used_traffic_bytes=_int_from_api_number(traffic_data.get('usedTrafficBytes')),
            lifetime_used_traffic_bytes=_int_from_api_number(traffic_data.get('lifetimeUsedTrafficBytes')),
            online_at=self._parse_optional_datetime(traffic_data.get('onlineAt')),
            first_connected_at=self._parse_optional_datetime(traffic_data.get('firstConnectedAt')),
            last_connected_node_uuid=traffic_data.get('lastConnectedNodeUuid'),
        )

    def _parse_user(self, user_data: dict) -> RemnaWaveUser:
        happ_data = user_data.get('happ') or {}
        happ_link = happ_data.get('link') or happ_data.get('url')
        happ_crypto_link = happ_data.get('cryptoLink') or happ_data.get('crypto_link')

        # Парсим userTraffic из нового формата API
        user_traffic = self._parse_user_traffic(user_data.get('userTraffic'))

        # Unknown or missing panel states must fail closed.
        status_str = user_data.get('status') or 'DISABLED'
        try:
            status = UserStatus(status_str)
        except ValueError:
            logger.warning('Неизвестный статус пользователя: используем DISABLED', status_str=status_str)
            status = UserStatus.DISABLED

        # Получаем trafficLimitStrategy с fallback
        strategy_str = user_data.get('trafficLimitStrategy') or 'NO_RESET'
        try:
            traffic_strategy = TrafficLimitStrategy(strategy_str)
        except ValueError:
            logger.warning('Неизвестная стратегия трафика: используем NO_RESET', strategy_str=strategy_str)
            traffic_strategy = TrafficLimitStrategy.NO_RESET

        raw_identifier = user_data.get('uuid')
        if raw_identifier is None:
            raw_identifier = user_data.get('id')
        if raw_identifier is None:
            raise ValueError('Remnawave user response has neither uuid nor id')

        return RemnaWaveUser(
            uuid=str(raw_identifier),
            short_uuid=user_data['shortUuid'],
            username=user_data['username'],
            status=status,
            traffic_limit_bytes=_int_from_api_number(user_data.get('trafficLimitBytes')),
            traffic_limit_strategy=traffic_strategy,
            expire_at=datetime.fromisoformat(user_data['expireAt'].replace('Z', '+00:00')),
            telegram_id=user_data.get('telegramId'),
            email=user_data.get('email'),
            hwid_device_limit=user_data.get('hwidDeviceLimit'),
            description=user_data.get('description'),
            tag=user_data.get('tag'),
            subscription_url=user_data.get('subscriptionUrl', ''),
            active_internal_squads=user_data.get('activeInternalSquads', []),
            created_at=datetime.fromisoformat(user_data['createdAt'].replace('Z', '+00:00')),
            updated_at=datetime.fromisoformat(user_data['updatedAt'].replace('Z', '+00:00')),
            user_traffic=user_traffic,
            sub_last_user_agent=user_data.get('subLastUserAgent'),
            sub_last_opened_at=self._parse_optional_datetime(user_data.get('subLastOpenedAt')),
            sub_revoked_at=self._parse_optional_datetime(user_data.get('subRevokedAt')),
            last_traffic_reset_at=self._parse_optional_datetime(user_data.get('lastTrafficResetAt')),
            trojan_password=user_data.get('trojanPassword'),
            vless_uuid=user_data.get('vlessUuid'),
            ss_password=user_data.get('ssPassword'),
            last_triggered_threshold=user_data.get('lastTriggeredThreshold', 0),
            happ_link=happ_link,
            happ_crypto_link=happ_crypto_link,
            external_squad_uuid=user_data.get('externalSquadUuid'),
            id=user_data.get('id'),
        )

    def _parse_optional_datetime(self, date_str: str | None) -> datetime | None:
        if date_str:
            return datetime.fromisoformat(date_str.replace('Z', '+00:00'))
        return None

    def _parse_inbound(self, inbound_data: dict) -> RemnaWaveInbound:
        """Парсит данные inbound"""
        return RemnaWaveInbound(
            uuid=inbound_data['uuid'],
            profile_uuid=inbound_data['profileUuid'],
            tag=inbound_data['tag'],
            type=inbound_data['type'],
            network=inbound_data.get('network'),
            security=inbound_data.get('security'),
            port=inbound_data.get('port'),
            raw_inbound=inbound_data.get('rawInbound'),
        )

    def _parse_internal_squad(self, squad_data: dict) -> RemnaWaveInternalSquad:
        info = squad_data.get('info', {})
        inbounds_raw = squad_data.get('inbounds', [])
        inbounds = [self._parse_inbound(ib) for ib in inbounds_raw] if inbounds_raw else []
        return RemnaWaveInternalSquad(
            uuid=squad_data['uuid'],
            name=squad_data['name'],
            members_count=info.get('membersCount', 0),
            inbounds_count=info.get('inboundsCount', 0),
            inbounds=inbounds,
            view_position=squad_data.get('viewPosition', 0),
            created_at=self._parse_optional_datetime(squad_data.get('createdAt')),
            updated_at=self._parse_optional_datetime(squad_data.get('updatedAt')),
        )

    def _parse_accessible_node(self, node_data: dict) -> RemnaWaveAccessibleNode:
        """Парсит данные доступной ноды для Internal Squad"""
        return RemnaWaveAccessibleNode(
            uuid=node_data['uuid'],
            node_name=node_data['nodeName'],
            country_code=node_data['countryCode'],
            config_profile_uuid=node_data['configProfileUuid'],
            config_profile_name=node_data['configProfileName'],
            active_inbounds=node_data.get('activeInbounds', []),
        )

    def _parse_node(self, node_data: dict) -> RemnaWaveNode:
        versions = node_data.get('versions') or {}
        system_info = (node_data.get('system') or {}).get('info') or {}
        return RemnaWaveNode(
            uuid=node_data['uuid'],
            name=node_data['name'],
            address=node_data['address'],
            country_code=node_data.get('countryCode', ''),
            is_connected=node_data.get('isConnected', False),
            is_disabled=node_data.get('isDisabled', False),
            users_online=node_data.get('usersOnline'),
            traffic_used_bytes=_int_from_api_number(node_data.get('trafficUsedBytes'))
            if node_data.get('trafficUsedBytes') is not None
            else None,
            traffic_limit_bytes=_int_from_api_number(node_data.get('trafficLimitBytes'))
            if node_data.get('trafficLimitBytes') is not None
            else None,
            port=node_data.get('port'),
            is_connecting=node_data.get('isConnecting', False),
            xray_version=node_data.get('xrayVersion') or versions.get('xray'),
            node_version=node_data.get('nodeVersion') or versions.get('node'),
            view_position=node_data.get('viewPosition', 0),
            tags=node_data.get('tags', []),
            # Новые поля API
            last_status_change=self._parse_optional_datetime(node_data.get('lastStatusChange')),
            last_status_message=node_data.get('lastStatusMessage'),
            xray_uptime=node_data.get('xrayUptime'),
            is_traffic_tracking_active=node_data.get('isTrafficTrackingActive', False),
            traffic_reset_day=node_data.get('trafficResetDay'),
            notify_percent=node_data.get('notifyPercent'),
            consumption_multiplier=node_data.get('consumptionMultiplier', 1.0),
            node_consumption_multiplier=node_data.get('nodeConsumptionMultiplier', 1.0),
            note=node_data.get('note'),
            proxy_url=node_data.get('proxyUrl'),
            cpu_count=node_data.get('cpuCount') or system_info.get('cpus'),
            cpu_model=node_data.get('cpuModel') or system_info.get('cpuModel'),
            total_ram=node_data.get('totalRam') or system_info.get('memoryTotal'),
            created_at=self._parse_optional_datetime(node_data.get('createdAt')),
            updated_at=self._parse_optional_datetime(node_data.get('updatedAt')),
            provider_uuid=node_data.get('providerUuid'),
        )

    def _parse_subscription_info(self, data: dict) -> SubscriptionInfo:
        happ_data = data.get('happ') or {}
        happ_link = happ_data.get('link') or happ_data.get('url')
        happ_crypto_link = happ_data.get('cryptoLink') or happ_data.get('crypto_link')

        return SubscriptionInfo(
            is_found=data['isFound'],
            user=data.get('user'),
            links=data.get('links', []),
            ss_conf_links=data.get('ssConfLinks', {}),
            subscription_url=data.get('subscriptionUrl', ''),
            happ=data.get('happ'),
            happ_link=happ_link,
            happ_crypto_link=happ_crypto_link,
        )


def format_bytes(bytes_value: int) -> str:
    if bytes_value == 0:
        return '0 B'

    units = ['B', 'KB', 'MB', 'GB', 'TB']
    size = float(bytes_value)
    unit_index = 0

    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1

    return f'{size:.1f} {units[unit_index]}'


def parse_bytes(size_str: str) -> int:
    size_str = size_str.upper().strip()

    units = {'B': 1, 'KB': 1024, 'MB': 1024**2, 'GB': 1024**3, 'TB': 1024**4}

    for unit, multiplier in units.items():
        if size_str.endswith(unit):
            try:
                value = float(size_str[: -len(unit)].strip())
                return int(value * multiplier)
            except ValueError:
                break

    return 0


async def test_api_connection(api: RemnaWaveAPI) -> bool:
    try:
        await api.get_system_stats()
        return True
    except Exception as e:
        logger.warning('API connection test failed', e=e)
        return False
