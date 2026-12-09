"""Remind people of their rehearsals: the evening before (from EVENING_AT) and/or shortly before the start.

Each person picks when (`users.reminder_offsets`): the evening before at EVENING_AT and/or 3 h, 2 h, 1 h, 30 min ahead;
`reminder_sends` remembers what went to whom. A background job (`main.run_rehearsal_reminders`, every few minutes) calls
`send_reminders`. A band rehearsal reminds
every member of the band and its responsible person, a personal one its author; staff / DSVR bookings are not
rehearsals. Only approved people with both `notifications_enabled` and `rehearsal_reminders_enabled` get them.

`bookings.update_booking` forgets what was sent when the date or time changes. A reminder whose moment has passed is
not sent late: the evening one only goes out on the day before, the others only before the start; several moments due
at once make one message.
"""
from datetime import datetime, timedelta, timezone, time
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.timezone import now_local
from app.db.models import Band, BandMember, Booking, BookingStatus, User, UserStatus
from app.services.outbox import commit_and_publish, queue_rehearsal_reminder

EVENING_AT = time(20, 0)
TURN_OFF_BUTTON = "🔕 Не напоминать"


def _created_local(booking: Booking) -> datetime:
    """`created_at` is naive UTC; bookings and the clock are club-local."""
    return booking.created_at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)


def _recipients(booking: Booking) -> list[User]:
    people: dict[int, User] = {}
    if booking.band is not None:
        for member in booking.band.members:
            people.setdefault(member.user.id, member.user)
        if booking.band.responsible is not None:
            people.setdefault(booking.band.responsible.id, booking.band.responsible)
    else:
        people[booking.created_by.id] = booking.created_by
    return [
        person
        for person in people.values()
        if person.status == UserStatus.APPROVED.value and person.notifications_enabled and person.rehearsal_reminders_enabled
    ]


def _text(booking: Booking, day_word: str) -> str:
    start, end = booking.start_time.strftime("%H:%M"), booking.end_time.strftime("%H:%M")
    what = f"репетиция «{booking.band.name}»" if booking.band is not None else "у вас личная репетиция"
    return f"🔔 {day_word} в {start} {what} (до {end})."


MINUTE_KINDS = {"180": 180, "120": 120, "60": 60, "30": 30}


def _due(kind: str, booking: Booking, start: datetime, now: datetime, tomorrow) -> bool:
    if kind == "evening":
        return booking.booking_date == tomorrow and now.time() >= EVENING_AT
    return start - timedelta(minutes=MINUTE_KINDS[kind]) <= now < start


async def send_reminders(session: AsyncSession) -> int:
    """Queue the reminders that are due now, at the moments each person chose (`users.reminder_offsets`).
    Returns how many bookings were reminded."""
    from app.db.models import ReminderSend
    from app.services.users import reminder_offsets

    now = now_local()
    tomorrow = now.date() + timedelta(days=1)
    result = await session.execute(
        select(Booking)
        .where(
            Booking.status == BookingStatus.CONFIRMED.value,
            Booking.purpose != "staff",
            Booking.booking_date >= now.date(),
            Booking.booking_date <= tomorrow,
        )
        .options(
            selectinload(Booking.band).selectinload(Band.members).selectinload(BandMember.user),
            selectinload(Booking.band).selectinload(Band.responsible),
            selectinload(Booking.created_by),
        )
        .order_by(Booking.booking_date, Booking.start_time)
        .execution_options(populate_existing=True)  # a session that saw the band before must not serve stale members
    )
    bookings = [booking for booking in result.scalars().unique() if datetime.combine(booking.booking_date, booking.start_time) > now]
    if not bookings:
        return 0
    sent_rows = await session.execute(
        select(ReminderSend.booking_id, ReminderSend.user_id, ReminderSend.kind).where(ReminderSend.booking_id.in_([b.id for b in bookings]))
    )
    sent = {tuple(row) for row in sent_rows}
    reminded = 0
    for booking in bookings:
        start = datetime.combine(booking.booking_date, booking.start_time)
        booked_at = _created_local(booking)
        queued = False
        for person in _recipients(booking):
            kinds = reminder_offsets(person)
            due = [kind for kind in kinds if (booking.id, person.id, kind) not in sent and _due(kind, booking, start, now, tomorrow)]
            if not due:
                continue
            # Everything due now is settled with one message (the backend was down, or the moments overlap).
            for kind in due:
                session.add(ReminderSend(booking_id=booking.id, user_id=person.id, kind=kind))
            closest = min(due, key=lambda kind: MINUTE_KINDS.get(kind, 24 * 60))
            if closest == "evening":
                booking.reminded_evening_at = booking.reminded_evening_at or now
            else:
                booking.reminded_soon_at = booking.reminded_soon_at or now
                booking.reminded_evening_at = booking.reminded_evening_at or now
                if booked_at > start - timedelta(minutes=MINUTE_KINDS[closest]):
                    continue  # booked after that moment: they know
            queue_rehearsal_reminder(session, person.telegram_id, _text(booking, "Завтра" if closest == "evening" else "Сегодня"), TURN_OFF_BUTTON)
            queued = True
        reminded += queued
    await commit_and_publish(session)
    return reminded
