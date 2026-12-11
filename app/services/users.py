from datetime import datetime, timedelta

from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.timezone import format_moment, now_local, utcnow
from app.db.models import User, UserStatus
from app.services import outbox
from app.services.errors import ConflictError, ForbiddenError, NotFoundError
from app.services.permissions import (
    can_view_user,
    has_any_role,
    holders_anywhere,
    holds_admin_role,
    permission_summary,
    permitted_group_ids,
    require_permission,
)


async def get_user_by_telegram_id(session: AsyncSession, telegram_id: int) -> User | None:
    result = await session.execute(select(User).where(User.telegram_id == telegram_id))
    return result.scalar_one_or_none()


async def annotate_access(session: AsyncSession, user: User) -> User:
    """Attach transient `is_admin` and `permissions` (keys held for any group) so API responses can drive the bot menus."""
    user.is_admin = await holds_admin_role(session, user)
    user.permissions = sorted(await permission_summary(session, user))
    return user


async def get_user_for_requester(session: AsyncSession, telegram_id: int, requester_telegram_id: int) -> User:
    requester = await get_user_by_telegram_id(session, requester_telegram_id)
    if requester is None:
        raise NotFoundError("User not found")
    target = requester if telegram_id == requester_telegram_id else await get_user_by_telegram_id(session, telegram_id)
    if target is None:
        raise NotFoundError("User not found")
    if not await can_view_user(session, requester, target):
        raise ForbiddenError("You do not have access to this user")
    return await annotate_access(session, target)


async def get_user_by_username(session: AsyncSession, username: str) -> User | None:
    normalized = username.strip().lstrip("@").lower()
    result = await session.execute(select(User).where(func.lower(User.telegram_username) == normalized).limit(2))
    matches = list(result.scalars())
    if len(matches) > 1:
        raise ConflictError("Several users share this username: use the numeric Telegram ID")
    return matches[0] if matches else None


async def get_user_by_identifier(session: AsyncSession, identifier: str) -> User | None:
    raw = identifier.strip()
    if raw.isdigit():
        return await get_user_by_telegram_id(session, int(raw))
    return await get_user_by_username(session, raw)


async def _release_username(session: AsyncSession, telegram_id: int, telegram_username: str | None) -> None:
    """Telegram usernames are unique: whoever holds this one in our DB under another id is stale."""
    if telegram_username:
        await session.execute(
            update(User)
            .where(func.lower(User.telegram_username) == telegram_username.lower(), User.telegram_id != telegram_id)
            .values(telegram_username=None)
        )


async def sync_username(session: AsyncSession, user: User, telegram_username: str | None) -> bool:
    """Keep the @tag current when someone only opens the Mini App (the bot updates it on /start). Commits."""
    telegram_username = telegram_username or None
    if user.telegram_username == telegram_username:
        return False
    await _release_username(session, user.telegram_id, telegram_username)
    if user.status == UserStatus.APPROVED.value:
        outbox.queue_schedule_changed(session)  # responsible persons are shown with their username
    user.telegram_username = telegram_username
    await outbox.commit_and_publish(session)
    return True


async def admin_contact(session: AsyncSession) -> str | None:
    """The current @tag of the person the app's "write to the admin" button opens, found by Telegram id."""
    telegram_id = settings.support_contact_id
    if not telegram_id:
        return None
    user = await get_user_by_telegram_id(session, telegram_id)
    return user.telegram_username if user else None


