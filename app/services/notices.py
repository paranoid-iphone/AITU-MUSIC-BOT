"""Notices: an important bot message also shown on top of the Mini App's schedule until the person taps «Понятно».

`tell` queues the Telegram message (unless the person turned the bot's messages, or this kind of message, off) and
keeps the in-app copy, which is shown whatever the switches say: it is what happened to the person's own rehearsal or
request. The caller commits.
"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import utcnow
from app.db.models import AppNotice, User
from app.services import outbox
from app.services.errors import NotFoundError

NOTICES_SHOWN = 5


def tell(session: AsyncSession, user: User, text: str, band_news: bool = False) -> None:
    session.add(AppNotice(user_id=user.id, text=text))
    if user.notifications_enabled and (not band_news or user.band_notifications_enabled):
        outbox.queue_notification(session, user.telegram_id, text)


async def list_active(session: AsyncSession, user: User) -> list[dict]:
    rows = await session.scalars(
        select(AppNotice)
        .where(AppNotice.user_id == user.id, AppNotice.dismissed_at.is_(None))
        .order_by(AppNotice.created_at.desc(), AppNotice.id.desc())
        .limit(NOTICES_SHOWN)
    )
    return [{"id": row.id, "text": row.text, "created_at": row.created_at.isoformat(timespec="minutes")} for row in rows]


async def dismiss(session: AsyncSession, user: User, notice_id: int) -> None:
    notice = await session.get(AppNotice, notice_id)
    if notice is None or notice.user_id != user.id:
        raise NotFoundError("Notice not found")
    notice.dismissed_at = notice.dismissed_at or utcnow()
    await session.commit()
