from datetime import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class WebAppModerate(BaseModel):
    reason: str | None = Field(default=None, max_length=255)


class WebAppRoleCreate(BaseModel):
    # The name's length is checked by the service, so a bad one comes back with its error code.
    name: str = Field(max_length=500)
    permissions: list[str] = Field(default_factory=list, max_length=50)


class WebAppRoleUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=500)
    permissions: list[str] | None = Field(default=None, max_length=50)


class WebAppRoleAssign(BaseModel):
    target: str = Field(min_length=1, max_length=100)
    role_id: int
    group_id: int | None = None


class WebAppDayUpdate(BaseModel):
    day_of_week: int = Field(ge=0, le=6)
    is_enabled: bool
    occupied_by: str | None = Field(default=None, max_length=150)


class WebAppWindowUpdate(BaseModel):
    start_time: time
    end_time: time


class WebAppLimitsUpdate(BaseModel):
    weekly_hours: float | None = Field(default=None, gt=0, le=24)
    daily_hours: float | None = Field(default=None, ge=0, le=24)
    max_future_bookings: int | None = Field(default=None, ge=0, le=100)


class WebAppPersonalUpdate(BaseModel):
    enabled: bool


class WebAppRegistrationNotifyUpdate(BaseModel):
    mode: Literal["chat", "mini_app", "off"]


class WebAppWeekUpdate(BaseModel):
    """How the schedule's week runs: from today (rolling) or the calendar week from Monday, whose next week opens
    on `open_day` (0 = Monday … 6 = Sunday) at `open_time`."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["rolling", "monday"]
    open_day: int = Field(default=6, ge=0, le=6)
    open_time: time = time(18, 0)