async def upsert_telegram_user(
    session: AsyncSession,
    telegram_id: int,
    telegram_username: str | None,
    telegram_full_name: str | None,
) -> User:
    user = await get_user_by_telegram_id(session, telegram_id)
    await _release_username(session, telegram_id, telegram_username)
    from app.services.roles import ensure_initial_admin, revoke_all

    is_initial_admin = telegram_id in settings.initial_admin_ids
    status = UserStatus.APPROVED.value if is_initial_admin else UserStatus.PENDING.value
    if user is None:
        user = User(
            telegram_id=telegram_id,
            telegram_username=telegram_username,
            telegram_full_name=telegram_full_name,
            language=settings.default_language,
            status=status,
        )
        session.add(user)
    else:
        if user.telegram_username != telegram_username and user.status == UserStatus.APPROVED.value:
            outbox.queue_schedule_changed(session)  # responsible persons are shown with their username
        user.telegram_username = telegram_username
        user.telegram_full_name = telegram_full_name
        if user.status == UserStatus.DELETED.value and not is_initial_admin:
            user.status = UserStatus.PENDING.value
            await revoke_all(session, user)
            user.first_name = None
            user.last_name = None
            user.study_group = None
            user.group_id = None
            user.language = settings.default_language
            user.moderation_reason = None
            user.registration_retry_after = None
            user.approved_by_id = None
            user.approved_at = None
        if is_initial_admin:
            user.status = UserStatus.APPROVED.value
    if is_initial_admin:
        await ensure_initial_admin(session, user)
    await outbox.commit_and_publish(session)
    await session.refresh(user)
    return await annotate_access(session, user)


async def update_profile(
    session: AsyncSession,
    telegram_id: int,
    first_name: str | None = None,
    last_name: str | None = None,
    study_group: str | None = None,
    language: str | None = None,
    notifications_enabled: bool | None = None,
    group_id: int | None = None,
    rehearsal_reminders_enabled: bool | None = None,
    band_notifications_enabled: bool | None = None,
    reminder_offsets: list[str] | None = None,
) -> User:
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    renamed = (first_name is not None and first_name != user.first_name) or (
        last_name is not None and last_name != user.last_name
    )
    if first_name is not None:
        user.first_name = first_name
    if last_name is not None:
        user.last_name = last_name
    if renamed and user.status == UserStatus.APPROVED.value:
        outbox.queue_schedule_changed(session)  # names are printed on the schedule
    if study_group is not None:
        user.study_group = study_group
    if language is not None:
        user.language = language
    if notifications_enabled is not None:
        user.notifications_enabled = notifications_enabled
    if rehearsal_reminders_enabled is not None:
        user.rehearsal_reminders_enabled = rehearsal_reminders_enabled
    if band_notifications_enabled is not None:
        user.band_notifications_enabled = band_notifications_enabled
    if reminder_offsets is not None:
        user.reminder_offsets = ",".join(dict.fromkeys(reminder_offsets))
    if group_id is not None:
        if user.status == UserStatus.APPROVED.value and user.group_id not in (None, group_id):
            raise ForbiddenError("Group can be changed only by an admin")
        user.group_id = group_id
    await outbox.commit_and_publish(session)
    await session.refresh(user)
    return user


REMINDER_KINDS = ("evening", "180", "120", "60", "30")


def reminder_offsets(user: User) -> list[str]:
    """The moments a person is reminded of a rehearsal, in a fixed order; the default when none is valid."""
    chosen = set((user.reminder_offsets or "").split(","))
    return [kind for kind in REMINDER_KINDS if kind in chosen] or ["evening", "120"]


async def _guard_banned_or_deleted(session: AsyncSession, admin: User, target: User) -> None:
    """Moderators must not lift a ban by rejecting or deleting a banned/deleted user (see `approve_user`)."""
    if target.status in (UserStatus.BANNED.value, UserStatus.DELETED.value) and not await holds_admin_role(session, admin):
        raise ForbiddenError("Only a main admin can change a banned or deleted user")


def _guard_moderation_target(admin: User, target: User) -> None:
    if target.telegram_id == admin.telegram_id:
        raise ForbiddenError("You cannot ban, reject or delete yourself")
    if target.telegram_id in settings.initial_admin_ids:
        raise ForbiddenError("Initial admin cannot be banned, rejected or deleted")


async def _require_moderation_rights(session: AsyncSession, admin: User, target: User) -> None:
    """Moderators handle regular members of the groups they hold `users.moderate` for; anyone who holds a role
    (admin, DSVR, custom) only the admin role can moderate."""
    if await has_any_role(session, target):
        if not await holds_admin_role(session, admin):
            raise ForbiddenError("Admin access required")
        return
    await require_permission(session, admin, "users.moderate", target.group_id)


def _notify(session: AsyncSession, target: User, text: str) -> None:
    if target.notifications_enabled:
        outbox.queue_notification(session, target.telegram_id, text)


