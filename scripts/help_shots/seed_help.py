"""Demo club for the Help screenshots, in one language: python seed_help.py ru|en|kz."""
import asyncio
import sys
from datetime import time, timedelta

import frozen  # noqa: F401
import nolock  # noqa: F401
from sqlalchemy import delete, select

from app.core.timezone import now_local
from app.db import models
from app.db.session import AsyncSessionLocal, prepare_database
from app.services import bands, bookings, concerts

LANG = sys.argv[1]
CYR = {
    "people": [(900001, "Аружан", "Сейтова", "aruzhan_s"), (900003, "Данияр", "Омаров", "daniyar_o"), (900004, "Тимур", "Ахметов", "timur_akh"),
               (900005, "Алия", "Нурланова", None), (900006, "Ерлан", "Жумабаев", "erlan_bass"), (900007, "Камила", "Ержанова", "kamila_dance")],
    "blue": "Синий аккорд", "north": "Северный ветер",
    "roles": {"vocal": "вокал", "guitar": "гитара", "keys": "клавишные", "bass": "бас", "drums": "барабаны"},
    "songs": ["Первый аккорд", "Снежная", "Разминка", "Соло"],
}
DATA = {
    "ru": {**CYR, "staff": "Мастер-класс", "concert": "Зимний концерт", "hall": "Актовый зал", "past": "Ноябрьский джем", "cowork": "Коворкинг C1.3"},
    "kz": {**CYR, "staff": "Шеберлік сабағы", "concert": "Қысқы концерт", "hall": "Акт залы", "past": "Қараша джемі", "cowork": "Коворкинг C1.3"},
    "en": {
        "people": [(900001, "Aruzhan", "Seitova", "aruzhan_s"), (900003, "Daniyar", "Omarov", "daniyar_o"), (900004, "Timur", "Akhmetov", "timur_akh"),
                   (900005, "Aliya", "Nurlanova", None), (900006, "Yerlan", "Zhumabayev", "erlan_bass"), (900007, "Kamila", "Yerzhanova", "kamila_dance")],
        "blue": "Blue Chord", "north": "North Wind",
        "roles": {"vocal": "vocals", "guitar": "guitar", "keys": "keys", "bass": "bass", "drums": "drums"},
        "songs": ["First Chord", "Snowfall", "Warm-up", "Solo"],
        "staff": "Master class", "concert": "Winter concert", "hall": "Assembly hall", "past": "November jam", "cowork": "Coworking C1.3",
    },
}[LANG]


async def main():
    await prepare_database()
    async with AsyncSessionLocal() as s:
        await bookings.seed_default_schedule(s)
        music = await s.scalar(select(models.Group).where(models.Group.slug == "music"))
        people = {}
        for (tid, first, last, tag), grp in zip(DATA["people"], ["SE-2203", "IT-2101", "SE-2201", "CS-2302", "IT-2304", "SE-2302"]):
            people[tid] = models.User(telegram_id=tid, first_name=first, last_name=last, study_group=grp, telegram_username=tag,
                                      status="approved", group_id=music.id, language=LANG)
            s.add(people[tid])
        await s.commit()
        admin_role = await s.scalar(select(models.Role).where(models.Role.name == "Админ"))
        s.add(models.RoleAssignment(user_id=people[900003].id, role_id=admin_role.id))
        await s.commit()
        r = DATA["roles"]
        blue = await bands.create_band(s, 900001, DATA["blue"], r["vocal"])
        north = await bands.create_band(s, 900006, DATA["north"], r["bass"])
        for tid, role in [(900004, r["guitar"]), (900005, r["keys"])]:
            await bands.join_band(s, tid, blue.invite_code, role)
        await bands.join_band(s, 900007, north.invite_code, r["vocal"])
        today = now_local().date()
        # n-th open day from today (Sunday is closed in the seeded week, so the shots do not depend on the weekday)
        open_days = [today + timedelta(days=k) for k in range(30) if (today + timedelta(days=k)).weekday() != 6]
        d = lambda n: open_days[n] if n >= 0 else today + timedelta(days=n)
        first, snow, warm, solo = DATA["songs"]
        await bookings.create_booking(s, 900006, north.id, d(0), time(15), time(16, 30), "self", warm)
        await bookings.create_priority_booking(s, 900003, d(0), time(18, 30), time(20), DATA["staff"])
        await bookings.create_booking(s, 900001, blue.id, d(1), time(14), time(15), "self", first)
        await bookings.create_booking(s, 900005, None, d(1), time(15, 30), time(16, 30), "personal", solo)
        await bookings.create_booking(s, 900004, blue.id, d(1), time(17), time(19), "concert", snow)
        await bookings.create_booking(s, 900007, north.id, d(2), time(16), time(17, 30), "self", warm)

        admin = people[900003]
        concert = await concerts.create_concert(s, admin, DATA["concert"], d(11), time(18), DATA["hall"], d(4), d(11), time(14), time(16, 30), None)
        await concerts.submit_number(s, people[900001], concert.id, blue.id, snow, "https://youtu.be/demo", [900001, 900004, 900005])
        past = models.Event(title=DATA["past"], event_date=d(-11), location=DATA["cowork"], created_by_id=admin.id, status="closed", stage="order")
        s.add(past)
        await s.flush()
        number = models.EventApplication(event_id=past.id, band_id=blue.id, submitted_by_id=people[900001].id, song_title=first, status="passed")
        s.add(number)
        await s.flush()
        for tid, role in [(900001, r["vocal"]), (900004, r["guitar"])]:
            s.add(models.EventApplicationMember(application_id=number.id, user_id=people[tid].id, instrument_role=role))
        await s.execute(delete(models.AppNotice))
        await s.commit()


asyncio.run(main())
