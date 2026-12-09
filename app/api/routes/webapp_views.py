from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.webapp_auth import current_webapp_user, fresh_webapp_user, webapp_identity, WebAppIdentity
from app.core.timezone import now_local
from app.db.models import Band, BandMember, Booking, User, WebAppNotice
from app.db.session import get_session
from app.services import audit, bands, bookings
from app.services.errors import ForbiddenError, NotFoundError
from app.services.permissions import has_permission, permitted_group_ids
from app.services.schedule_history import person_name

router = APIRouter()


@router.get("/people/{telegram_id}")
async def contact(telegram_id: int, user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    target = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if target is None:
        raise NotFoundError("Member not found")
    if await has_permission(session, user, "users.moderate", target.group_id):
        from app.api.routes.webapp_admin import person

        memberships = await bands.list_user_bands(session, target.telegram_id)
        return {**await person(session, target), "bands": [band.name for band in memberships], "can_moderate": True}
    if target.status != "approved":
        raise NotFoundError("Member not found")
    memberships = await bands.list_user_bands(session, target.telegram_id)
    return {
        "telegram_id": target.telegram_id, "first_name": target.first_name, "last_name": target.last_name,
        "telegram_username": target.telegram_username, "study_group": target.study_group,
        "bands": [band.name for band in memberships], "can_moderate": False,
    }


@router.get("/design/recent-songs")
async def recent_songs(who: str = Query(max_length=30), user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    query = select(Booking.song_title).where(Booking.song_title.is_not(None), Booking.status == "confirmed")
    if who == "personal":
        query = query.where(Booking.band_id.is_(None), Booking.created_by_id == user.id, Booking.purpose == "personal")
    elif who.isdigit() and int(who) <= 2_147_483_647:
        query = query.join(BandMember, BandMember.band_id == Booking.band_id).where(
            Booking.band_id == int(who), BandMember.user_id == user.id)
    else:
        raise NotFoundError("Booking owner not found")
    titles = list(dict.fromkeys((await session.scalars(query.order_by(Booking.booking_date.desc(), Booking.id.desc()).limit(40))).all()))
    return {"songs": titles[:8]}


@router.get("/design/notices")
async def notices(identity: WebAppIdentity = Depends(webapp_identity), session: AsyncSession = Depends(get_session)) -> dict:
    rows = (await session.scalars(select(WebAppNotice).where(
        WebAppNotice.telegram_id == int(identity.telegram_user["id"])
    ).order_by(WebAppNotice.id.desc()).limit(30))).all()
    return {"items": [{"id": row.id, "text": row.text, "screen": row.screen} for row in rows]}


@router.delete("/design/notices/{notice_id}")
async def dismiss_notice(notice_id: int, user: User = Depends(fresh_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    row = await session.scalar(select(WebAppNotice).where(WebAppNotice.id == notice_id, WebAppNotice.telegram_id == user.telegram_id))
    if row is None:
        raise NotFoundError("Notice not found")
    await session.delete(row)
    await session.commit()
    return {"ok": True}


@router.get("/design/journal")
async def journal(
    q: str | None = Query(default=None, max_length=100),
    category: str | None = Query(default=None, max_length=30),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session),
) -> dict:
    from app.api.routes.webapp_admin import _club_local

    rows = await audit.list_actions(session, user.telegram_id, limit=limit + 1, before_id=before_id, search=q, category=category)
    return {
        "items": [{**row, "created_local": _club_local(row["created_at"])} for row in rows[:limit]],
        "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None,
        "categories": audit.AUDIT_CATEGORIES,
    }


@router.get("/design/hours")
async def hours(offset: int = Query(default=0, ge=0, le=3), user: User = Depends(current_webapp_user), session: AsyncSession = Depends(get_session)) -> dict:
    permitted = await permitted_group_ids(session, user, "schedule.history")
    if permitted == set():
        raise ForbiddenError("Schedule history access required")
    today = now_local().date()
    start = today - timedelta(days=today.weekday(), weeks=offset)
    end = start + timedelta(days=6)
    query = select(Booking).join(User, User.id == Booking.created_by_id).outerjoin(Band, Band.id == Booking.band_id).where(
        Booking.status == "confirmed", Booking.purpose != "staff", Booking.booking_date.between(start, end)
    ).options(selectinload(Booking.band), selectinload(Booking.created_by))
    if permitted is not None:
        query = query.where(or_(Band.group_id.in_(permitted), Booking.band_id.is_(None) & User.group_id.in_(permitted)))
    rows = (await session.scalars(query.order_by(Booking.booking_date, Booking.start_time))).all()
    people = {}
    band_minutes = defaultdict(int)
    for booking in rows:
        actor = booking.created_by
        count = bookings._duration_minutes(booking.start_time, booking.end_time)
        person = people.setdefault(actor.id, {
            "telegram_id": actor.telegram_id, "name": person_name(actor), "minutes": 0, "personal": 0, "bands": {}, "bookings": [],
        })
        person["minutes"] += count
        person["bookings"].append({
            "date": booking.booking_date, "start": booking.start_time, "end": booking.end_time,
            "song_title": booking.song_title, "band": booking.band.name if booking.band else None,
        })
        if booking.band:
            entry = person["bands"].setdefault(booking.band.id, {"name": booking.band.name, "minutes": 0})
            entry["minutes"] += count
            band_minutes[booking.band.id] += count
        else:
            person["personal"] += count
    average = sum(row["minutes"] for row in people.values()) / max(1, len(people))
    weekly_limit = await bookings.get_weekly_booking_limit_minutes(session)
    exhausted = {band_id for band_id, minutes in band_minutes.items() if 0 < weekly_limit <= minutes}
    personal_users = {key for key, row in people.items() if row["personal"]}
    flagged_users = set()
    if exhausted and personal_users:
        flagged_users = set((await session.scalars(select(BandMember.user_id).where(
            BandMember.band_id.in_(exhausted), BandMember.user_id.in_(personal_users)
        ))).all())
    for key, row in people.items():
        row["double_average"] = row["minutes"] >= average * 2
        row["personal_at_band_limit"] = key in flagged_users
    return {"start": start, "end": end, "average": average, "people": sorted(people.values(), key=lambda row: -row["minutes"])}