def require_approved(user: User) -> None:
    if user.status != UserStatus.APPROVED.value:
        raise ForbiddenError("User is not approved")


async def _scoped_users(session: AsyncSession, admin_telegram_id: int) -> Select:
    """Users the admin may moderate: everyone for a club-wide `users.moderate`, members of the permitted groups otherwise."""
    admin = await get_user_by_telegram_id(session, admin_telegram_id)
    if admin is None:
        raise NotFoundError("Admin not found")
    stmt = select(User).order_by(User.created_at.desc())
    group_ids = await permitted_group_ids(session, admin, "users.moderate")
    if group_ids is not None:
        if not group_ids:
            raise ForbiddenError("Admin access required")
        stmt = stmt.where(User.group_id.in_(group_ids))
    return stmt


async def pending_registration_counts(session: AsyncSession) -> dict[int, int]:
    """Per moderator (Telegram id), how many requests wait in the groups they moderate; moderators with none are left out."""
    result = await session.execute(select(User.group_id).where(User.status == UserStatus.PENDING.value))
    waiting = list(result.scalars())
    if not waiting:
        return {}
    counts: dict[int, int] = {}
    for moderator in await holders_anywhere(session, "users.moderate"):
        group_ids = await permitted_group_ids(session, moderator, "users.moderate")
        visible = sum(1 for group_id in waiting if group_ids is None or group_id in group_ids)
        if visible:
            counts[moderator.telegram_id] = visible
    return counts


async def list_users_by_status(session: AsyncSession, admin_telegram_id: int, status: str | None = None) -> list[User]:
    stmt = await _scoped_users(session, admin_telegram_id)
    if status is not None:
        stmt = stmt.where(User.status == status)
    result = await session.execute(stmt)
    return list(result.scalars())


async def search_users(
    session: AsyncSession, admin_telegram_id: int, status: str | None, query: str | None
) -> tuple[list[User], dict[str, int]]:
    """Scoped users filtered by status and a literal, case-insensitive text match; counts ignore both filters."""
    result = await session.execute(await _scoped_users(session, admin_telegram_id))
    scoped = list(result.scalars())
    counts = {item.value: 0 for item in UserStatus}
    for user in scoped:
        counts[user.status] = counts.get(user.status, 0) + 1
    users = [user for user in scoped if status is None or user.status == status]
    # applications wait on top as a queue (the longest waiting first), everyone else in the order they joined
    def queue_position(user: User) -> tuple:
        waiting = user.status == UserStatus.PENDING.value
        return (not waiting, (user.applied_at if waiting else None) or user.created_at, user.id)

    users.sort(key=queue_position)
    needle = (query or "").strip().lstrip("@").lower()
    if needle:
        users = [
            user
            for user in users
            if any(
                needle in str(value).lower()
                for value in (user.first_name, user.last_name, user.telegram_username, user.telegram_id)
                if value is not None
            )
        ]
    return users, counts


async def approve_user(session: AsyncSession, admin_telegram_id: int, target_identifier: str) -> User:
    from app.services.audit import log_action, who

    admin = await get_user_by_telegram_id(session, admin_telegram_id)
    target = await get_user_by_identifier(session, target_identifier)
    if admin is None or target is None:
        raise NotFoundError("User not found")
    await _require_moderation_rights(session, admin, target)
    if target.status in (UserStatus.BANNED.value, UserStatus.DELETED.value) and not await holds_admin_role(session, admin):
        raise ForbiddenError("Only a main admin can restore a banned or deleted user")
    already_approved = target.status == UserStatus.APPROVED.value
    target.status = UserStatus.APPROVED.value
    target.moderation_reason = None
    target.registration_retry_after = None
    target.approved_by_id = admin.id
    target.approved_at = utcnow()
    await log_action(
        session,
        admin.id,
        "user.approve",
        "user",
        target.telegram_id,
        f"Одобрил заявку: {who(target)}",
        subject_id=target.id,
    )
    if not already_approved:
        joined = await _apply_pending_band(session, target)
        from app.services import notices

        notices.tell(session, target, f"Заявку одобрили — добро пожаловать в AITU Music Club. Теперь можно бронировать зал.{joined}")
    await session.commit()
    await session.refresh(target)
    return target


