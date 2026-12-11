from datetime import date, time

import pytest

from app.services import admin, bookings, sheets_sync
from app.tools import restore_from_sheets as restore
from tests.test_webapp import NOW, client, tg  # noqa: F401

SATURDAY = date(2026, 10, 17)
API = "/webapp/api"
HOURS = f"{API}/admin/settings/date-hours"
BOOKINGS = f"{API}/bookings"
SHORTENED = {"start_time": "09:00", "end_time": "18:00"}
LATE = {"booking_date": str(SATURDAY), "start_time": "18:00", "end_time": "19:00", "purpose": "personal"}


async def test_date_hours_permission_isolation_and_restore(client, make_user, role_holder, freeze_now):
    freeze_now(NOW)
    holder = await role_holder("Room settings", ["settings.manage"])
    outsider = await make_user()
    staff = await make_user(role="dsvr")
    path = f"{HOURS}/{SATURDAY}"
    headers = tg(holder.telegram_id)
    assert (await client.put(path, json=SHORTENED, headers=tg(outsider.telegram_id))).status_code == 403
    assert (await client.put(path, json=SHORTENED, headers=headers)).status_code == 200
    assert (await client.delete(path, headers=tg(outsider.telegram_id))).status_code == 403
    closed = await client.put(f"{API}/admin/settings/days", json={"day_of_week": 6, "is_enabled": False}, headers=headers)
    assert closed.status_code == 200

    settings = (await client.get(f"{API}/admin/settings", headers=headers)).json()
    assert settings["window"] == {"start_time": "08:00", "end_time": "21:00"}
    schedule = (await client.get(f"{API}/schedule")).json()
    assert schedule["date_hours"] == {str(SATURDAY): {"start_minutes": 540, "end_minutes": 1080}}
    assert len(schedule["days"]) == 14  # booking is open two weeks ahead
    assert schedule["slot_minutes"] == 30
    assert schedule["bookings"] == []
    slots = schedule["free_slots"][str(SATURDAY)]
    assert (slots[0], slots[-1], len(slots)) == ("09:00", "17:30", 18)
    assert "18:00" in schedule["free_slots"]["2026-10-16"]
    assert schedule["free_slots"]["2026-10-18"] == []

    assert (await client.post(BOOKINGS, json=LATE, headers=tg(outsider.telegram_id))).status_code == 409
    priority = {**LATE, "title": "Staff"}
    assert (await client.post(f"{API}/priority", json=priority, headers=tg(staff.telegram_id))).json()["code"] == "outside_hours"
    booked = await client.post(
        BOOKINGS, json={**LATE, "booking_date": "2026-10-16"}, headers=tg(outsider.telegram_id)
    )
    assert booked.status_code == 200
    booking_id = booked.json()["id"]
    move = await client.patch(f"{BOOKINGS}/{booking_id}", json={"booking_date": str(SATURDAY)}, headers=tg(outsider.telegram_id))
    assert move.json()["code"] == "outside_hours"

    assert (await client.delete(path, headers=headers)).json()["overridden"] is False
    assert (await client.get(f"{API}/schedule")).json()["date_hours"] == {}
    assert (await client.post(BOOKINGS, json=LATE, headers=tg(outsider.telegram_id))).status_code == 200


@pytest.mark.parametrize(("day", "hours", "code"), [
    ("2026-10-13", SHORTENED, "date_hours_horizon"),
    ("2026-10-28", SHORTENED, "date_hours_horizon"),
    (str(SATURDAY), {**SHORTENED, "end_time": "18:15"}, "hours_grid"),
    (str(SATURDAY), {**SHORTENED, "end_time": "18:00:01"}, "hours_grid"),
    (str(SATURDAY), {**SHORTENED, "end_time": "21:30"}, "date_hours_bounds"),
])
async def test_date_hours_require_visible_dates_and_default_grid(client, role_holder, freeze_now, day, hours, code):
    freeze_now(NOW)
    holder = await role_holder("Room settings", ["settings.manage"])
    result = await client.put(f"{HOURS}/{day}", json=hours, headers=tg(holder.telegram_id))
    assert result.status_code == 409
    assert result.json()["code"] == code


async def test_conflicting_hours_leave_bookings_and_hours_unchanged(client, make_user, role_holder, freeze_now):
    freeze_now(NOW)
    holder = await role_holder("Room settings", ["settings.manage"])
    member = await make_user()
    headers = tg(member.telegram_id)
    booking = (await client.post(BOOKINGS, json=LATE, headers=headers)).json()
    path = f"{HOURS}/{SATURDAY}"
    admin_headers = tg(holder.telegram_id)
    previous = {**SHORTENED, "end_time": "19:00"}
    assert (await client.put(path, json=previous, headers=admin_headers)).status_code == 200

    conflict = await client.put(path, json=SHORTENED, headers=admin_headers)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "date_hours_conflict"
    schedule = (await client.get(f"{API}/schedule")).json()
    assert schedule["date_hours"][str(SATURDAY)]["end_minutes"] == 19 * 60
    assert [(row["id"], row["end_time"]) for row in schedule["bookings"]] == [(booking["id"], "19:00:00")]

    assert (await client.delete(f"{BOOKINGS}/{booking['id']}", headers=headers)).status_code == 200
    assert (await client.put(path, json=SHORTENED, headers=admin_headers)).status_code == 200


async def test_sheet_restore_respects_date_hours(session, make_user, freeze_now):
    freeze_now(NOW)
    manager = await make_user(role="admin")
    await admin.update_date_hours(session, manager.telegram_id, SATURDAY, (time(9), time(18)))
    row = restore.SheetRow(2, None, None, manager.id, SATURDAY, time(18), time(19), "personal", None, "manual")
    [result] = await restore.apply_restore(session, [row], NOW)
    assert result.kind == restore.SKIP
    assert await bookings.list_schedule(session) == []


def test_exported_grid_labels_only_matching_dates_outside_their_hours():
    rows = sheets_sync.build_grid_rows(480, 1260, {SATURDAY: (540, 1080)})
    serial = (SATURDAY - date(1899, 12, 30)).days
    assert rows[0][0] == "Закрыто"
    for index, row in enumerate(rows):
        if row[0] == "'18:00":
            header = index - 20
            assert f"B${header}={serial}" in row[1]
            assert f"H${header}={serial}" in row[-1]
        if row[0] == "'17:30":
            assert str(serial) not in row[1]
