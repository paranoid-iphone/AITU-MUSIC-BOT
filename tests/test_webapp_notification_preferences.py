import pytest

from tests.test_webapp import client, tg  # re-use the app's realistic signed-session fixture


@pytest.mark.asyncio
async def test_member_edits_own_notification_settings_only(client, make_user):
    member = await make_user()
    other = await make_user()
    route = "/webapp/api/me/notifications"
    payload = {"notifications_enabled": False, "rehearsal_reminders_enabled": False}
    assert (await client.put(route, json=payload)).status_code == 401
    stale = tg(member.telegram_id, age=3700)
    assert (await client.put(route, headers=stale, json=payload)).status_code == 401
    fields = {**payload, "telegram_id": other.telegram_id}
    assert (await client.put(route, headers=tg(member.telegram_id), json=fields)).status_code == 422
    updated = await client.put(route, headers=tg(member.telegram_id), json=payload)
    assert updated.status_code == 200
    assert updated.json().items() >= payload.items()
    me = (await client.get("/webapp/api/me", headers=tg(member.telegram_id))).json()
    untouched = (await client.get("/webapp/api/me", headers=tg(other.telegram_id))).json()
    assert all(me[key] is False and untouched[key] is True for key in payload)