async def _apply_pending_band(session: AsyncSession, user: User) -> str:
    """On approval: join the band from the invite (its members are told) or create the band named at registration.
    Returns the sentence added to the approval message."""
    from app.db.models import Band, BandMember
    from app.services import notices
    from app.services.audit import log_action, who

    action, band_id, name, role = user.pending_band_action, user.pending_band_id, user.pending_band_name, user.pending_band_role
    user.pending_band_action = user.pending_band_id = user.pending_band_name = user.pending_band_role = None
    role = role or "участник"
    if action == "join" and band_id is not None:
        band = await session.scalar(select(Band).where(Band.id == band_id).options(selectinload(Band.members).selectinload(BandMember.user)))
        if band is None or any(member.user_id == user.id for member in band.members):
            return ""
        for member in band.members:
            if member.user is not None and member.user.status == UserStatus.APPROVED.value:
                notices.tell(session, member.user, f"Новый участник в коллективе «{band.name}»: {_display(user)} · {role}", band_news=True)
        session.add(BandMember(band_id=band.id, user_id=user.id, instrument_role=role))
        await log_action(
            session, user.id, "band.join", "band", band.id, f"Вступил(а) в коллектив «{band.name}» по приглашению", subject_id=user.id
        )
        return f" Вы в коллективе «{band.name}»."
    if action == "create" and name:
        band = Band(name=name, creator_id=user.id, group_id=user.group_id, responsible_user_id=user.id)
        session.add(band)
        await session.flush()
        session.add(BandMember(band_id=band.id, user_id=user.id, instrument_role=role, is_owner=True))
        await log_action(session, user.id, "band.create", "band", band.id, f"Создал(а) коллектив «{name}»")
        return f" Коллектив «{name}» создан — пригласите остальных."
    return ""


def _display(user: User) -> str:
    return f"{user.first_name or ''} {user.last_name or ''}".strip() or user.telegram_username or str(user.telegram_id)


async def register_from_app(
    session: AsyncSession,
    telegram_user: dict,
    first_name: str,
    last_name: str,
    study_group: str,
    instrument_role: str | None,
    band_code: str | None,
    band_name: str | None,
    language: str | None,
) -> tuple[User, str | None]:
    """A registration sent from the Mini App: name, study group and the band to join or create once approved.
    Returns the user and the band's name (None without one)."""
    from app.db.models import Band, Group

    telegram_id = int(telegram_user["id"])
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None or user.status == UserStatus.DELETED.value:
        name = " ".join(part for part in (telegram_user.get("first_name"), telegram_user.get("last_name")) if part) or None
        user = await upsert_telegram_user(session, telegram_id, telegram_user.get("username"), name)
    if user.status == UserStatus.BANNED.value:
        raise ForbiddenError("User is banned")
    if user.status == UserStatus.APPROVED.value:
        if user.first_name and user.last_name and user.study_group:
            raise ConflictError("You are already registered")
        # Approved without a name or study group (an initial admin, or an account from before the app asked for them):
        # /me shows them the registration form, so it fills the profile in instead of sending a new application.
        return await _complete_approved_profile(session, user, first_name, last_name, study_group, instrument_role, band_code, band_name, language)
    if user.status == UserStatus.REJECTED.value and user.registration_retry_after and user.registration_retry_after > now_local():
        raise ConflictError(f"You can submit again after {format_moment(user.registration_retry_after)}")
    band = None
    if band_code:
        band = await session.scalar(select(Band).where(Band.invite_code == band_code.strip().upper()))
        if band is None:
            raise NotFoundError("Invite code not found")
    user.first_name, user.last_name, user.study_group = first_name, last_name, study_group
    if language:
        user.language = language
    if band is not None:
        user.group_id = band.group_id
        user.pending_band_action, user.pending_band_id, user.pending_band_name = "join", band.id, band.name
    elif band_name:
        user.pending_band_action, user.pending_band_id, user.pending_band_name = "create", None, band_name.strip()
    else:
        user.pending_band_action = user.pending_band_id = user.pending_band_name = None
    user.pending_band_role = (instrument_role or "").strip() or None
    if user.group_id is None:
        default = await session.scalar(select(Group).order_by(Group.id))  # the bot asks for it; the app joins the first group
        user.group_id = default.id if default is not None else None
    user.status = UserStatus.PENDING.value
    user.moderation_reason = None
    user.registration_retry_after = None
    user.applied_at = utcnow()
    from app.services.audit import log_action, who

    await log_action(session, user.id, "user.register", "user", user.telegram_id, f"Подал(а) заявку: {who(user)}, {study_group}", subject_id=user.id)
    outbox.queue_registration(session, telegram_id)
    await outbox.commit_and_publish(session)
    await session.refresh(user)
    return user, user.pending_band_name


