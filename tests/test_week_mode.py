"""Where the grid starts is each person's choice (`/webapp/api/schedule?from=monday`); the booking rules stay the same."""
from datetime import date, datetime, time

import pytest
from sqlalchemy import select

from app.db.models import AvailableDay, Booking, ClubSetting
from app.services import bands, bookings
from app.services.errors import ConflictError
from tests.test_webapp import client, tg  # noqa: F401  (`client` is a fixture)

WEDNESDAY = datetime(2026, 12, 9, 12, 0)
MONDAY = date(2026, 12, 7)


async def test_the_grid_may_start_on_monday(client, session, make_user, make_band, freeze_now):
    freeze_now(WEDNESDAY)
    leader = await make_user()
    band = await make_band(leader)
    played = Booking(band_id=band.id, created_by_id=leader.id, booking_date=MONDAY, start_time=time(15), end_time=time(16), purpose="self")
    this_morning = Booking(band_id=band.id, created_by_id=leader.id, booking_date=WEDNESDAY.date(), start_time=time(10), end_time=time(11), purpose="self")
    session.add_all([played, this_morning])
    await session.commit()
    upcoming = await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 10), time(15), time(16), "self", None)

    today = (await client.get("/webapp/api/schedule", headers=tg(leader.telegram_id))).json()
    assert today["view"] == "today"
    assert [day["date"] for day in today["days"]] == [f"2026-12-{day:02d}" for day in range(9, 23)]
    assert [item["id"] for item in today["bookings"]] == [upcoming.id]

    week = (await client.get("/webapp/api/schedule?from=monday", headers=tg(leader.telegram_id))).json()
    assert week["view"] == "monday"
    # this week's Monday and Tuesday first, then the same two weeks ahead as before
    assert [day["date"] for day in week["days"]] == [f"2026-12-{day:02d}" for day in range(7, 23)]
    rows = {item["id"]: item for item in week["bookings"]}
    assert set(rows) == {played.id, this_morning.id, upcoming.id}
    assert rows[played.id]["past"] and rows[this_morning.id]["past"] and not rows[upcoming.id]["past"]
    assert not rows[played.id]["can_manage"] and rows[upcoming.id]["can_manage"]
    # days already over cannot be booked; what can be booked is the same in both views
    assert week["free_slots"]["2026-12-07"] == [] and week["free_slots"]["2026-12-08"] == []
    assert {key: value for key, value in week["free_slots"].items() if key >= "2026-12-09"} == today["free_slots"]

    assert (await client.get("/webapp/api/schedule?from=sunday", headers=tg(leader.telegram_id))).status_code == 422


async def test_on_monday_both_views_are_the_same(client, make_user, freeze_now):
    freeze_now(datetime(2026, 12, 7, 9, 0))
    viewer = await make_user()
    today = (await client.get("/webapp/api/schedule", headers=tg(viewer.telegram_id))).json()
    week = (await client.get("/webapp/api/schedule?from=monday", headers=tg(viewer.telegram_id))).json()
    assert today["days"] == week["days"] and len(week["days"]) == 14


async def test_closed_days_of_the_week_so_far_are_shown(client, session, make_user, freeze_now):
    freeze_now(WEDNESDAY)
    tuesday = (await session.execute(select(AvailableDay).where(AvailableDay.day_of_week == 1))).scalar_one()
    tuesday.is_enabled, tuesday.occupied_by = False, "Ремонт"
    await session.commit()
    viewer = await make_user()
    week = (await client.get("/webapp/api/schedule?from=monday", headers=tg(viewer.telegram_id))).json()
    assert [item["date"] for item in week["day_closures"]] == ["2026-12-08", "2026-12-15", "2026-12-22"]


async def test_a_full_limit_is_named_and_a_manager_may_book_past_it(session, make_user, make_band, freeze_now):
    """It used to come back as "Slot is not available", and nobody could book «сверх лимита» from the form."""
    freeze_now(WEDNESDAY)
    await session.merge(ClubSetting(key="weekly_booking_limit_minutes", value="60"))
    await session.commit()
    leader = await make_user()
    manager = await make_user(role="admin")
    band = await make_band(leader)
    await bands.join_band(session, manager.telegram_id, band.invite_code, "гитара")
    await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 10), time(15), time(16), "self", None)
    with pytest.raises(ConflictError, match="Weekly booking limit exceeded"):
        await bookings.create_booking(session, leader.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    extra = await bookings.create_booking(session, manager.telegram_id, band.id, date(2026, 12, 11), time(15), time(16), "self", None)
    assert extra.band_id == band.id
