"""Weeks from Monday (club setting `schedule_week_mode`): the grid, the booking horizon and a band's weekly limit."""
from datetime import date, datetime, time

import pytest

from app.db.models import Booking, ClubSetting
from app.services import bookings
from app.services.errors import ConflictError
from tests.test_webapp import client, tg  # noqa: F401  (`client` is a fixture)

WEDNESDAY = datetime(2026, 12, 9, 12, 0)
SUNDAY_EVENING = datetime(2026, 12, 13, 19, 0)
MONDAY, SUNDAY, NEXT_MONDAY = date(2026, 12, 7), date(2026, 12, 13), date(2026, 12, 14)
MONDAY_MODE = {"mode": "monday", "open_day": 6, "open_time": time(18, 0)}


def test_rolling_week_starts_today():
    horizon = bookings.horizon_for({"mode": "rolling", "open_day": 6, "open_time": time(18)}, WEDNESDAY)
    assert (horizon.first_day, horizon.last_day) == (date(2026, 12, 9), date(2026, 12, 15))
    assert horizon.bookable_until == datetime(2026, 12, 16, 12, 0) and horizon.next_week_opens_at is None


def test_monday_week_shows_the_calendar_week_until_the_next_one_opens():
    before = bookings.horizon_for(MONDAY_MODE, WEDNESDAY)
    assert (before.first_day, before.last_day, len(before.days)) == (MONDAY, SUNDAY, 7)
    assert before.next_week_opens_at == datetime(2026, 12, 13, 18, 0)
    after = bookings.horizon_for(MONDAY_MODE, SUNDAY_EVENING)
    assert (after.first_day, after.last_day, after.next_week_opens_at) == (MONDAY, date(2026, 12, 20), None)


async def _monday_mode(session, open_day="6", open_time="18:00"):
    for key, value in ((bookings.WEEK_MODE_KEY, "monday"), (bookings.NEXT_WEEK_DAY_KEY, open_day), (bookings.NEXT_WEEK_TIME_KEY, open_time)):
        session.add(ClubSetting(key=key, value=value))
    await session.commit()


async def test_next_week_opens_on_the_chosen_day(session, make_user, make_band, freeze_now):
    await _monday_mode(session)
    leader = await make_user()
    band = await make_band(leader)
    freeze_now(WEDNESDAY)
    with pytest.raises(ConflictError, match="That week is not open for booking yet"):
        await bookings.create_booking(session, leader.telegram_id, band.id, NEXT_MONDAY, time(15), time(16), "self", None)
    assert await bookings.list_available_slots(session, NEXT_MONDAY, 60) == []
    await bookings.create_booking(session, leader.telegram_id, band.id, SUNDAY, time(15), time(16), "self", None)

    freeze_now(SUNDAY_EVENING)
    booked = await bookings.create_booking(session, leader.telegram_id, band.id, NEXT_MONDAY, time(15), time(16), "self", None)
    assert booked.booking_date == NEXT_MONDAY


async def test_the_limit_counts_per_calendar_week(session, make_user, make_band, freeze_now):
    await _monday_mode(session, open_day="0", open_time="00:00")  # both weeks open all the time
    await session.merge(ClubSetting(key="weekly_booking_limit_minutes", value="120"))
    leader = await make_user()
    band = await make_band(leader)
    # Monday's rehearsal is over, but it still counts for this week
    session.add(Booking(band_id=band.id, created_by_id=leader.id, booking_date=MONDAY, start_time=time(15), end_time=time(16, 30), purpose="self"))
    await session.commit()
    freeze_now(WEDNESDAY)
    with pytest.raises(ConflictError, match="Weekly booking limit exceeded"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(15, 30), "self", None)
    # the next week has its own two hours
    await bookings.create_booking(session, leader.telegram_id, band.id, NEXT_MONDAY, time(15), time(17), "self", None)
    status = await bookings.get_booking_limit_status(session, leader.telegram_id, band.id, NEXT_MONDAY)
    assert (status["used_minutes"], status["remaining_minutes"]) == (120, 0)
    assert (await bookings.get_booking_limit_status(session, leader.telegram_id, band.id, WEDNESDAY.date()))["used_minutes"] == 120


async def test_admin_switches_the_week_and_the_grid_follows(client, session, make_user, freeze_now, published):
    freeze_now(WEDNESDAY)
    admin = await make_user(role="admin")
    response = await client.put("/webapp/api/admin/settings/week", headers=tg(admin.telegram_id), json={"mode": "monday", "open_day": 5, "open_time": "12:00"})
    assert response.json() == {"week": {"mode": "monday", "open_day": 5, "open_time": "12:00"}}
    assert any(event["type"] == "schedule_changed" for event in published)
    settings = (await client.get("/webapp/api/admin/settings", headers=tg(admin.telegram_id))).json()
    assert settings["week"]["mode"] == "monday"
    assert [item["date"] for item in settings["date_hours"]][0] == "2026-12-09"  # no hours for days already over

    grid = (await client.get("/webapp/api/schedule", headers=tg(admin.telegram_id))).json()
    assert grid["week_mode"] == "monday" and grid["next_week_opens_at"] == "2026-12-12T12:00"
    assert [day["date"] for day in grid["days"]] == [f"2026-12-{day:02d}" for day in range(7, 14)]
    assert grid["free_slots"]["2026-12-08"] == []  # Tuesday is over

    member = await make_user()
    refused = await client.put("/webapp/api/admin/settings/week", headers=tg(member.telegram_id), json={"mode": "rolling"})
    assert refused.status_code == 403


async def test_a_full_limit_is_named_and_a_manager_may_book_past_it(session, make_user, make_band, freeze_now):
    """It used to come back as "Slot is not available", and nobody could book «сверх лимита» from the form."""
    freeze_now(WEDNESDAY)
    await session.merge(ClubSetting(key="weekly_booking_limit_minutes", value="60"))
    await session.commit()
    leader = await make_user()
    manager = await make_user(role="admin")
    band = await make_band(leader)
    from app.services import bands

    await bands.join_band(session, manager.telegram_id, band.invite_code, "гитара")
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 10), time(15), time(16), "self", None)
    with pytest.raises(ConflictError, match="Weekly booking limit exceeded"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    extra = await bookings.create_booking(session, manager.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    assert extra.band_id == band.id
