from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.timezone import now_local
from app.db.models import AvailableDay, Band, BandMember, Booking, BookingStatus, ClubSetting, UserStatus
from app.services.outbox import commit_and_publish
from app.services.permissions import can_manage_schedule, has_permission, holds_admin_role, require_permission
from app.services.schedule_history import display_name, person_name, record_change, snapshot
from app.services.weeks import is_date_open_for_booking
from app.services.errors import ConflictError, ForbiddenError, NotFoundError
from app.services.users import get_user_by_telegram_id, require_approved


SCHEDULE_DAYS = 7
DATE_HOURS_PREFIX = "booking_date_hours:"

# How the schedule's week runs (club settings, changed in the Mini App's Settings tab):
#   rolling: today and the next 6 days; a booking may start up to 7 days ahead; a band's weekly limit is the next 7 days.
#   monday:  the calendar week, Monday to Sunday; the next week opens at NEXT_WEEK_DAY/TIME of the current one;
#            a band's weekly limit is per calendar week (the week of the booking's date, past rehearsals included).
WEEK_MODE_KEY = "schedule_week_mode"
NEXT_WEEK_DAY_KEY = "next_week_open_day"  # 0 = Monday … 6 = Sunday
NEXT_WEEK_TIME_KEY = "next_week_open_time"  # HH:MM
WEEK_MODES = ("rolling", "monday")
DEFAULT_NEXT_WEEK_DAY = 6
DEFAULT_NEXT_WEEK_TIME = time(18, 0)


@dataclass(frozen=True)
class Horizon:
    """What the schedule shows and up to when it can be booked, at one moment."""

    mode: str
    first_day: date  # the grid's first column
    last_day: date  # its last column
    bookable_until: datetime  # a booking must start no later than this
    next_week_opens_at: datetime | None = None  # monday mode, while the next week is still closed

    @property
    def days(self) -> list[date]:
        return [self.first_day + timedelta(days=offset) for offset in range((self.last_day - self.first_day).days + 1)]


async def get_week_settings(session: AsyncSession) -> dict:
    result = await session.execute(select(ClubSetting).where(ClubSetting.key.in_([WEEK_MODE_KEY, NEXT_WEEK_DAY_KEY, NEXT_WEEK_TIME_KEY])))
    values = {item.key: item.value for item in result.scalars()}
    mode = values.get(WEEK_MODE_KEY, "rolling")
    try:
        open_day = int(values.get(NEXT_WEEK_DAY_KEY, DEFAULT_NEXT_WEEK_DAY))
        open_time = time.fromisoformat(values.get(NEXT_WEEK_TIME_KEY, DEFAULT_NEXT_WEEK_TIME.strftime("%H:%M")))
    except ValueError:
        open_day, open_time = DEFAULT_NEXT_WEEK_DAY, DEFAULT_NEXT_WEEK_TIME
    return {
        "mode": mode if mode in WEEK_MODES else "rolling",
        "open_day": open_day if 0 <= open_day <= 6 else DEFAULT_NEXT_WEEK_DAY,
        "open_time": open_time,
    }


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def horizon_for(settings: dict, now: datetime) -> Horizon:
    if settings["mode"] != "monday":
        return Horizon("rolling", now.date(), now.date() + timedelta(days=SCHEDULE_DAYS - 1), now + timedelta(days=7))
    monday = week_start(now.date())
    opens_at = datetime.combine(monday + timedelta(days=settings["open_day"]), settings["open_time"])
    last_day = monday + timedelta(days=13 if now >= opens_at else 6)
    return Horizon("monday", monday, last_day, datetime.combine(last_day, time(23, 59)), None if now >= opens_at else opens_at)


async def schedule_horizon(session: AsyncSession, now: datetime | None = None) -> Horizon:
    return horizon_for(await get_week_settings(session), now or now_local())


async def _outside_horizon(session: AsyncSession, booking_date: date, start_dt: datetime, now: datetime) -> str | None:
    """Why a start is not bookable as far as the week goes (None: it is)."""
    horizon = await schedule_horizon(session, now)
    if booking_date < now.date():
        return "Booking date must be within the next 7 days"
    if start_dt <= now:
        return "Booking must start in the future and within the next 7 days"
    if start_dt > horizon.bookable_until:
        if horizon.mode == "monday":
            return "That week is not open for booking yet"
        if booking_date > horizon.bookable_until.date():
            return "Booking date must be within the next 7 days"
        return "Booking must start in the future and within the next 7 days"
    return None


async def seed_default_schedule(session: AsyncSession) -> None:
    existing = await session.execute(select(AvailableDay))
    if existing.scalars().first() is not None:
        return
    for day in range(7):
        session.add(AvailableDay(day_of_week=day, is_enabled=day < 6))
    await session.commit()


