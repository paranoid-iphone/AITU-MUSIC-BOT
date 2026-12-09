"""«Написать админу» in Help opens the admin found by Telegram id, under whatever @tag they have now."""

import json

from app.core.config import settings
from tests.test_webapp import client  # noqa: F401  (fixture)
from tests.test_webapp_auth import init_data


def tg(telegram_id: int, username: str | None = None) -> dict[str, str]:
    user = {"id": telegram_id, "first_name": "Test", **({"username": username} if username else {})}
    return {"X-Telegram-Init-Data": init_data(telegram_id, user=json.dumps(user))}


async def test_admin_contact_follows_the_current_tag(client, make_user, monkeypatch):  # noqa: F811
    admin = await make_user(role="admin", telegram_username="old_tag")
    viewer = await make_user(telegram_username="viewer")
    monkeypatch.setattr(settings, "initial_admin_telegram_ids", f"{admin.telegram_id},5")
    monkeypatch.setattr(settings, "support_telegram_id", "")

    response = await client.get("/webapp/api/me", headers=tg(viewer.telegram_id, "viewer"))
    assert response.json()["admin_contact"] == "old_tag"

    # The admin changed the tag in Telegram and opened the app: the new one comes with the signed init data.
    await client.get("/webapp/api/me", headers=tg(admin.telegram_id, "new_tag"))
    response = await client.get("/webapp/api/me", headers=tg(viewer.telegram_id, "viewer"))
    assert response.json()["admin_contact"] == "new_tag"

    monkeypatch.setattr(settings, "support_telegram_id", str(viewer.telegram_id))
    response = await client.get("/webapp/api/me", headers=tg(viewer.telegram_id, "viewer"))
    assert response.json()["admin_contact"] == "viewer"
