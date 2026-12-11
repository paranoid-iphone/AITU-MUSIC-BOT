"""«Даты записи»: booking is open two weeks ahead; admins open later dates or close dates the room is taken."""
from datetime import date, datetime, time

import pytest
from sqlalchemy import select

from app.db.models import AvailableDay, Booking, ClubSetting
from app.services import bookings
from app.services.errors import ConflictError
from tests.test_webapp import client, tg  # noqa: F401  (`client` is a fixture)

WEDNESDAY = datetime(2026, 12, 9, 12, 0)
DATES = "/webapp/api/admin/settings/dates"


async def _mark(client, admin, first, last, state, reason=None):
    return await client.put(DATES, headers=tg(admin.telegram_id), json={"from": first, "to": last, "state": state, "reason": reason})


async def test_admins_open_dates_beyond_the_week(client, session, make_user, make_band, freeze_now, published):
    freeze_now(WEDNESDAY)
    admin = await make_user(role="admin")
    leader = await make_user()
    band = await make_band(leader)
    far = date(2026, 12, 30)  # three weeks ahead
    with pytest.raises(ConflictError, match="within the next 14 days"):
        await bookings.create_booking(session, leader.telegram_id, band.id, far, time(15), time(16), "self", None)

    response = await _mark(client, admin, "2026-12-29", "2026-12-31", "open")
    assert response.status_code == 200, response.text
    assert response.json()["date_states"] == [{"from": "2026-12-29", "to": "2026-12-31", "state": "open", "reason": None}]
    assert any(event["type"] == "schedule_changed" for event in published)

    grid = (await client.get("/webapp/api/schedule", headers=tg(leader.telegram_id))).json()
    assert [day["date"] for day in grid["days"]][-4:] == ["2026-12-22", "2026-12-29", "2026-12-30", "2026-12-31"]
    assert grid["free_slots"]["2026-12-30"]
    booked = await bookings.create_booking(session, leader.telegram_id, band.id, far, time(15), time(16), "self", None)
    assert booked.booking_date == far
    assert booked.id in {item["id"] for item in (await client.get("/webapp/api/schedule", headers=tg(leader.telegram_id))).json()["bookings"]}
    # a date in between that nobody opened stays closed
    with pytest.raises(ConflictError, match="within the next 14 days"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 25), time(15), time(16), "self", None)

    reset = await _mark(client, admin, "2026-12-29", "2026-12-31", "default")
    assert reset.json()["date_states"] == []
    with pytest.raises(ConflictError):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 31), time(15), time(16), "self", None)


async def test_a_closed_date_takes_no_bookings_and_says_why(client, session, make_user, make_band, freeze_now):
    freeze_now(WEDNESDAY)
    admin = await make_user(role="admin")
    leader = await make_user()
    band = await make_band(leader)
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)

    response = await _mark(client, admin, "2026-12-11", "2026-12-11", "closed", "Концерт в зале")
    assert response.json() == {
        "date_states": [{"from": "2026-12-11", "to": "2026-12-11", "state": "closed", "reason": "Концерт в зале"}],
        "bookings_left": 1,  # the booking made before stays; the admin is told
    }
    with pytest.raises(ConflictError, match="This day is not available"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(17), time(18), "self", None)
    grid = (await client.get("/webapp/api/schedule", headers=tg(leader.telegram_id))).json()
    assert {"date": "2026-12-11", "day_of_week": 4, "occupied_by": "Концерт в зале"} in grid["day_closures"]
    assert grid["free_slots"]["2026-12-11"] == []
    # the bot's picture reads the same closures
    assert any(item["date"] == date(2026, 12, 11) for item in await bookings.list_day_closures(session))


async def test_an_opened_date_overrides_a_closed_weekday(client, session, make_user, make_band, freeze_now):
    freeze_now(WEDNESDAY)
    admin = await make_user(role="admin")
    leader = await make_user()
    band = await make_band(leader)
    sunday = date(2026, 12, 13)
    closed = (await session.execute(select(AvailableDay).where(AvailableDay.day_of_week == 6))).scalar_one()
    closed.is_enabled, closed.occupied_by = False, "Выходной"
    await session.commit()
    with pytest.raises(ConflictError, match="This day is not available"):
        await bookings.create_booking(session, leader.telegram_id, band.id, sunday, time(15), time(16), "self", None)
    await _mark(client, admin, "2026-12-13", "2026-12-13", "open")
    grid = (await client.get("/webapp/api/schedule", headers=tg(leader.telegram_id))).json()
    assert "2026-12-13" not in {item["date"] for item in grid["day_closures"]}
    assert (await bookings.create_booking(session, leader.telegram_id, band.id, sunday, time(15), time(16), "self", None)).booking_date == sunday


async def test_the_weekly_limit_counts_the_calendar_week_of_the_date(client, session, make_user, make_band, freeze_now):
    freeze_now(WEDNESDAY)
    await session.merge(ClubSetting(key="weekly_booking_limit_minutes", value="120"))
    await session.commit()
    admin = await make_user(role="admin")
    leader = await make_user()
    band = await make_band(leader)
    # Monday's rehearsal is over, but it still counts for this week
    session.add(Booking(band_id=band.id, created_by_id=leader.id, booking_date=date(2026, 12, 7), start_time=time(15), end_time=time(16, 30), purpose="self"))
    await session.commit()
    with pytest.raises(ConflictError, match="Weekly booking limit exceeded"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(15, 30), "self", None)
    # each opened week has its own two hours
    await _mark(client, admin, "2026-12-28", "2027-01-03", "open")
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 15), time(15), time(17), "self", None)
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 29), time(15), time(17), "self", None)
    status = await bookings.get_booking_limit_status(session, leader.telegram_id, band.id, date(2026, 12, 30))
    assert (status["used_minutes"], status["remaining_minutes"]) == (120, 0)


@pytest.mark.parametrize("first, last, code", [
    ("2026-12-20", "2026-12-18", "date_range_order"),
    ("2026-12-08", "2026-12-10", "dates_ahead"),  # yesterday
    ("2026-12-20", "2027-04-01", "dates_ahead"),  # more than 90 days ahead
])
async def test_date_marks_are_checked(client, make_user, freeze_now, first, last, code):
    freeze_now(WEDNESDAY)
    admin = await make_user(role="admin")
    response = await _mark(client, admin, first, last, "open")
    assert response.status_code == 409 and response.json()["code"] == code


async def test_only_settings_managers_mark_dates(client, make_user, freeze_now):
    freeze_now(WEDNESDAY)
    member = await make_user()
    assert (await _mark(client, member, "2026-12-20", "2026-12-20", "open")).status_code == 403
