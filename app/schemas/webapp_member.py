from typing import Literal
from unicodedata import category, normalize

from pydantic import BaseModel, Field, field_validator

Language = Literal["ru", "en", "kz"]


class ProfileUpdate(BaseModel):
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    study_group: str | None = Field(default=None, max_length=50)
    language: Language | None = None

    @field_validator("first_name", "last_name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = normalize("NFC", value.strip())
        if not any(c.isalpha() for c in value) or any(not (c.isalpha() or category(c).startswith("M") or c in " -'’") for c in value):
            raise ValueError("Enter a name")
        return value

    @field_validator("study_group")
    @classmethod
    def valid_group(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("Enter a study group")
        return value.strip()


class Registration(ProfileUpdate):
    first_name: str = Field(max_length=100)
    last_name: str = Field(max_length=100)
    study_group: str = Field(max_length=50)
    band_choice: Literal["solo", "join", "create"]
    invite_code: str | None = Field(default=None, max_length=30)
    band_name: str | None = Field(default=None, max_length=150)
    instrument_role: str = Field(default="", max_length=80)


class NotificationUpdate(BaseModel):
    enabled: bool
    bands: bool
    reminders: bool
    reminder_minutes: list[Literal[15, 30, 60, 120, 180, 1440]] = Field(max_length=6)
