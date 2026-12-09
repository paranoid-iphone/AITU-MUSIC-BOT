from datetime import date, time
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints


class BookingRepeat(BaseModel):
    telegram_id: int


class WebAppBookingCreate(BaseModel):
    """Mini App booking: who acts comes from the signed initData, never from the body."""

    band_id: int | None = None
    booking_date: date
    start_time: time
    end_time: time
    purpose: str = Field(default="self", pattern="^(concert|self|personal)$")
    song_title: str | None = Field(default=None, max_length=150)


class WebAppBookingUpdate(BaseModel):
    """Mini App edit: only the fields that are present change; the acting user comes from the signed initData."""

    booking_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    purpose: str | None = Field(default=None, pattern="^(concert|self|personal)$")
    song_title: str | None = Field(default=None, max_length=150)


class BookingRead(BaseModel):
    id: int
    band_id: int | None
    booking_date: date
    start_time: time
    end_time: time
    purpose: str
    song_title: str | None
    status: str

    model_config = {"from_attributes": True}


class ScheduleBookingRead(BaseModel):
    id: int
    band_name: str
    created_by: str
    group_title: str | None = None
    responsible_name: str | None = None
    responsible_username: str | None = None
    booking_date: date
    start_time: time
    end_time: time
    purpose: str
    song_title: str | None
    status: str


class WebAppPriorityCreate(BaseModel):
    """Mini App takeover by DSVR or an admin: the acting user comes from the signed initData."""

    booking_date: date
    start_time: time
    end_time: time
    title: str = Field(min_length=1, max_length=150)


class PriorityBookingResult(BaseModel):
    booking: BookingRead
    cancelled: list[dict]


class WebAppClosurePreview(WebAppPriorityCreate):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]


class WebAppClosureCommit(WebAppClosurePreview):
    token: str = Field(pattern=r"^[0-9a-f]{160}$")