async def _complete_approved_profile(
    session: AsyncSession,
    user: User,
    first_name: str,
    last_name: str,
    study_group: str,
    instrument_role: str | None,
    band_code: str | None,
    band_name: str | None,
    language: str | None,
) -> tuple[User, str | None]:
    """The registration form sent by someone already approved whose profile lacks the name or group: no moderation,
    the band chosen in the form is joined or created at once."""
    from app.db.models import Band, Group
    from app.services.audit import log_action, who

    band = None
    if band_code:
        band = await session.scalar(select(Band).where(Band.invite_code == band_code.strip().upper()))
        if band is None:
            raise NotFoundError("Invite code not found")
    user.first_name, user.last_name, user.study_group = first_name, last_name, study_group
    if language:
        user.language = language
    if band is not None:
        user.group_id = user.group_id or band.group_id
        user.pending_band_action, user.pending_band_id, user.pending_band_name = "join", band.id, band.name
    elif band_name:
        user.pending_band_action, user.pending_band_id, user.pending_band_name = "create", None, band_name.strip()
    user.pending_band_role = (instrument_role or "").strip() or None
    if user.group_id is None:
        default = await session.scalar(select(Group).order_by(Group.id))
        user.group_id = default.id if default is not None else None
    joined = user.pending_band_name
    await _apply_pending_band(session, user)
    await log_action(session, user.id, "user.profile", "user", user.telegram_id, f"Заполнил(а) профиль: {who(user)}, {study_group}", subject_id=user.id)
    outbox.queue_schedule_changed(session)  # the schedule shows people by name
    await outbox.commit_and_publish(session)
    await session.refresh(user)
    return user, joined


async def reject_user(session: AsyncSession, admin_telegram_id: int, target_identifier: str, reason: str | None) -> User:
    from app.services.audit import log_action, who

    admin = await get_user_by_telegram_id(session, admin_telegram_id)
    target = await get_user_by_identifier(session, target_identifier)
    if admin is None or target is None:
        raise NotFoundError("User not found")
    await _require_moderation_rights(session, admin, target)
    _guard_moderation_target(admin, target)
    await _guard_banned_or_deleted(session, admin, target)
    target.status = UserStatus.REJECTED.value
    target.moderation_reason = reason
    target.registration_retry_after = now_local() + timedelta(hours=settings.registration_retry_hours)
    await log_action(
        session,
        admin.id,
        "user.reject",
        "user",
        target.telegram_id,
        f"Отклонил заявку: {who(target)}. Причина: {reason or '-'}",
        subject_id=target.id,
    )
    retry_after = format_moment(target.registration_retry_after)
    _notify(
        session,
        target,
        "Ваша регистрация отклонена, но это не бан.\n"
        f"Повторно подать заявку можно после: {retry_after}.\n"
        "Когда срок пройдет, отправьте /start.",
    )
    await session.commit()
    await session.refresh(target)
    return target


