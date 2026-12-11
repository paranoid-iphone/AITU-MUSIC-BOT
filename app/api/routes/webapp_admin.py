"""Mini App admin API: registration requests, users and roles. Authenticated by signed `initData`, not the internal token.

Permission rules live in `services/users.py` and `services/roles.py`; these routes only check who may open the
screen at all and translate the services' results into JSON.
"""
from datetime import date, datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.webapp_auth import current_webapp_user, fresh_webapp_user
from app.core.config import settings
from app.core.timezone import now_local
from app.db.models import BandMember, Group, User, UserStatus
from app.db.session import get_session
from app.schemas.webapp_admin import (
    WebAppDayUpdate,
    WebAppDateStatesUpdate,
    WebAppLimitsUpdate,
    WebAppModerate,
    WebAppPersonalUpdate,
    WebAppRegistrationNotifyUpdate,
    WebAppRoleAssign,
    WebAppRoleCreate,
    WebAppRoleUpdate,
    WebAppWindowUpdate,
)
from app.services import admin as admin_service
from app.services import audit
from app.services import outbox
from app.services import roles as role_service
from app.services import users as user_service
from app.services.errors import ForbiddenError
from app.services import hours as hours_service
from app.services import journal as journal_service
from app.services import schedule_history
from app.services.permission_catalog import PERMISSIONS
from app.services.permissions import has_permission_anywhere, permitted_group_ids

router = APIRouter(prefix="/webapp/api/admin", tags=["webapp-admin"])

HistoryAction = Literal["created", "updated", "cancelled", "preempted", "auto_assigned", "restored"]
ActionCategory = Literal["user", "admin", "dsvr", "role", "group", "band", "booking", "move_request", "event", "planning", "schedule", "settings"]


def _guard(user_dependency, permissions: tuple[str, ...]):
    async def dependency(user: User = Depends(user_dependency), session: AsyncSession = Depends(get_session)) -> User:
        for permission in permissions:
            if await has_permission_anywhere(session, user, permission):
                return user
        raise ForbiddenError("Admin access required")

    return dependency


def reader_with(*permissions: str):
    """Opens a read route to anyone who holds one of the permissions, for the club or for some group; the services
    narrow the rows to the groups they hold it for."""
    return _guard(current_webapp_user, permissions)


def writer_with(*permissions: str):
    """Same as `reader_with` for routes that change something: needs a fresh `initData`."""
    return _guard(fresh_webapp_user, permissions)


users_reader, users_writer = reader_with("users.moderate"), writer_with("users.moderate")
settings_reader, settings_writer = reader_with("settings.manage"), writer_with("settings.manage")
history_reader = reader_with("schedule.history")
audit_reader = reader_with("audit.view")
roles_reader, roles_writer = reader_with("roles.manage"), writer_with("roles.manage")


def _group_payload(group: Group | None) -> dict | None:
    return {"id": group.id, "slug": group.slug, "title": group.title} if group else None


async def person_bands(session: AsyncSession, user: User) -> list[dict]:
    """The bands someone plays in, in the order they joined: name, their part and whether they lead it."""
    rows = await session.scalars(
        select(BandMember).where(BandMember.user_id == user.id).options(selectinload(BandMember.band)).order_by(BandMember.id)
    )
    return [{"name": item.band.name, "role": item.instrument_role, "lead": item.is_owner} for item in rows if item.band is not None]


async def person(session: AsyncSession, user: User) -> dict:
    group = await session.get(Group, user.group_id) if user.group_id else None
    held = await role_service.user_assignments(session, user)
    return {
        "roles": [
            {
                "assignment_id": item.id,
                "role_id": item.role_id,
                "name": item.role.name,
                "group": _group_payload(item.group),
                **role_service.role_rights(item.role),
            }
            for item in held
        ],
        "telegram_id": user.telegram_id,
        "telegram_username": user.telegram_username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "study_group": user.study_group,
        "group": _group_payload(group),
        "status": user.status,
        "moderation_reason": user.moderation_reason,
        "created_at": (user.applied_at or user.created_at).isoformat(timespec="seconds"),  # the card's «Заявка от»
        "bands": await person_bands(session, user),
    }


async def _people(session: AsyncSession, users: list[User]) -> list[dict]:
    return [await person(session, user) for user in users]


@router.get("/users")
async def list_users(
    status: UserStatus | None = None,
    q: str | None = None,
    admin: User = Depends(users_reader),
    session: AsyncSession = Depends(get_session),
) -> dict:
    users, counts = await user_service.search_users(session, admin.telegram_id, status.value if status else None, q)
    return {"users": await _people(session, users), "counts": counts}


@router.get("/users/{telegram_id}")
async def get_user(telegram_id: int, admin: User = Depends(users_reader), session: AsyncSession = Depends(get_session)) -> dict:
    return await person(session, await user_service.get_user_for_requester(session, telegram_id, admin.telegram_id))


