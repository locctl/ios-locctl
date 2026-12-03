"""Public mushroom data; browser credentials never belong in these models."""

from typing import Literal

from pydantic import BaseModel, Field


MushroomStatus = Literal[
    "ready", "login_required", "chrome_missing", "keychain_denied",
    "keychain_timeout", "browser_unavailable", "cookie_error",
    "network_error", "upstream_error", "unsupported_platform",
]


class MushroomRecord(BaseModel):
    id: str
    name: str
    category: str
    location: str
    lat: float | None = None
    lng: float | None = None
    remaining_hp: float | None = None
    total_hp: float | None = None
    attacker_count: int | None = None
    expires_at: float | None = None


class MushroomSnapshot(BaseModel):
    status: MushroomStatus
    records: list[MushroomRecord] = Field(default_factory=list)
    updated_at: str | None = None
