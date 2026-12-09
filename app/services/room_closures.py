"""Preview and apply an administrator's closure as one booking transaction."""

import json
from datetime import datetime, time, timedelta
from hashlib import sha256
from hmac import compare_digest, digest as hmac_digest
from secrets import token_hex

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.i18n import t
from app.core.config import settings
from app.db.models import Booking, BookingStatus, MoveRequest, MoveRequestStatus, User
from app.schemas.bookings import BookingRead, WebAppClosureCommit, WebAppClosurePreview
from app.services import bookings
from app.services.audit import log_action
from app.services.errors import ConflictError, ForbiddenError
from app.services.outbox import commit_and_publish, queue_notification
from app.services.permissions import holds_admin_role
from app.services.schedule_history import person_name, record_change, snapshot


def _interval(start: time, end: time) -> str:
    return f"{start:%H:%M}–{end:%H:%M}"


def _impact(booking: Booking, payload: WebAppClosurePreview, actor: User, now: datetime) -> tuple[dict, list[tuple[time, time]]]:
    start = max(booking.start_time, payload.start_time)
    end = min(booking.end_time, payload.end_time)
    remaining = [
        (left, right) for left, right in ((booking.start_time, start), (end, booking.end_time)) if left < right
    ]
    removed = bookings._duration_minutes(start, end)
    quota_start = datetime.combine(booking.booking_date, booking.quota_start_time or booking.start_time)
    returned = removed if booking.band_id is not None and now < quota_start <= now + timedelta(days=7) else 0
    creator = booking.created_by
    contact = bookings.booking_contact(booking)
    notifications = []
    for person in {creator.id: creator, contact.id: contact}.values():
        if person.id == actor.id or not person.notifications_enabled:
            continue
        language = person.language
        who = f"{booking.band.name} ({person_name(creator)})" if booking.band else person_name(creator)
        purpose = t(language, f"webapp.purpose.{booking.purpose}")
        what = " · ".join(filter(None, (purpose, booking.song_title)))
        outcome = (
            t(language, "webapp.closure.shortened").format(intervals=", ".join(_interval(*slot) for slot in remaining))
            if remaining else t(language, "webapp.closure.cancelled")
        )
        message = t(language, "closure.message").format(
            date=booking.booking_date.isoformat(), original=_interval(booking.start_time, booking.end_time),
            covered=_interval(start, end), who=who, what=what, reason=payload.title,
            outcome=outcome, minutes=returned,
        )
        notifications.append({"name": person_name(person), "telegram_id": person.telegram_id, "text": message})
    return {
        **bookings._preempted_row(booking),
        "covered": _interval(start, end),
        "remaining": [_interval(*slot) for slot in remaining],
        "returned_minutes": returned,
        "notifications": notifications,
    }, remaining


def _request_hash(actor: User, payload: WebAppClosurePreview) -> str:
    request = payload.model_dump(mode="json", exclude={"token"})
    return sha256(json.dumps([actor.id, request], sort_keys=True).encode()).hexdigest()


async def _plan(session: AsyncSession, actor: User, payload: WebAppClosurePreview):
    day, start, end = payload.booking_date, payload.start_time, payload.end_time
    if any(value.tzinfo or value.second or value.microsecond or value.minute % 30 for value in (start, end)):
        raise ConflictError("Room hours must start and end on the half hour")
    await bookings._validate_priority_slot(session, day, start, end)
    affected = await bookings._overlapping_confirmed(session, day, start, end)
    if any(item.purpose == "staff" for item in affected):
        raise ConflictError("This time is held by the studio staff")
    now = bookings.now_local()
    impacts = [_impact(item, payload, actor, now) for item in affected]
    # Recipients, localized text, and booking metadata are part of the reviewed impact.
    reviewed = [
        {**row, "band_id": item.band_id, "created_by_id": item.created_by_id, "purpose": item.purpose}
        for item, (row, _) in zip(affected, impacts, strict=True)
    ]
    digest = sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()
    return digest, affected, impacts