@router.post("/users/{telegram_id}/approve")
async def approve(telegram_id: int, admin: User = Depends(users_writer), session: AsyncSession = Depends(get_session)) -> dict:
    target = await user_service.approve_user(session, admin.telegram_id, str(telegram_id))
    await outbox.commit_and_publish(session)
    return await person(session, target)


@router.post("/users/{telegram_id}/reject")
async def reject(
    telegram_id: int,
    payload: WebAppModerate,
    admin: User = Depends(users_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    target = await user_service.reject_user(session, admin.telegram_id, str(telegram_id), payload.reason)
    await outbox.commit_and_publish(session)
    return await person(session, target)


@router.post("/users/{telegram_id}/ban")
async def ban(
    telegram_id: int,
    payload: WebAppModerate,
    admin: User = Depends(users_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await person(session, await user_service.ban_user(session, admin.telegram_id, str(telegram_id), payload.reason))


@router.post("/users/{telegram_id}/delete")
async def delete(
    telegram_id: int,
    payload: WebAppModerate,
    admin: User = Depends(users_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    target = await user_service.soft_delete_user(session, admin.telegram_id, str(telegram_id), payload.reason)
    return await person(session, target)


async def _role_payload(session: AsyncSession, admin: User, role_id: int) -> dict:
    return next(item for item in await role_service.list_roles(session, admin.telegram_id) if item["id"] == role_id)


async def _assignment_payload(session: AsyncSession, assignment) -> dict:
    holder = await session.get(User, assignment.user_id)
    group = await session.get(Group, assignment.group_id) if assignment.group_id else None
    return {
        "id": assignment.id,
        "role_id": assignment.role_id,
        "person": await person(session, holder),
        "group": _group_payload(group),
    }


@router.get("/roles")
async def list_roles(admin: User = Depends(roles_reader), session: AsyncSession = Depends(get_session)) -> dict:
    groups = (await session.execute(select(Group).order_by(Group.id))).scalars().all()
    return {
        "roles": await role_service.list_roles(session, admin.telegram_id),
        "catalog": [{"key": key, "scope": scope} for key, scope in PERMISSIONS.items()],
        "groups": [_group_payload(group) for group in groups],
    }


@router.post("/roles")
async def create_role(
    payload: WebAppRoleCreate, admin: User = Depends(roles_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    role = await role_service.create_role(session, admin.telegram_id, payload.name, payload.permissions)
    return await _role_payload(session, admin, role.id)


@router.patch("/roles/{role_id}")
async def update_role(
    role_id: int,
    payload: WebAppRoleUpdate,
    admin: User = Depends(roles_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await role_service.update_role(session, admin.telegram_id, role_id, payload.name, payload.permissions)
    return await _role_payload(session, admin, role_id)


@router.delete("/roles/{role_id}")
async def delete_role(role_id: int, admin: User = Depends(roles_writer), session: AsyncSession = Depends(get_session)) -> dict:
    return {"removed_assignments": await role_service.delete_role(session, admin.telegram_id, role_id)}


@router.get("/roles/{role_id}/assignments")
async def role_assignments(
    role_id: int, admin: User = Depends(roles_reader), session: AsyncSession = Depends(get_session)
) -> list[dict]:
    held = await role_service.list_assignments(session, admin.telegram_id, role_id)
    return [await _assignment_payload(session, item) for item in held]


@router.post("/role-assignments")
async def assign_role(
    payload: WebAppRoleAssign, admin: User = Depends(roles_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    assignment = await role_service.assign_role(session, admin.telegram_id, payload.target, payload.role_id, payload.group_id)
    return await _assignment_payload(session, assignment)


@router.delete("/role-assignments/{assignment_id}")
async def revoke_assignment(
    assignment_id: int, admin: User = Depends(roles_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    return await person(session, await role_service.revoke_assignment(session, admin.telegram_id, assignment_id))


@router.get("/settings")
async def get_settings(admin: User = Depends(settings_reader), session: AsyncSession = Depends(get_session)) -> dict:
    return await admin_service.get_settings(session, admin.telegram_id)


@router.put("/settings/days")
async def set_day(
    payload: WebAppDayUpdate, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    day = await admin_service.update_available_day(
        session, admin.telegram_id, payload.day_of_week, payload.is_enabled, payload.occupied_by
    )
    await outbox.commit_and_publish(session)
    return {"day_of_week": day.day_of_week, "is_enabled": day.is_enabled, "occupied_by": day.occupied_by}


@router.put("/settings/window")
async def set_window(
    payload: WebAppWindowUpdate, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    window = await admin_service.update_booking_window(session, admin.telegram_id, payload.start_time, payload.end_time)
    await outbox.commit_and_publish(session)
    return {"start_time": window["start_time"], "end_time": window["end_time"]}


@router.put("/settings/date-hours/{day}")
async def set_date_hours(
    day: date, payload: WebAppWindowUpdate, admin: User = Depends(settings_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await admin_service.update_date_hours(session, admin.telegram_id, day, (payload.start_time, payload.end_time))


@router.delete("/settings/date-hours/{day}")
async def restore_date_hours(
    day: date, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session),
) -> dict:
    return await admin_service.update_date_hours(session, admin.telegram_id, day, None)


@router.put("/settings/limits")
async def set_limits(
    payload: WebAppLimitsUpdate, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    """Only the limits present in the body change."""
    await admin_service.update_limits(
        session, admin.telegram_id, payload.weekly_hours, payload.daily_hours, payload.max_future_bookings
    )
    settings = await admin_service.get_settings(session, admin.telegram_id)
    return {key: settings[key] for key in ("weekly_hours", "daily_hours", "max_future_bookings")}


@router.put("/settings/dates")
async def set_date_states(
    payload: WebAppDateStatesUpdate, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    """Open dates beyond the week for booking, close dates the room is taken, or reset them («Даты записи»)."""
    return await admin_service.update_date_states(session, admin.telegram_id, payload.first, payload.last, payload.state, payload.reason)


@router.put("/settings/personal")
async def set_personal(
    payload: WebAppPersonalUpdate, admin: User = Depends(settings_writer), session: AsyncSession = Depends(get_session)
) -> dict:
    result = await admin_service.update_personal_bookings_enabled(session, admin.telegram_id, payload.enabled)
    return {"personal_enabled": result["personal_bookings_enabled"]}


@router.put("/settings/registration-notify")
async def set_registration_notify(
    payload: WebAppRegistrationNotifyUpdate,
    admin: User = Depends(settings_writer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return {"registration_notify": await admin_service.update_registration_notify_mode(session, admin.telegram_id, payload.mode)}


def _club_local(iso_utc: str) -> str:
    """`ScheduleChange.created_at` is naive UTC; the Mini App shows club time."""
    local = datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.timezone))
    return local.strftime("%Y-%m-%dT%H:%M")


@router.get("/history")
async def history(
    group_id: int | None = None,
    q: str | None = Query(default=None, max_length=100),
    action: HistoryAction | None = None,
    on_date: date | None = Query(default=None, alias="date"),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    viewer: User = Depends(history_reader),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Schedule changes the viewer may see, newest first; `next_before_id` is the cursor for the next page."""
    rows = await schedule_history.list_changes(
        session,
        viewer.telegram_id,
        group_id=group_id,
        limit=limit + 1,
        before_id=before_id,
        search=q,
        action=action,
        on_date=on_date,
    )
    page = rows[:limit]
    ids = await permitted_group_ids(session, viewer, "schedule.history")
    stmt = select(Group).order_by(Group.title)
    if ids is not None:
        stmt = stmt.where(Group.id.in_(ids))
    groups = (await session.execute(stmt)).scalars().all()
    return {
        "items": [{**row, "created_local": _club_local(row["created_at"])} for row in page],
        "next_before_id": page[-1]["id"] if len(rows) > limit else None,
        "groups": [_group_payload(group) for group in groups],
    }


@router.get("/journal")
async def journal(
    type: Literal["booking", "member", "band", "role", "user", "concert", "settings"] | None = None,
    q: str | None = Query(default=None, max_length=100),
    person: int | None = Query(default=None, description="telegram_id: only what they did or what was about them"),
    viewer: User = Depends(history_reader),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """One feed of the club's changes (bookings, rosters, bands, roles, applications, concerts, settings), newest
    first; the action journal's part only for holders of `audit.view`."""
    today = now_local().date().isoformat()
    subject = await user_service.get_user_by_telegram_id(session, person) if person is not None else None
    if person is not None and subject is None:
        return {"items": [], "today": today}
    return {"items": await journal_service.list_journal(session, viewer, type, q, subject), "today": today}


@router.get("/hours")
async def hours(
    week: int = Query(default=0, ge=-3, le=0),
    viewer: User = Depends(history_reader),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Hours booked per person in a calendar week (0 = this one, -1 the one before, down to -3)."""
    return await hours_service.week_report(session, viewer, week)


@router.get("/actions")
async def actions(
    q: str | None = Query(default=None, max_length=100),
    category: ActionCategory | None = None,
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    viewer: User = Depends(audit_reader),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The action journal (who approved, banned, renamed, ...), newest first, for holders of `audit.view`."""
    rows = await audit.list_actions(
        session, viewer.telegram_id, limit=limit + 1, before_id=before_id, search=q, category=category
    )
    page = rows[:limit]
    return {
        "items": [{**row, "created_local": _club_local(row["created_at"])} for row in page],
        "next_before_id": page[-1]["id"] if len(rows) > limit else None,
    }