def _time_to_minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _minutes_to_time(value: int) -> time:
    return time(value // 60, value % 60)


def _duration_minutes(start_time: time, end_time: time) -> int:
    return _time_to_minutes(end_time) - _time_to_minutes(start_time)


def _overlaps(start_time: time, end_time: time, booked_start: time, booked_end: time) -> bool:
    return start_time < booked_end and end_time > booked_start


PERSONAL_LABEL_PREFIX = "Личная репетиция | "
STAFF_LABEL = "Стафф / кабинет"


def booking_owner_label(booking: Booking) -> str:
    if booking.band is not None:
        return booking.band.name
    if booking.purpose == "personal":
        return f"{PERSONAL_LABEL_PREFIX}{person_name(booking.created_by)}"
    return STAFF_LABEL


def booking_owner_info(booking: Booking) -> dict:
    """Who holds a booking as data, for clients that translate the "Personal rehearsal" / "Staff" labels themselves."""
    if booking.band is not None:
        return {"owner_kind": "band", "owner_person": None}
    if booking.purpose == "personal":
        return {"owner_kind": "personal", "owner_person": person_name(booking.created_by)}
    return {"owner_kind": "staff", "owner_person": None}


def _band_info(booking: Booking) -> dict:
    """Group and responsible person shown next to a booking in the schedule table."""
    band = booking.band
    if band is None:
        return {"group_title": None, "responsible_name": None, "responsible_username": None}
    responsible = band.responsible
    return {
        "group_title": band.group.title if band.group is not None else None,
        "responsible_name": person_name(responsible) if responsible is not None else None,
        "responsible_username": responsible.telegram_username if responsible is not None else None,
    }


def booking_contact(booking: Booking):
    """Who is told about a booking: the band's responsible person; the creator for personal bookings and bands without one."""
    if booking.band is not None and booking.band.responsible is not None:
        return booking.band.responsible
    return booking.created_by


def booking_people(booking: Booking) -> dict:
    """Who answers for a booking in the Mini App: the person who made it. Without a @tag, the band's leader
    (or another member) who has one is offered for writing instead."""
    booker = booking.created_by
    alt = None
    if booker is not None and not booker.telegram_username and booking.band is not None:
        members = sorted(booking.band.members, key=lambda item: (not item.is_owner, item.id))
        found = next((item.user for item in members if item.user is not None and item.user.telegram_username and item.user_id != booker.id), None)
        if found is not None:
            alt = {"telegram_id": found.telegram_id, "name": display_name(found), "username": found.telegram_username}
    return {
        "booker_tid": booker.telegram_id if booker is not None else None,
        "booker_name": display_name(booker) if booker is not None else None,
        "booker_username": booker.telegram_username if booker is not None else None,
        "contact_alt": alt,
    }


def _booking_load_options():
    return (
        selectinload(Booking.band).selectinload(Band.members).selectinload(BandMember.user),
        selectinload(Booking.band).selectinload(Band.responsible),
        selectinload(Booking.band).selectinload(Band.group),
        selectinload(Booking.created_by),
    )


async def _can_manage_booking(session: AsyncSession, user, booking: Booking) -> bool:
    return await can_manage_schedule(session, user, booking)


def _ensure_booking_not_past(booking: Booking) -> None:
    if datetime.combine(booking.booking_date, booking.end_time) <= now_local():
        raise ConflictError("Past bookings cannot be changed")


_BOOKING_LOCK_KEY = 7351001


async def _offer_freed(session: AsyncSession, freed: list[tuple[date, time, time]]) -> None:
    """Tell the waiting list about time that was just freed (lazy import: the waiting list uses this module)."""
    from app.services.waitlist import notify_freed

    await notify_freed(session, freed)


async def _lock_bookings(session: AsyncSession) -> None:
    """Serialize booking writes so overlap checks and inserts are atomic (released on commit/rollback)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BOOKING_LOCK_KEY})


async def _ensure_booking_range_valid(
    session: AsyncSession,
    booking_date: date,
    start_time: time,
    end_time: time,
    privileged: bool = False,
) -> None:
    """Everything that makes a range bookable except it being unoccupied."""
    now = now_local()
    duration = _duration_minutes(start_time, end_time)
    if duration <= 0 or duration % 30 != 0:
        raise ConflictError("Booking duration must be a positive 30-minute step")
    start_dt = datetime.combine(booking_date, start_time)
    reason = await _outside_horizon(session, booking_date, start_dt, now)
    if reason is not None and reason != "Booking must start in the future and within the next 7 days":
        raise ConflictError(reason)
    if not privileged and not await is_date_open_for_booking(session, booking_date, now):
        raise ConflictError("The schedule for that week is not published yet: send a weekly request instead")
    if reason is not None:
        raise ConflictError(reason)
    window_start, window_finish = await get_effective_booking_window(session, booking_date)
    if not within_room_hours(start_time, end_time, (window_start, window_finish)):
        raise ConflictError("Booking is outside room working hours")
    day_result = await session.execute(select(AvailableDay).where(AvailableDay.day_of_week == booking_date.weekday(), AvailableDay.is_enabled.is_(True)))
    if day_result.scalar_one_or_none() is None:
        raise ConflictError("This day is not available")


async def _ensure_booking_time_available(
    session: AsyncSession,
    booking_date: date,
    start_time: time,
    end_time: time,
    exclude_booking_id: int | None = None,
    privileged: bool = False,
) -> None:
    await _ensure_booking_range_valid(session, booking_date, start_time, end_time, privileged)
    stmt = select(Booking).where(Booking.booking_date == booking_date, Booking.status == BookingStatus.CONFIRMED.value)
    if exclude_booking_id is not None:
        stmt = stmt.where(Booking.id != exclude_booking_id)
    booked_result = await session.execute(stmt)
    if any(_overlaps(start_time, end_time, item.start_time, item.end_time) for item in booked_result.scalars()):
        raise ConflictError("Slot is not available")


async def get_weekly_booking_limit_minutes(session: AsyncSession) -> int:
    result = await session.execute(select(ClubSetting).where(ClubSetting.key == "weekly_booking_limit_minutes"))
    setting = result.scalar_one_or_none()
    if setting is None:
        return 240  # read-only: a commit here would release the booking advisory lock mid-operation
    try:
        return int(setting.value)
    except ValueError:
        return 240


async def get_daily_booking_limit_minutes(session: AsyncSession) -> int:
    result = await session.execute(select(ClubSetting).where(ClubSetting.key == "daily_booking_limit_minutes"))
    setting = result.scalar_one_or_none()
    if setting is None:
        return 0
    try:
        return int(setting.value)
    except ValueError:
        return 0


async def get_max_future_bookings_per_band(session: AsyncSession) -> int:
    """Cap on a band's not-yet-started bookings (anti-hoarding); 0 means no cap. Read-only like the other getters."""
    result = await session.execute(select(ClubSetting).where(ClubSetting.key == "max_future_bookings_per_band"))
    setting = result.scalar_one_or_none()
    if setting is None:
        return 0
    try:
        return max(0, int(setting.value))
    except ValueError:
        return 0


async def count_band_future_bookings(session: AsyncSession, band_id: int, now: datetime) -> int:
    result = await session.execute(
        select(Booking).where(
            Booking.band_id == band_id,
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.booking_date >= now.date(),
        )
    )
    return sum(1 for item in result.scalars() if datetime.combine(item.booking_date, item.start_time) > now)


async def get_booking_window_minutes(session: AsyncSession) -> tuple[int, int]:
    result = await session.execute(
        select(ClubSetting).where(ClubSetting.key.in_(["booking_window_start_minutes", "booking_window_end_minutes"]))
    )
    values = {item.key: item.value for item in result.scalars()}
    start = int(values.get("booking_window_start_minutes", "480"))
    end = int(values.get("booking_window_end_minutes", "1260"))
    if start < 0 or end > 24 * 60 or start >= end:
        return 480, 1260
    return start, end


async def list_date_hours(session: AsyncSession, first: date, last: date) -> dict[date, tuple[int, int]]:
    result = await session.execute(
        select(ClubSetting.key, ClubSetting.value).where(
            ClubSetting.key.between(f"{DATE_HOURS_PREFIX}{first}", f"{DATE_HOURS_PREFIX}{last}")
        ).order_by(ClubSetting.key)
    )
    overrides = {}
    for key, value in result:
        start, end = value.split(":")
        overrides[date.fromisoformat(key.removeprefix(DATE_HOURS_PREFIX))] = (int(start), int(end))
    return overrides


def effective_booking_window(default: tuple[int, int], override: tuple[int, int] | None) -> tuple[int, int]:
    if override is None:
        return default
    return max(default[0], override[0]), min(default[1], override[1])


def within_room_hours(start: time, end: time, window: tuple[int, int]) -> bool:
    start_minute, end_minute = window
    end_seconds = _time_to_minutes(end) * 60 + end.second + end.microsecond / 1_000_000
    return _time_to_minutes(start) >= start_minute and end_seconds <= end_minute * 60


async def get_effective_booking_window(session: AsyncSession, target_date: date) -> tuple[int, int]:
    overrides = await list_date_hours(session, target_date, target_date)
    return effective_booking_window(await get_booking_window_minutes(session), overrides.get(target_date))


async def personal_bookings_are_enabled(session: AsyncSession) -> bool:
    result = await session.execute(select(ClubSetting).where(ClubSetting.key == "personal_bookings_enabled"))
    setting = result.scalar_one_or_none()
    return setting is None or setting.value == "1"


async def list_available_slots(
    session: AsyncSession,
    target_date: date,
    duration_minutes: int = 60,
    band_id: int | None = None,
    privileged: bool = False,
) -> list[dict]:
    if duration_minutes <= 0 or duration_minutes % 30 != 0:
        return []
    now = now_local()
    if band_id is not None:
        weekly_limit = await get_weekly_booking_limit_minutes(session)
        used_minutes = await get_band_booked_minutes_in_window(session, band_id, now, target_date=target_date)
        if used_minutes + duration_minutes > weekly_limit:
            return []
        daily_limit = await get_daily_booking_limit_minutes(session)
        if daily_limit > 0:
            used_day_minutes = await get_band_booked_minutes_on_date(session, band_id, target_date)
            if used_day_minutes + duration_minutes > daily_limit:
                return []
    horizon = await schedule_horizon(session, now)
    if target_date < now.date() or target_date > horizon.bookable_until.date():
        return []
    if not privileged and not await is_date_open_for_booking(session, target_date, now):
        return []
    day = target_date.weekday()
    day_result = await session.execute(select(AvailableDay).where(AvailableDay.day_of_week == day, AvailableDay.is_enabled.is_(True)))
    if day_result.scalar_one_or_none() is None:
        return []
    booked_result = await session.execute(
        select(Booking).where(Booking.booking_date == target_date, Booking.status == BookingStatus.CONFIRMED.value)
    )
    booked = [(item.start_time, item.end_time) for item in booked_result.scalars()]
    window_end = horizon.bookable_until
    window_start, window_finish = await get_effective_booking_window(session, target_date)
    result = []
    generated_id = 1
    start = window_start
    while start + duration_minutes <= window_finish:
        slot_start = _minutes_to_time(start)
        slot_end = _minutes_to_time(start + duration_minutes)
        slot_start_dt = datetime.combine(target_date, slot_start)
        if slot_start_dt <= now or slot_start_dt > window_end:
            start += 30
            continue
        if any(_overlaps(slot_start, slot_end, booked_start, booked_end) for booked_start, booked_end in booked):
            start += 30
            continue
        result.append(
            {
                "id": generated_id,
                "day_of_week": day,
                "start_time": slot_start,
                "end_time": slot_end,
                "is_enabled": True,
            }
        )
        generated_id += 1
        start += 30
    return result


async def get_band_booked_minutes_in_window(
    session: AsyncSession, band_id: int, now: datetime, exclude_booking_id: int | None = None, target_date: date | None = None
) -> int:
    """What counts against a band's weekly limit: in the rolling week its bookings of the next 7 days; with weeks from
    Monday all its bookings of the calendar week of `target_date` (default: this week), past ones included."""
    if (await get_week_settings(session))["mode"] == "monday":
        monday = week_start(target_date or now.date())
        stmt = select(Booking).where(
            Booking.band_id == band_id,
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.booking_date >= monday,
            Booking.booking_date <= monday + timedelta(days=6),
        )
        if exclude_booking_id is not None:
            stmt = stmt.where(Booking.id != exclude_booking_id)
        return sum(_duration_minutes(item.start_time, item.end_time) for item in (await session.execute(stmt)).scalars())
    window_end = now + timedelta(days=7)
    stmt = select(Booking).where(
        Booking.band_id == band_id,
        Booking.status == BookingStatus.CONFIRMED.value,
        Booking.booking_date >= now.date(),
        Booking.booking_date <= window_end.date(),
    )
    if exclude_booking_id is not None:
        stmt = stmt.where(Booking.id != exclude_booking_id)
    result = await session.execute(stmt)
    total = 0
    for booking in result.scalars():
        booking_start = datetime.combine(booking.booking_date, booking.start_time)
        if booking_start <= now or booking_start > window_end:
            continue
        total += _duration_minutes(booking.start_time, booking.end_time)
    return total


async def get_band_booked_minutes_on_date(
    session: AsyncSession, band_id: int, target_date: date, exclude_booking_id: int | None = None
) -> int:
    stmt = select(Booking).where(
        Booking.band_id == band_id,
        Booking.status == BookingStatus.CONFIRMED.value,
        Booking.booking_date == target_date,
    )
    if exclude_booking_id is not None:
        stmt = stmt.where(Booking.id != exclude_booking_id)
    result = await session.execute(stmt)
    return sum(_duration_minutes(booking.start_time, booking.end_time) for booking in result.scalars())


async def can_exceed_limit(session: AsyncSession, user, band: Band | None) -> bool:
    """Holders of `bookings.manage` (for the club or the band's group) may book past a band's weekly limit;
    the history marks such a booking «сверх лимита»."""
    return band is not None and await has_permission(session, user, "bookings.manage", band.group_id)


async def get_booking_limit_status(session: AsyncSession, telegram_id: int, band_id: int, target_date: date | None = None) -> dict:
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    require_approved(user)
    member_result = await session.execute(select(BandMember).where(BandMember.band_id == band_id, BandMember.user_id == user.id))
    if member_result.scalar_one_or_none() is None:
        raise ForbiddenError("You are not a member of this band")
    now = now_local()
    limit = await get_weekly_booking_limit_minutes(session)
    used = await get_band_booked_minutes_in_window(session, band_id, now, target_date=target_date)
    remaining = max(0, limit - used)
    daily_limit = await get_daily_booking_limit_minutes(session)
    daily_used = await get_band_booked_minutes_on_date(session, band_id, target_date) if target_date is not None else 0
    daily_remaining = max(0, daily_limit - daily_used) if daily_limit > 0 else 0
    return {
        "weekly_limit_minutes": limit,
        "used_minutes": used,
        "remaining_minutes": remaining,
        "daily_limit_minutes": daily_limit,
        "daily_used_minutes": daily_used,
        "daily_remaining_minutes": daily_remaining,
    }


async def create_booking(
    session: AsyncSession,
    telegram_id: int,
    band_id: int | None,
    booking_date: date,
    start_time: time,
    end_time: time,
    purpose: str,
    song_title: str | None,
) -> Booking:
    from app.services.audit import log_action

    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    require_approved(user)
    if band_id is None:
        if purpose != "personal":
            raise ConflictError("Personal booking must use personal purpose")
        if not await personal_bookings_are_enabled(session):
            raise ForbiddenError("Personal bookings are disabled")
    else:
        if purpose == "personal":
            raise ConflictError("Band booking cannot use personal purpose")
        member_result = await session.execute(select(BandMember).where(BandMember.band_id == band_id, BandMember.user_id == user.id))
        if member_result.scalar_one_or_none() is None:
            raise ForbiddenError("You are not a member of this band")
    duration = _duration_minutes(start_time, end_time)
    if duration <= 0 or duration % 30 != 0:
        raise ConflictError("Booking duration must be a positive 30-minute step")
    await _lock_bookings(session)
    if band_id is not None:
        max_future = await get_max_future_bookings_per_band(session)
        if max_future > 0 and await count_band_future_bookings(session, band_id, now_local()) >= max_future:
            raise ConflictError(f"Too many future bookings: at most {max_future} per band")
    # Whether the time is free; the band's limits are checked below, so their own message (or «сверх лимита») applies.
    slots = await list_available_slots(session, booking_date, duration)
    if not any(slot["start_time"] == start_time and slot["end_time"] == end_time for slot in slots):
        week = await _outside_horizon(session, booking_date, datetime.combine(booking_date, start_time), now_local())
        raise ConflictError(week if week == "That week is not open for booking yet" else "Slot is not available")
    over_limit = False
    if band_id is not None:
        now = now_local()
        band = await session.get(Band, band_id)
        weekly_limit = await get_weekly_booking_limit_minutes(session)
        used_minutes = await get_band_booked_minutes_in_window(session, band_id, now, target_date=booking_date)
        if used_minutes + duration > weekly_limit:
            if not await can_exceed_limit(session, user, band):
                raise ConflictError(f"Weekly booking limit exceeded: {weekly_limit / 60:g}h per band")
            over_limit = True
        daily_limit = await get_daily_booking_limit_minutes(session)
        if daily_limit > 0 and await get_band_booked_minutes_on_date(session, band_id, booking_date) + duration > daily_limit:
            if not await can_exceed_limit(session, user, band):
                raise ConflictError(f"Daily booking limit exceeded: {daily_limit / 60:g}h per band")
            over_limit = True
    booking = Booking(
        band_id=band_id,
        created_by_id=user.id,
        booking_date=booking_date,
        start_time=start_time,
        end_time=end_time,
        purpose=purpose,
        song_title=song_title,
    )
    session.add(booking)
    await session.flush()
    await log_action(
        session,
        user.id,
        "booking.create",
        "booking",
        booking.id,
        f"Создал бронь: {'личная' if band_id is None else f'коллектив #{band_id}'}, {booking_date.isoformat()} {start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')}, {song_title or 'песня не указана'}"
        + (" (сверх лимита)" if over_limit else ""),
    )
    await record_change(session, booking, "created", user, reason="сверх лимита" if over_limit else None)
    await commit_and_publish(session)
    await session.refresh(booking)
    return booking


async def create_staff_booking(
    session: AsyncSession,
    telegram_id: int,
    booking_date: date,
    start_time: time,
    end_time: time,
    title: str,
) -> Booking:
    from app.services.audit import log_action

    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    await require_permission(session, user, "bookings.priority")
    duration = _duration_minutes(start_time, end_time)
    if duration <= 0 or duration % 30 != 0:
        raise ConflictError("Booking duration must be a positive 30-minute step")
    await _lock_bookings(session)
    slots = await list_available_slots(session, booking_date, duration, privileged=True)
    if not any(slot["start_time"] == start_time and slot["end_time"] == end_time for slot in slots):
        raise ConflictError("Slot is not available")
    booking = Booking(
        band_id=None,
        created_by_id=user.id,
        booking_date=booking_date,
        start_time=start_time,
        end_time=end_time,
        purpose="staff",
        song_title=title,
        source="staff",
    )
    session.add(booking)
    await session.flush()
    await log_action(
        session,
        user.id,
        "booking.staff_create",
        "booking",
        booking.id,
        f"Занял кабинет: {booking_date.isoformat()} {start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')}, {title}",
    )
    await record_change(session, booking, "created", user)
    await commit_and_publish(session)
    await session.refresh(booking)
    return booking


PRIORITY_HORIZON_DAYS = 30


async def _require_priority_rights(session: AsyncSession, user) -> None:
    if not await has_permission(session, user, "bookings.priority"):
        raise ForbiddenError("Only DSVR or admins can take over time")


async def _validate_priority_slot(session: AsyncSession, booking_date: date, start_time: time, end_time: time) -> None:
    duration = _duration_minutes(start_time, end_time)
    if duration <= 0 or duration % 30 != 0:
        raise ConflictError("Booking duration must be a positive 30-minute step")
    now = now_local()
    start_dt = datetime.combine(booking_date, start_time)
    if start_dt <= now:
        raise ConflictError("Start time must be in the future")
    if booking_date > (now + timedelta(days=PRIORITY_HORIZON_DAYS)).date():
        raise ConflictError(f"Date must be within the next {PRIORITY_HORIZON_DAYS} days")
    window_start, window_finish = await get_effective_booking_window(session, booking_date)
    if not within_room_hours(start_time, end_time, (window_start, window_finish)):
        raise ConflictError("Booking is outside room working hours")


async def _overlapping_confirmed(session: AsyncSession, booking_date: date, start_time: time, end_time: time) -> list[Booking]:
    result = await session.execute(
        select(Booking)
        .where(Booking.booking_date == booking_date, Booking.status == BookingStatus.CONFIRMED.value)
        .options(*_booking_load_options())
        .order_by(Booking.start_time)
    )
    return [item for item in result.scalars().unique() if _overlaps(start_time, end_time, item.start_time, item.end_time)]


def _preempted_row(booking: Booking) -> dict:
    return {
        "id": booking.id,
        "band_name": booking_owner_label(booking),
        **booking_owner_info(booking),
        "booking_date": booking.booking_date.isoformat(),
        "start_time": booking.start_time.isoformat(),
        "end_time": booking.end_time.isoformat(),
        "song_title": booking.song_title,
        **_band_info(booking),
    }


def _remaining_pieces(booking: Booking, start_time: time, end_time: time) -> list[tuple[time, time]]:
    """What is left of `booking` once [start_time, end_time) is closed: nothing, one shorter piece or two."""
    return [
        (left, right)
        for left, right in ((booking.start_time, min(booking.end_time, start_time)), (max(booking.start_time, end_time), booking.end_time))
        if left < right
    ]


def _outcome(pieces: list[tuple[time, time]]) -> dict:
    kind = "cancel" if not pieces else "split" if len(pieces) > 1 else "trim"
    return {"kind": kind, "pieces": [{"from": left.strftime("%H:%M"), "to": right.strftime("%H:%M")} for left, right in pieces]}


def format_minutes(language: str, minutes: int) -> str:
    """«1 ч 30 мин» in the person's language."""
    from app.bot.i18n import t

    hours, rest = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(t(language, "closure.hours").format(n=hours))
    if rest or not hours:
        parts.append(t(language, "closure.minutes").format(n=rest))
    return " ".join(parts)


def closure_notice_text(
    language: str, booking: Booking, start_time: time, end_time: time, title: str, by_admin: bool, pieces: list[tuple[time, time]]
) -> str:
    """One message for every outcome of closing the room over a rehearsal; the Mini App previews the same text."""
    from app.bot.i18n import t

    when = (
        f"{t(language, f'webapp.weekday.{booking.booking_date.weekday()}').lower()} {booking.booking_date:%d.%m}, "
        f"{start_time:%H:%M}–{end_time:%H:%M}"
    )
    song = f"«{booking.song_title}»" if booking.song_title else ""
    name = f"{song} ({booking.band.name})" if song and booking.band is not None else song or (f"«{booking.band.name}»" if booking.band else "")
    left = f" {t(language, 'closure.and')} ".join(f"{a:%H:%M}–{b:%H:%M}" for a, b in pieces)
    outcome = t(language, "closure.cancelled" if not pieces else "closure.split" if len(pieces) > 1 else "closure.trimmed").format(left=left)
    lost = _duration_minutes(booking.start_time, booking.end_time) - sum(_duration_minutes(a, b) for a, b in pieces)
    back = " " + t(language, "closure.returned").format(time=format_minutes(language, lost)) if booking.band_id is not None and lost > 0 else ""
    return t(language, "closure.notice").format(
        when=when,
        who=t(language, "closure.by_admin" if by_admin else "closure.by_dsvr"),
        why=title,
        name=f" {name}" if name else "",
        outcome=outcome,
        back=back,
    )


async def preview_priority_booking(
    session: AsyncSession, telegram_id: int, booking_date: date, start_time: time, end_time: time
) -> list[dict]:
    """Bookings the closure would touch, each with its `outcome` (cancel / trim / split); nothing is changed."""
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    await _require_priority_rights(session, user)
    await _validate_priority_slot(session, booking_date, start_time, end_time)
    by_admin = await holds_admin_role(session, user)
    rows = []
    for item in await _overlapping_confirmed(session, booking_date, start_time, end_time):
        pieces = _remaining_pieces(item, start_time, end_time)
        # The message its people will get, in the caller's language; the client puts the typed reason in place of {reason}.
        template = closure_notice_text(user.language, item, start_time, end_time, "{reason}", by_admin, pieces)
        rows.append({**_preempted_row(item), "outcome": _outcome(pieces), "notice_template": template})
    return rows


def _closure_recipients(booking: Booking, actor) -> list:
    """Whoever booked it and, for a band, its members: the rehearsal is theirs. The actor is not told."""
    people = {booking.created_by_id: booking.created_by}
    if booking.band is not None:
        for member in booking.band.members:
            people.setdefault(member.user_id, member.user)
    return [
        person
        for person in people.values()
        if person is not None and person.id != actor.id and person.status == UserStatus.APPROVED.value
    ]


async def create_priority_booking(
    session: AsyncSession,
    telegram_id: int,
    booking_date: date,
    start_time: time,
    end_time: time,
    title: str,
) -> dict:
    """DSVR or an admin closes the room. What the closure covers is taken from the rehearsals under it: a rehearsal
    inside it is cancelled, one that sticks out is shortened to what is left, one around it is split in two. Their
    people get one notice each (`closure_notice_text`); nobody is asked."""
    from app.db.models import ReminderSend
    from app.services import notices
    from app.services.audit import log_action

    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    await _require_priority_rights(session, user)
    by_admin = await holds_admin_role(session, user)
    await _lock_bookings(session)
    await _validate_priority_slot(session, booking_date, start_time, end_time)
    affected = await _overlapping_confirmed(session, booking_date, start_time, end_time)
    cancelled_rows = []
    reason = f"Вытеснено {'админом' if by_admin else 'ДСВР'}: {title}"[:255]
    for item in affected:
        pieces = _remaining_pieces(item, start_time, end_time)
        cancelled_rows.append({**_preempted_row(item), "outcome": _outcome(pieces)})
        texts = [(person, closure_notice_text(person.language, item, start_time, end_time, title, by_admin, pieces))
                 for person in _closure_recipients(item, user)]
        before = snapshot(item)
        if not pieces:
            item.status = BookingStatus.CANCELLED.value
            item.cancelled_by_id = user.id
            item.cancel_reason = reason
            await record_change(session, item, "preempted", user, before=before, reason=reason, notify=False)
        else:
            moved_start = pieces[0][0] != item.start_time
            item.start_time, item.end_time = pieces[0]
            if moved_start:  # the reminders were about the old start
                item.reminded_evening_at = item.reminded_soon_at = None
                await session.execute(delete(ReminderSend).where(ReminderSend.booking_id == item.id))
            await record_change(session, item, "updated", user, before=before, reason=reason, notify=False)
            for left, right in pieces[1:]:
                rest = Booking(
                    band_id=item.band_id,
                    created_by_id=item.created_by_id,
                    booking_date=item.booking_date,
                    start_time=left,
                    end_time=right,
                    purpose=item.purpose,
                    song_title=item.song_title,
                    source=item.source,
                )
                session.add(rest)
                await session.flush()
                await record_change(session, rest, "created", user, reason=reason, notify=False)
        for person, text in texts:
            notices.tell(session, person, text)
    booking = Booking(
        band_id=None,
        created_by_id=user.id,
        booking_date=booking_date,
        start_time=start_time,
        end_time=end_time,
        purpose="staff",
        song_title=title,
        source="staff" if by_admin else "dsvr",
    )
    session.add(booking)
    await session.flush()
    window = f"{booking_date.isoformat()} {start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')}"
    changed = sum(1 for row in cancelled_rows if row["outcome"]["kind"] != "cancel")
    await log_action(
        session,
        user.id,
        "booking.staff_create" if by_admin else "booking.priority_create",
        "booking",
        booking.id,
        f"{'Админ' if by_admin else 'ДСВР'} занял кабинет: {window}, {title}; "
        f"отменено броней: {len(cancelled_rows) - changed}, сокращено: {changed}",
    )
    await record_change(
        session,
        booking,
        "created",
        user,
        reason=f"{'Админ занял время' if by_admin else 'Приоритет ДСВР'}, отменено броней: {len(cancelled_rows) - changed}"
        + (f", сокращено: {changed}" if changed else ""),
    )
    await commit_and_publish(session)
    await session.refresh(booking)
    return {"booking": booking, "cancelled": cancelled_rows}


async def delete_booking(session: AsyncSession, telegram_id: int, booking_id: int) -> dict:
    from app.services.audit import log_action

    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    await _lock_bookings(session)
    result = await session.execute(
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.band), selectinload(Booking.created_by))
    )
    booking = result.scalar_one_or_none()
    if booking is None:
        raise NotFoundError("Booking not found")
    if not await _can_manage_booking(session, user, booking):
        raise ForbiddenError("You cannot manage this booking")
    if booking.status != BookingStatus.CONFIRMED.value:
        raise ConflictError("Booking is already cancelled")
    _ensure_booking_not_past(booking)
    band_name = booking_owner_label(booking)
    created_by = person_name(booking.created_by)
    deleted = {
        "id": booking.id,
        "band_name": band_name,
        "created_by": created_by,
        "booking_date": booking.booking_date.isoformat(),
        "start_time": booking.start_time.isoformat(),
        "end_time": booking.end_time.isoformat(),
        "purpose": booking.purpose,
        "song_title": booking.song_title,
    }
    await log_action(
        session,
        user.id,
        "booking.delete",
        "booking",
        booking.id,
        f"Удалил бронь: {band_name}, {booking.booking_date.isoformat()} {booking.start_time.strftime('%H:%M')}-{booking.end_time.strftime('%H:%M')}",
    )
    before = snapshot(booking)
    booking.status = BookingStatus.CANCELLED.value
    booking.cancelled_by_id = user.id
    await record_change(session, booking, "cancelled", user, before=before)
    await _offer_freed(session, [(booking.booking_date, booking.start_time, booking.end_time)])
    await commit_and_publish(session)
    return deleted


