"""«Часы» in the admin's history tab: who booked how much in a calendar week (this one and the three before).

A fact to talk about, not a limit: nothing is refused because of it. A band's rehearsal counts to whoever booked it;
the room's own time (staff) is left out. A person is flagged by the client when they booked twice the average, and here
(`full_bands`, this week only) when they have personal hours while one of their bands has used up its weekly limit.
"""

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.timezone import now_local
from app.db.models import Band, Booking, BookingStatus, User
from app.services import bookings as booking_service
from app.services.audit import who
from app.services.permissions import permitted_group_ids

WEEKS_BACK = 3


def week_start(day: date, offset: int = 0) -> date:
    return day - timedelta(days=day.weekday()) + timedelta(weeks=offset)


def _minutes(item: Booking) -> int:
    return booking_service._duration_minutes(item.start_time, item.end_time)


async def week_report(session: AsyncSession, viewer: User, offset: int) -> dict:
    offset = max(-WEEKS_BACK, min(0, offset))
    now = now_local()
    first = week_start(now.date(), -WEEKS_BACK)
    stmt = (
        select(Booking)
        .where(
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.purpose != "staff",
            Booking.booking_date >= first,
            Booking.booking_date < week_start(now.date(), 1),
        )
        .options(selectinload(Booking.band), selectinload(Booking.created_by))
        .order_by(Booking.booking_date, Booking.start_time)
    )
    groups = await permitted_group_ids(session, viewer, "schedule.history")
    found = list((await session.execute(stmt)).scalars())
    if groups is not None:
        found = [
            item for item in found
            if (item.band.group_id if item.band is not None else item.created_by.group_id) in groups
        ]
    start = week_start(now.date(), offset)
    end = start + timedelta(days=7)
    rows: dict[int, dict] = {}
    weeks: dict[int, list[int]] = {}
    for item in found:
        index = -((item.booking_date - week_start(now.date())).days // 7)  # 0 = this week, 1 = the one before...
        weeks.setdefault(item.created_by_id, [0] * (WEEKS_BACK + 1))[index] += _minutes(item)
        if not start <= item.booking_date < end:
            continue
        person = item.created_by
        row = rows.setdefault(item.created_by_id, {
            "telegram_id": person.telegram_id,
            "name": who(person),
            "telegram_username": person.telegram_username,
            "minutes": 0,
            "personal_minutes": 0,
            "bands": {},
            "bookings": [],
        })
        row["minutes"] += _minutes(item)
        if item.band is None:
            row["personal_minutes"] += _minutes(item)
        else:
            row["bands"][item.band.name] = row["bands"].get(item.band.name, 0) + _minutes(item)
        row["bookings"].append({
            "date": item.booking_date.isoformat(),
            "from": item.start_time.strftime("%H:%M"),
            "to": item.end_time.strftime("%H:%M"),
            "owner": item.band.name if item.band is not None else "личная",
            "song": item.song_title,
            "past": datetime.combine(item.booking_date, item.end_time) <= now,
        })
    full = await _bands_without_limit(session, now) if offset == 0 else {}
    result = []
    for user_id, row in rows.items():
        result.append({
            **row,
            "bands": [{"name": name, "minutes": minutes} for name, minutes in row["bands"].items()],
            "full_bands": sorted(full.get(user_id, [])) if row["personal_minutes"] else [],
            "weeks": weeks[user_id],
        })
    result.sort(key=lambda row: (-row["minutes"], row["name"]))
    return {
        "offset": offset,
        "from": f"{start:%d.%m}",
        "to": f"{end - timedelta(days=1):%d.%m}",
        "rows": result,
        "total_minutes": sum(row["minutes"] for row in result),
    }


async def _bands_without_limit(session: AsyncSession, now: datetime) -> dict[int, list[str]]:
    """users.id → names of their bands that have no weekly limit left right now."""
    limit = await booking_service.get_weekly_booking_limit_minutes(session)
    if limit <= 0:
        return {}
    bands = (await session.execute(select(Band).options(selectinload(Band.members)))).scalars()
    full: dict[int, list[str]] = {}
    for band in bands:
        if await booking_service.get_band_booked_minutes_in_window(session, band.id, now) < limit:
            continue
        for member in band.members:
            full.setdefault(member.user_id, []).append(band.name)
    return full
