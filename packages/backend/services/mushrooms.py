"""Read-only mushroom list integration with an in-memory Chrome session."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import ssl
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from models.mushrooms import MushroomRecord, MushroomSnapshot
from services.chrome_session import ChromeSessionError, ChromeSessionReader, HOST


RECORDS_URL = f"https://{HOST}/api/records"
_PAIR = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)\s*$")


def parse_coordinates(location: str) -> tuple[float, float] | None:
    """Accept explicit coordinates, never geocode a country/city as a POI."""
    value = unquote(location.strip())
    match = _PAIR.fullmatch(value)
    if not match and value.startswith(("https://", "http://")):
        url = urlparse(value)
        query = parse_qs(url.query)
        for key in ("q", "query", "ll"):
            match = _PAIR.fullmatch(query.get(key, [""])[0])
            if match:
                break
        if not match:
            match = re.search(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", url.path)
    if not match:
        return None
    lat, lng = float(match[1]), float(match[2])
    if math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def normalize_records(payload: object) -> list[MushroomRecord]:
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
        raise ChromeSessionError("upstream_error")
    records = []
    for raw in payload["records"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), (str, int)):
            continue
        location = str(raw.get("location") or "")[:2000]
        coordinate = parse_coordinates(location)
        attackers = _number(raw.get("attacker_count"))
        records.append(MushroomRecord(
            id=str(raw["id"]), name=str(raw.get("name") or "")[:500],
            category=str(raw.get("category") or "")[:200], location=location,
            lat=coordinate[0] if coordinate else None,
            lng=coordinate[1] if coordinate else None,
            remaining_hp=_number(raw.get("remaining_hp")),
            total_hp=_number(raw.get("total_hp")),
            attacker_count=int(attackers) if attackers is not None else None,
            expires_at=_number(raw.get("expires_at")),
        ))
    if payload["records"] and not records:
        raise ChromeSessionError("upstream_error")
    return records


class MushroomService:
    def __init__(self, reader: ChromeSessionReader | None = None, transport=None):
        self.reader = reader or ChromeSessionReader()
        self._transport = transport
        self._cookies: dict[str, str] | None = None
        self._records: list[MushroomRecord] = []
        self._updated_at: str | None = None
        self._lock = asyncio.Lock()

    def _snapshot(self, status: str) -> MushroomSnapshot:
        return MushroomSnapshot(
            status=status, records=self._records, updated_at=self._updated_at,
        )

    async def _fetch(self, cookies: dict[str, str]) -> list[MushroomRecord]:
        # Trust macOS's CA bundle when available (also works for frozen builds).
        ca_file = Path("/etc/ssl/cert.pem")
        verify = ssl.create_default_context(cafile=str(ca_file)) if ca_file.exists() else True
        try:
            async with httpx.AsyncClient(
                timeout=20, follow_redirects=False, verify=verify,
                transport=self._transport, cookies=cookies,
            ) as client:
                response = await client.get(
                    RECORDS_URL, headers={"Accept": "application/json"},
                )
        except httpx.RequestError:
            raise ChromeSessionError("network_error") from None
        if response.status_code in (301, 302, 303, 307, 308, 401):
            raise ChromeSessionError("login_required")
        if response.status_code != 200:
            raise ChromeSessionError("upstream_error")
        try:
            payload = response.json()
        except ValueError:
            raise ChromeSessionError("upstream_error") from None
        return normalize_records(payload)

    async def refresh(self, rediscover: bool = False) -> MushroomSnapshot:
        async with self._lock:
            try:
                await asyncio.to_thread(self.reader.chrome_app)
                if rediscover:
                    self._cookies = None
                if self._cookies:
                    try:
                        records = await self._fetch(self._cookies)
                    except ChromeSessionError as exc:
                        if exc.code != "login_required":
                            raise
                        self._cookies = None
                    else:
                        return self._accept(records)
                candidates = await asyncio.to_thread(lambda: list(self.reader.candidates()))
                for cookies in candidates:
                    try:
                        records = await self._fetch(cookies)
                    except ChromeSessionError as exc:
                        if exc.code == "login_required":
                            continue
                        raise
                    self._cookies = cookies
                    return self._accept(records)
                return self._snapshot("login_required")
            except ChromeSessionError as exc:
                return self._snapshot(exc.code)

    def _accept(self, records: list[MushroomRecord]) -> MushroomSnapshot:
        self._records = records
        self._updated_at = datetime.now(timezone.utc).isoformat()
        return self._snapshot("ready")

    async def open_login(self) -> dict:
        try:
            await asyncio.to_thread(self.reader.open_login)
            return {"status": "opened"}
        except ChromeSessionError as exc:
            return {"status": exc.code}