async def update_booking(
    session: AsyncSession,
    telegram_id: int,
    booking_id: int,
    booking_date: date | None = None,
    start_time: time | None = None,
    end_time: time | None = None,
    purpose: str | None = None,
    song_title: str | None = None,
    authorized: bool = False,
    commit: bool = True,
    change_owner: bool = False,
    band_id: int | None = None,
) -> Booking:
    """Edit a booking. `authorized` skips the rights check for callers that did their own (an accepted move
    request); `commit=False` leaves the transaction open so the caller can commit it together with its own rows.
    With `change_owner` the booking moves to `band_id` (None: a personal rehearsal of the person who booked it)."""
    from app.services.audit import log_action

    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    await _lock_bookings(session)
    result = await session.execute(
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.band), selectinload(Booking.created_by))
    )
    booking = result.scalar_one_or_none()
    if booking is None:
        raise NotFoundError("Booking not found")
    require_approved(user)
    if not authorized and not await _can_manage_booking(session, user, booking):
        raise ForbiddenError("You cannot manage this booking")
    if booking.status != BookingStatus.CONFIRMED.value:
        raise ConflictError("Cancelled booking cannot be changed")
    _ensure_booking_not_past(booking)
    before = snapshot(booking)
    if change_owner and band_id != booking.band_id:
        await _change_owner(session, user, booking, band_id, start_time or booking.start_time, end_time or booking.end_time, booking_date or booking.booking_date)
        if band_id is None:
            purpose = "personal"
        elif (purpose or booking.purpose) == "personal":
            purpose = "self"  # a personal rehearsal handed to a band becomes the band's own; a concert one stays a concert one
    if purpose is not None:
        if booking.band_id is not None and purpose in {"staff", "personal"}:
            raise ConflictError("Band booking must use concert or self purpose")
        if booking.band_id is None and purpose in {"concert", "self"}:
            raise ConflictError("Booking without a band must use personal or staff purpose")
    new_date = booking_date or booking.booking_date
    new_start = start_time or booking.start_time
    new_end = end_time or booking.end_time
    if booking_date is not None or start_time is not None or end_time is not None:
        privileged = await has_permission(session, user, "bookings.priority")
        await _ensure_booking_time_available(session, new_date, new_start, new_end, booking.id, privileged=privileged)
        if booking.band_id is not None and not privileged:
            new_duration = _duration_minutes(new_start, new_end)
            weekly_limit = await get_weekly_booking_limit_minutes(session)
            used = await get_band_booked_minutes_in_window(session, booking.band_id, now_local(), booking.id, target_date=new_date)
            if used + new_duration > weekly_limit:
                raise ConflictError(f"Weekly booking limit exceeded: {weekly_limit / 60:g}h per band")
            daily_limit = await get_daily_booking_limit_minutes(session)
            if daily_limit > 0:
                used_day = await get_band_booked_minutes_on_date(session, booking.band_id, new_date, booking.id)
                if used_day + new_duration > daily_limit:
                    raise ConflictError(f"Daily booking limit exceeded: {daily_limit / 60:g}h per band")
        booking.booking_date = new_date
        booking.start_time = new_start
        booking.end_time = new_end
    if purpose is not None:
        booking.purpose = purpose
    if song_title is not None:
        booking.song_title = song_title or None
    await log_action(
        session,
        user.id,
        "booking.update",
        "booking",
        booking.id,
        f"Изменил бронь #{booking.id}: {booking.booking_date.isoformat()} {booking.start_time.strftime('%H:%M')}-{booking.end_time.strftime('%H:%M')}",
    )
    await record_change(session, booking, "updated", user, before=before)
    old_slot = (date.fromisoformat(before["date"]), time.fromisoformat(before["start"]), time.fromisoformat(before["end"]))
    if old_slot != (booking.booking_date, booking.start_time, booking.end_time):
        await _offer_freed(session, [old_slot])
        booking.reminded_evening_at = booking.reminded_soon_at = None  # remind about the new time (services/reminders.py)
        from app.db.models import ReminderSend

        await session.execute(delete(ReminderSend).where(ReminderSend.booking_id == booking.id))
    if commit:
        await commit_and_publish(session)
        await session.refresh(booking)
    else:
        await session.flush()
    return booking


