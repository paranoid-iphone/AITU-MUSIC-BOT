"""Changing the name in the bot's profile: a refusal of the backend is said, not swallowed."""
from types import SimpleNamespace

from app.bot import handlers


class FakeState:
    def __init__(self):
        self.cleared = False

    async def clear(self):
        self.cleared = True


def message(text):
    answers = []

    async def answer(text, **kwargs):
        answers.append(text)

    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=77), answer=answer, answers=answers)


async def test_saved_name_goes_to_the_backend_with_spaces_tidied(monkeypatch):
    saved, menus = [], []

    async def update_settings(telegram_id, data):
        saved.append(data)
        return {"telegram_id": telegram_id, **data}

    async def menu(msg, user, text):
        menus.append(text)

    monkeypatch.setattr(handlers, "api", SimpleNamespace(update_settings=update_settings))
    monkeypatch.setattr(handlers, "send_schedule_menu", menu)
    state = FakeState()
    await handlers.save_first_name(message("  Анна   Мария "), state)
    assert saved == [{"first_name": "Анна Мария"}] and state.cleared and menus == ["Готово."]


async def test_a_refused_name_is_answered_and_the_question_stays(monkeypatch):
    async def update_settings(telegram_id, data):
        raise RuntimeError("String should have at most 100 characters")

    monkeypatch.setattr(handlers, "api", SimpleNamespace(update_settings=update_settings))
    state = FakeState()
    msg = message("Имя")
    await handlers.save_last_name(msg, state)
    assert not state.cleared and "Не получилось сохранить фамилию" in msg.answers[0]

    sticker = message(None)
    await handlers.save_first_name(sticker, state)
    assert not state.cleared and sticker.answers == ["Напишите имя текстом:"]