def _signature(prefix: str, impact_digest: str) -> str:
    return hmac_digest(settings.internal_api_token.encode(), (prefix + impact_digest).encode(), "sha256").hex()


async def preview(session: AsyncSession, actor: User, payload: WebAppClosurePreview) -> dict:
    if not await holds_admin_role(session, actor):
        raise ForbiddenError("Admin access required")
    digest, _, impacts = await _plan(session, actor, payload)
    # Include a nonce so a later preview can intentionally close the same time after reopening.
    prefix = token_hex(16) + _request_hash(actor, payload)
    return {"token": prefix + _signature(prefix, digest), "bookings": [row for row, _ in impacts]}


async def close(session: AsyncSession, actor: User, payload: WebAppClosureCommit) -> dict:
    await bookings._lock_bookings(session)
    if not await holds_admin_role(session, actor):
        raise ForbiddenError("Admin access required")
    token = payload.token
    if token[32:96] != _request_hash(actor, payload):
        raise ConflictError("The room closure preview has changed")
    previous = await session.scalar(
        select(Booking).where(Booking.closure_preview_token == token, Booking.created_by_id == actor.id)
    )
    if previous is not None:
        return {"booking": BookingRead.model_validate(previous)}
    digest, affected, impacts = await _plan(session, actor, payload)
    if not compare_digest(_signature(token[:96], digest), token[96:]):
        raise ConflictError("The room closure preview has changed")
    if affected:
        await session.execute(
            update(MoveRequest)
            .where(
                MoveRequest.booking_id.in_([item.id for item in affected]),
                MoveRequest.status == MoveRequestStatus.PENDING.value,
            )
            .values(
                status=MoveRequestStatus.CANCELLED.value, resolved_by_id=actor.id, resolved_at=bookings.now_local()
            )
        )
    for item, (row, remaining) in zip(affected, impacts, strict=True):
        before = snapshot(item)
        quota_start = item.quota_start_time or item.start_time
        if not remaining:
            item.status = BookingStatus.CANCELLED.value
            item.cancelled_by_id = actor.id
            item.cancel_reason = payload.title
            action = "cancelled"
        else:
            if remaining[0][0] != item.start_time:
                item.quota_start_time = quota_start
                item.reminded_evening_at = item.reminded_soon_at = None
                item.repeat_offered_at = None
            item.start_time, item.end_time = remaining[0]
            action = "updated"
        await record_change(session, item, action, actor, before=before, reason=payload.title, notify=False)
        for start, end in remaining[1:]:
            fragment = Booking(
                band_id=item.band_id, created_by_id=item.created_by_id, booking_date=item.booking_date,
                start_time=start, end_time=end, purpose=item.purpose, song_title=item.song_title,
                source=item.source, request_id=item.request_id, created_at=item.created_at,
                quota_start_time=quota_start, split_from_id=item.split_from_id or item.id,
            )
            session.add(fragment)
            await session.flush()
            await record_change(session, fragment, "created", actor, reason=payload.title, notify=False)
        for notification in row["notifications"]:
            queue_notification(session, notification["telegram_id"], notification["text"])
    closure = Booking(
        created_by_id=actor.id, booking_date=payload.booking_date,
        start_time=payload.start_time, end_time=payload.end_time,
        purpose="staff", song_title=payload.title, source="closure", closure_preview_token=token,
    )
    session.add(closure)
    await session.flush()
    await record_change(session, closure, "created", actor, reason=payload.title, notify=False)
    await log_action(
        session, actor.id, "booking.staff_create", "booking", closure.id,
        f"Закрыл зал: {closure.booking_date} {_interval(closure.start_time, closure.end_time)}, "
        f"{closure.song_title}; брони: {', '.join(str(item.id) for item in affected) or '—'}",
    )
    result = {"booking": BookingRead.model_validate(closure)}
    await commit_and_publish(session)
    return result