async def _change_owner(session: AsyncSession, user, booking: Booking, band_id: int | None, start: time, end: time, day: date) -> None:
    """Move a booking to another band or make it a personal rehearsal; the new band's weekly limit must cover it."""
    if booking.purpose == "staff":
        raise ConflictError("This booking cannot be moved")
    if band_id is None:
        if not await personal_bookings_are_enabled(session):
            raise ForbiddenError("Personal bookings are disabled")
        booking.band_id = None
        booking.band = None
        return
    band = await session.get(Band, band_id)
    if band is None:
        raise NotFoundError("Band not found")
    member = await session.scalar(select(BandMember).where(BandMember.band_id == band_id, BandMember.user_id == user.id))
    if member is None and not await has_permission(session, user, "bookings.manage", band.group_id):
        raise ForbiddenError("You are not a member of this band")
    limit = await get_weekly_booking_limit_minutes(session)
    used = await get_band_booked_minutes_in_window(session, band_id, now_local(), booking.id, target_date=day)
    if used + _duration_minutes(start, end) > limit and not await can_exceed_limit(session, user, band):
        raise ConflictError(f"Weekly booking limit exceeded: {limit / 60:g}h per band")
    booking.band_id = band_id
    booking.band = band


async def owner_options(session: AsyncSession, user, booking_id: int) -> list[dict]:
    """Owners an edited booking may move to (see `update_booking(change_owner=True)`), with each band's weekly limit
    and its use without this booking. Staff time and bookings the viewer cannot change have none."""
    booking = await session.scalar(select(Booking).where(Booking.id == booking_id).options(*_booking_load_options()))
    if booking is None or booking.purpose == "staff" or not await _can_manage_booking(session, user, booking):
        return []
    current_group = booking.band.group_id if booking.band is not None else user.group_id
    if await has_permission(session, user, "bookings.manage", current_group):
        stmt = select(Band).where(Band.group_id == current_group) if current_group is not None else select(Band)
    else:
        stmt = select(Band).join(BandMember).where(BandMember.user_id == user.id)
    bands = {band.id: band for band in (await session.scalars(stmt.order_by(Band.id))).unique()}
    if booking.band is not None:
        bands.setdefault(booking.band.id, booking.band)
    limit = await get_weekly_booking_limit_minutes(session)
    now = now_local()
    options = [
        {
            "kind": "band",
            "id": band.id,
            "label": band.name,
            "limit_minutes": limit,
            "used_minutes": await get_band_booked_minutes_in_window(session, band.id, now, booking.id, target_date=booking.booking_date),
        }
        for band in bands.values()
    ]
    if await personal_bookings_are_enabled(session):
        options.append({"kind": "personal", "id": None, "label": f"Личная репетиция · {display_name(booking.created_by)}", "limit_minutes": 0, "used_minutes": 0})
    return options


