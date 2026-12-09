from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class UserTelegramUpsert(BaseModel):
    telegram_id: int
    telegram_username: str | None = None
    telegram_full_name: str | None = None


class UserSettingsUpdate(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    study_group: str | None = Field(default=None, min_length=1, max_length=50)
    language: str | None = Field(default=None, pattern="^(ru|kz|en)$")
    notifications_enabled: bool | None = None
    rehearsal_reminders_enabled: bool | None = None
    group_id: int | None = None


class WebAppNotificationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notifications_enabled: StrictBool
    rehearsal_reminders_enabled: StrictBool
    band_notifications_enabled: StrictBool | None = None
    # "evening" (20:00 the day before) and/or minutes before the start; at least one
    reminder_offsets: list[Literal["evening", "180", "120", "60", "30"]] | None = Field(default=None, min_length=1, max_length=5)


class UserRead(BaseModel):
    id: int
    telegram_id: int
    telegram_username: str | None
    telegram_full_name: str | None
    first_name: str | None
    last_name: str | None
    study_group: str | None
    language: str
    status: str
    notifications_enabled: bool
    rehearsal_reminders_enabled: bool = True
    group_id: int | None = None
    is_admin: bool = False
    permissions: list[str] = []
    registration_retry_after: datetime | None = None
    profile_completed: bool

    model_config = {"from_attributes": True}


class UserModerationUpdate(BaseModel):
    admin_telegram_id: int
    target: str
    reason: str | None = Field(default=None, max_length=255)


class WebAppProfileUpdate(BaseModel):
    """Name and study group from the Mini App profile."""

    model_config = ConfigDict(extra="forbid")

    first_name: str = Field(min_length=2, max_length=100)
    last_name: str = Field(min_length=2, max_length=100)
    study_group: str = Field(min_length=1, max_length=50)


class WebAppLanguage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: Literal["ru", "en", "kz"]


class WebAppRegistration(BaseModel):
    """A registration sent from the Mini App; the band is joined or created once an admin approves it."""

    model_config = ConfigDict(extra="forbid")

    first_name: str = Field(min_length=2, max_length=100)
    last_name: str = Field(min_length=2, max_length=100)
    study_group: str = Field(min_length=1, max_length=50)
    instrument_role: str | None = Field(default=None, max_length=80)
    band_code: str | None = Field(default=None, max_length=30)
    band_name: str | None = Field(default=None, max_length=150)
    language: Literal["ru", "en", "kz"] | None = None
