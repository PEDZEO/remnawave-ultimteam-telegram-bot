import asyncio
from html import escape
from typing import Literal
from zoneinfo import ZoneInfo

import structlog
from aiogram import Bot
from sqlalchemy import select

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.database.dedicated_servers import DedicatedServer, DedicatedServerLease
from app.database.models import ServerSquad, User
from app.services.admin_notification_service import AdminNotificationService


logger = structlog.get_logger(__name__)


async def send_private_server_notice(
    lease_id: int, action: Literal['purchase', 'renewal'], amount_kopeks: int | None = None
) -> None:
    """Send receipts after commit. Telegram delivery never affects a paid order."""
    if not settings.BOT_TOKEN:
        return
    try:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(
                        DedicatedServerLease.user_id,
                        DedicatedServerLease.price_kopeks,
                        DedicatedServerLease.expires_at,
                        DedicatedServer.name,
                        ServerSquad.display_name,
                        User.telegram_id,
                    )
                    .select_from(DedicatedServerLease)
                    .join(DedicatedServer, DedicatedServer.id == DedicatedServerLease.server_id)
                    .join(User, User.id == DedicatedServerLease.user_id)
                    .outerjoin(ServerSquad, ServerSquad.squad_uuid == DedicatedServer.squad_uuid)
                    .where(DedicatedServerLease.id == lease_id)
                )
            ).one_or_none()
        if row is None:
            return
        user_id, initial_amount, expires_at, saved_name, group_name, telegram_id = row
        name = (group_name if group_name and group_name.strip() else saved_name).replace('\n', ' ')
        amount = amount_kopeks if amount_kopeks is not None else initial_amount
        rubles, kopeks = divmod(amount, 100)
        title = 'Приватный сервер куплен' if action == 'purchase' else 'Приватный сервер продлён'
        text = f'🔐 {title}\nСервер: {name}\nСписано с баланса: {rubles},{kopeks:02d} ₽'
        if expires_at is not None:
            text += f'\nОплачен до: {expires_at.astimezone(ZoneInfo("Europe/Moscow")):%d.%m.%Y %H:%M} МСК'
        admin_text = f'{text}\nАккаунт №{user_id} · аренда №{lease_id}'
        async with Bot(token=settings.BOT_TOKEN).context() as bot:
            notifications = AdminNotificationService(bot)
            targets = {}
            if telegram_id:
                targets[telegram_id] = text
            if notifications.is_enabled:
                chat_id = settings.get_admin_notifications_chat_id()
                if chat_id in targets and not settings.ADMIN_NOTIFICATIONS_PAYMENT_TOPIC_ID:
                    targets.pop(chat_id)
                try:
                    async with asyncio.timeout(6):
                        await notifications.send_webhook_notification(
                            escape(admin_text), topic_id=settings.ADMIN_NOTIFICATIONS_PAYMENT_TOPIC_ID
                        )
                except TimeoutError:
                    logger.warning('Private server admin notice timed out', lease_id=lease_id, action=action)
            else:
                targets.update(dict.fromkeys(settings.get_admin_ids(), admin_text))
            for chat_id, message in targets.items():
                try:
                    async with asyncio.timeout(6):
                        await bot.send_message(chat_id=chat_id, text=message, parse_mode=None)
                except Exception as exc:
                    logger.warning(
                        'Private server Telegram notice was not delivered',
                        lease_id=lease_id,
                        action=action,
                        error_type=type(exc).__name__,
                    )
    except Exception as exc:
        logger.warning(
            'Private server notification failed', lease_id=lease_id, action=action, error_type=type(exc).__name__
        )