async def list_my_booking_rows(session: AsyncSession, telegram_id: int) -> list[dict]:
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        return []
    stmt = (
        select(Booking)
        .outerjoin(BandMember, BandMember.band_id == Booking.band_id)
        .where(
            Booking.status == BookingStatus.CONFIRMED.value,
            or_(
                Booking.created_by_id == user.id,
                BandMember.user_id == user.id,
            ),
        )
        .options(*_booking_load_options())
        .order_by(Booking.booking_date, Booking.start_time)
    )
    result = await session.execute(stmt)
    rows = []
    now = now_local()
    for booking in result.scalars().unique():
        if datetime.combine(booking.booking_date, booking.end_time) <= now:
            continue
        created_by = booking.created_by
        rows.append(
            {
                "id": booking.id,
                "band_id": booking.band_id,
                "band_name": booking_owner_label(booking),
                **booking_owner_info(booking),
                "created_by": person_name(created_by),
                "booking_date": booking.booking_date,
                "start_time": booking.start_time,
                "end_time": booking.end_time,
                "purpose": booking.purpose,
                "song_title": booking.song_title,
                "status": booking.status,
                "can_manage": await _can_manage_booking(session, user, booking),
                **_band_info(booking),
                **booking_people(booking),
            }
        )
    return rows


