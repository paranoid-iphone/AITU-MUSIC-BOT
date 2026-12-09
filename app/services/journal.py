"""The admin journal of the Mini App: one feed of everything that changed in the club.

Bookings come from the schedule history (`ScheduleChange`, the before/after of every booking), the rest from the action
journal (`AuditLog`: applications, band rosters, bands, roles, concerts, settings). Booking rows of the action journal
repeat the schedule history and are left out. An item is `{id, type, at, actor, parts}`: `parts` are text, `{"person"}`
(a link to the person's card) or `{"band"}`. Texts are Russian, like the descriptions they come from.

Who sees what: the schedule history of the groups the viewer may read (`schedule.history`), the action journal only with
`audit.view`.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.db.models import AuditLog, Booking, ScheduleChange, User
from app.services.audit import who
from app.services.permissions import has_permission, permitted_group_ids

TYPES = ("booking", "member", "band", "role", "user", "concert", "settings")
LIMIT = 100
SEARCH_SCAN = 1000

BOOKING_VERBS = {
    "created": "забронировал(а)",
    "updated": "изменил(а) бронь",
    "cancelled": "отменил(а) бронь",
    "preempted": "закрыл(а) время поверх брони",
    "auto_assigned": "распределил(а) время",
    "restored": "восстановил(а) из таблицы бронь",
}
PREFIXES = {  # the action-journal entries a type can come from (refined by audit_type)
    "booking": ("move_request.", "planning."),
    "member": ("band.",),
    "band": ("band.",),
    "role": ("role.",),
    "user": ("user.",),
    "concert": ("event.", "concert."),
    "settings": ("settings.", "schedule."),
}
MEMBER_ACTIONS = {"band.join", "band.member_role", "band.member_remove", "band.responsible"}


def audit_type(action: str) -> str | None:
    """The journal's type of an action-journal entry; None for entries it does not show."""
    if action.startswith("booking.") or action.startswith("event.history."):
        return None  # bookings come from the schedule history; personal event notes are the person's own
    if action in MEMBER_ACTIONS:
        return "member"
    for prefix, kind in (("user.", "user"), ("band.", "band"), ("role.", "role"), ("event.", "concert"), ("concert.", "concert")):
        if action.startswith(prefix):
            return kind
    if action.startswith(("settings.", "schedule.")):
        return "settings"
    if action.startswith(("move_request.", "planning.")):
        return "booking"
    return None


def _person(user: User | None) -> dict | None:
    if user is None:
        return None
    return {"telegram_id": user.telegram_id, "name": who(user), "telegram_username": user.telegram_username}


def _local(moment: datetime) -> str:
    return moment.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m-%dT%H:%M")


def _slot(snap: dict | None) -> str:
    if not snap:
        return ""
    return f"{date.fromisoformat(snap['date']):%d.%m} {snap['start']}–{snap['end']}"


def _booking_parts(change: ScheduleChange) -> list:
    after, before = change.after or {}, change.before or {}
    snap = after or before
    staff = change.band_id is None and snap.get("purpose") == "staff"
    if staff and change.action == "created":
        return [f"закрыл(а) зал «{snap.get('song_title') or ''}» · {_slot(snap)}"]
    parts: list = [f"{BOOKING_VERBS.get(change.action, change.action)} "]
    if change.band_id is not None:
        parts.append({"band": change.band_name})
    elif snap.get("purpose") == "personal":
        parts.append("личную репетицию")
    else:
        parts.append(f"зал «{snap.get('song_title') or ''}»")
    when = _slot(after or before)
    if change.action == "updated" and before and after and _slot(before) != _slot(after):
        when = f"{_slot(before)} → {_slot(after)}"
    song = snap.get("song_title") if not staff else None
    parts.append(f" · {when}" + (f" · «{song}»" if song else "") + (f" · {change.reason}" if change.reason else ""))
    return parts


def _audit_parts(item: AuditLog, subject: User | None) -> list:
    text = item.description or item.action
    text = text[:1].lower() + text[1:]
    name = who(subject) if subject is not None else None
    if not name or name not in text:
        return [text]
    before, _, after = text.partition(name)
    return [part for part in (before, {"person": _person(subject)}, after) if part]


async def list_journal(
    session: AsyncSession, viewer: User, kind: str | None = None, q: str | None = None, person: User | None = None
) -> list[dict]:
    """Newest first, at most LIMIT items."""
    needle = (q or "").strip().lstrip("@").casefold()
    scan = SEARCH_SCAN if needle else LIMIT  # a search matches the text as shown, so it looks further back
    items: list[tuple[datetime, dict]] = []

    if kind in (None, "booking"):
        stmt = select(ScheduleChange).options(selectinload(ScheduleChange.actor)).order_by(ScheduleChange.id.desc()).limit(scan)
        groups = await permitted_group_ids(session, viewer, "schedule.history")
        if groups is not None:
            stmt = stmt.where(ScheduleChange.group_id.in_(groups or [-1]))
        if person is not None:
            own = select(Booking.id).where(Booking.created_by_id == person.id)
            stmt = stmt.where(or_(ScheduleChange.actor_id == person.id, ScheduleChange.booking_id.in_(own)))
        for change in (await session.execute(stmt)).scalars():
            items.append((change.created_at, {
                "id": f"b{change.id}",
                "type": "booking",
                "at": _local(change.created_at),
                "actor": _person(change.actor),
                "parts": _booking_parts(change),
            }))

    if await has_permission(session, viewer, "audit.view"):  # every type, "booking" too (move requests, planning)
        stmt = select(AuditLog).options(selectinload(AuditLog.actor)).order_by(AuditLog.id.desc()).limit(scan * 3)
        if person is not None:
            stmt = stmt.where(or_(AuditLog.actor_id == person.id, AuditLog.subject_user_id == person.id))
        if kind is not None:
            stmt = stmt.where(or_(*(AuditLog.action.startswith(prefix) for prefix in PREFIXES[kind])))
        rows = [row for row in (await session.execute(stmt)).scalars() if audit_type(row.action) and kind in (None, audit_type(row.action))]
        subject_ids = {row.subject_user_id for row in rows if row.subject_user_id}
        subjects = {user.id: user for user in (await session.execute(select(User).where(User.id.in_(subject_ids)))).scalars()} if subject_ids else {}
        for row in rows[:scan]:
            items.append((row.created_at, {
                "id": f"a{row.id}",
                "type": audit_type(row.action),
                "at": _local(row.created_at),
                "actor": _person(row.actor),
                "parts": _audit_parts(row, subjects.get(row.subject_user_id)),
            }))

    if needle:
        items = [pair for pair in items if needle in _text(pair[1]).casefold()]
    items.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in items[:LIMIT]]


def _text(item: dict) -> str:
    """Everything a search looks at: the actor, the text and the names and @tags of the people and bands in it."""
    people = [item["actor"]] + [part["person"] for part in item["parts"] if isinstance(part, dict) and "person" in part]
    words = [f"{person['name']} {person['telegram_username'] or ''}" for person in people if person]
    words += [part if isinstance(part, str) else part.get("band", "") for part in item["parts"]]
    return " ".join(words)