async def _release_holdings(session: AsyncSession, target: User, actor: User, reason: str) -> None:
    """A banned or deleted member stops holding the room: cancel their future personal rehearsals, drop their waiting
    entries and close their open move requests. Band bookings and band membership stay with the band."""
    from app.db.models import Booking, BookingStatus, MoveRequest, MoveRequestStatus, WaitlistEntry
    from app.services.bookings import _lock_bookings, _offer_freed
    from app.services.schedule_history import record_change, snapshot

    await _lock_bookings(session)
    now = now_local()
    rows = await session.execute(
        select(Booking).where(
            Booking.created_by_id == target.id,
            Booking.band_id.is_(None),
            Booking.purpose == "personal",
            Booking.status == BookingStatus.CONFIRMED.value,
        )
        .options(selectinload(Booking.band), selectinload(Booking.created_by))
    )
    freed = []
    for booking in rows.scalars():
        if datetime.combine(booking.booking_date, booking.end_time) <= now:
            continue
        before = snapshot(booking)
        booking.status = BookingStatus.CANCELLED.value
        booking.cancelled_by_id = actor.id
        booking.cancel_reason = reason
        await record_change(session, booking, "cancelled", actor, before=before, reason=reason, notify=False)
        freed.append((booking.booking_date, booking.start_time, booking.end_time))

    await session.execute(delete(WaitlistEntry).where(WaitlistEntry.user_id == target.id))
    await session.execute(
        update(MoveRequest)
        .where(MoveRequest.requester_id == target.id, MoveRequest.status == MoveRequestStatus.PENDING.value)
        .values(status=MoveRequestStatus.CANCELLED.value, resolved_at=now, resolved_by_id=actor.id)
    )
    await session.flush()
    await _offer_freed(session, freed)


async def ban_user(session: AsyncSession, admin_telegram_id: int, target_identifier: str, reason: str | None) -> User:
    from app.services.audit import log_action, who

    admin = await get_user_by_telegram_id(session, admin_telegram_id)
    target = await get_user_by_identifier(session, target_identifier)
    if admin is None or target is None:
        raise NotFoundError("User not found")
    await _require_moderation_rights(session, admin, target)
    _guard_moderation_target(admin, target)
    from app.services.roles import revoke_all

    await _release_holdings(session, target, admin, "Пользователь заблокирован")
    await revoke_all(session, target)
    target.status = UserStatus.BANNED.value
    target.moderation_reason = reason
    target.registration_retry_after = None
    await log_action(
        session,
        admin.id,
        "user.ban",
        "user",
        target.telegram_id,
        f"Забанил пользователя: {who(target)}. Причина: {reason or '-'}",
        subject_id=target.id,
    )
    await outbox.commit_and_publish(session)
    await session.refresh(target)
    return target


async def soft_delete_user(session: AsyncSession, admin_telegram_id: int, target_identifier: str, reason: str | None) -> User:
    from app.services.audit import log_action, who

    admin = await get_user_by_telegram_id(session, admin_telegram_id)
    target = await get_user_by_identifier(session, target_identifier)
    if admin is None or target is None:
        raise NotFoundError("User not found")
    await _require_moderation_rights(session, admin, target)
    _guard_moderation_target(admin, target)
    await _guard_banned_or_deleted(session, admin, target)
    from app.services.roles import revoke_all

    await _release_holdings(session, target, admin, "Пользователь удалён")
    await revoke_all(session, target)
    name = who(target)  # the name is erased below
    target.status = UserStatus.DELETED.value
    target.first_name = None
    target.last_name = None
    target.study_group = None
    target.telegram_username = None
    target.telegram_full_name = None
    target.moderation_reason = reason
    target.registration_retry_after = None
    outbox.queue_schedule_changed(session)  # their name leaves the schedule
    await log_action(
        session,
        admin.id,
        "user.delete",
        "user",
        target.telegram_id,
        f"Удалил пользователя: {name}. Причина: {reason or '-'}",
        subject_id=target.id,
    )
    await outbox.commit_and_publish(session)
    await session.refresh(target)
    return target


async def resubmit_registration(session: AsyncSession, telegram_id: int) -> User:
    user = await get_user_by_telegram_id(session, telegram_id)
    if user is None:
        raise NotFoundError("User not found")
    if user.status == UserStatus.BANNED.value:
        raise ForbiddenError("User is banned")
    if user.status == UserStatus.APPROVED.value:
        return user
    if not user.profile_completed:
        raise ConflictError("Profile is incomplete")
    if user.status == UserStatus.REJECTED.value and user.registration_retry_after and user.registration_retry_after > now_local():
        raise ConflictError(f"You can submit again after {format_moment(user.registration_retry_after)}")
    user.status = UserStatus.PENDING.value
    user.moderation_reason = None
    user.registration_retry_after = None
    await session.commit()
    await session.refresh(user)
    return user