async def list_schedule(session: AsyncSession, viewer=None) -> list[dict]:
    """Confirmed bookings still to come within the schedule's days (`schedule_horizon`); with a `viewer` each row
    also says whether they may change it."""
    now = now_local()
    horizon = await schedule_horizon(session, now)
    window_end = datetime.combine(horizon.last_day, time(23, 59)) if horizon.mode == "monday" else now + timedelta(days=7)
    result = await session.execute(
        select(Booking)
        .where(
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.booking_date >= now.date(),
            Booking.booking_date <= window_end.date(),
        )
        .options(*_booking_load_options())
        .order_by(Booking.booking_date, Booking.start_time)
    )
    rows = []
    for booking in result.scalars().unique():
        slot_start = datetime.combine(booking.booking_date, booking.start_time)
        if slot_start <= now or slot_start > window_end:
            continue
        created_by = booking.created_by
        rows.append(
            {
                "id": booking.id,
                "band_id": booking.band_id,
                "band_name": booking_owner_label(booking),
                **booking_owner_info(booking),
                "created_by": person_name(created_by),
                "booking_date": booking.booking_date,
                "start_time": booking.start_time,
                "end_time": booking.end_time,
                "purpose": booking.purpose,
                "song_title": booking.song_title,
                "status": booking.status,
                **({"can_manage": await _can_manage_booking(session, viewer, booking)} if viewer is not None else {}),
                **_band_info(booking),
                **booking_people(booking),
            }
        )
    return rows


async def list_day_closures(session: AsyncSession) -> list[dict]:
    days = (await schedule_horizon(session)).days
    result = await session.execute(select(AvailableDay).where(AvailableDay.is_enabled.is_(False)))
    closed_by_weekday = {item.day_of_week: item for item in result.scalars()}
    rows = []
    for day in days:
        closed_day = closed_by_weekday.get(day.weekday())
        if closed_day is None:
            continue
        rows.append(
            {
                "date": day,
                "day_of_week": closed_day.day_of_week,
                "occupied_by": closed_day.occupied_by or None,
            }
        )
    return rows
