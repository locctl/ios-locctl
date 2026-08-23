"""
ios-locctl Location Service

Provides a unified interface for iOS location simulation across different
iOS versions, wrapping pymobiledevice3's location simulation capabilities.
"""

from __future__ import annotations

import inspect
import logging
import struct
from abc import ABC, abstractmethod

import asyncio

from pymobiledevice3.exceptions import ConnectionTerminatedError
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

logger = logging.getLogger(__name__)

_LEGACY_SERVICE_NAME = "com.apple.dt.simulatelocation"
_DEVICE_IO_TIMEOUT = 5.0


async def close_async_resource(resource) -> None:
    """Close a pymobiledevice3 resource regardless of API variant."""
    if resource is None:
        return

    close_context = getattr(resource, "__aexit__", None)
    close_method = getattr(resource, "close", None)

    async def _close() -> None:
        if close_context is not None:
            result = close_context(None, None, None)
        elif close_method is not None:
            result = close_method()
        else:
            return
        if inspect.isawaitable(result):
            await result

    try:
        await asyncio.wait_for(_close(), timeout=5.0)
    except Exception:
        logger.debug("Ignoring error while closing device resource", exc_info=True)


class DeviceLostError(RuntimeError):
    """Raised when a location service determines the underlying device
    connection is no longer recoverable (e.g. USB unplugged, tunnel dead).
    Callers should drop any cached engine/connection and force a fresh
    discover+connect on the next user action."""


class LocationService(ABC):
    """
    Abstract base for location simulation services.

    Subclasses implement version-specific simulation using either the DVT
    instrumentation channel (iOS 17+) or the legacy DtSimulateLocation
    service (iOS < 17).
    """

    @abstractmethod
    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location to the given coordinates."""

    @abstractmethod
    async def clear(self) -> None:
        """Stop simulating and restore the real device location."""

    async def close(self) -> None:
        """Release resources owned by the concrete location service."""


class DvtLocationService(LocationService):
    """
    Location simulation for iOS 17+ devices via the DVT LocationSimulation
    instrument.

    Holds a reference to the underlying lockdown/RSD service so it can
    fully recreate the DvtProvider when the channel drops (e.g. screen
    lock over WiFi).

    Parameters
    ----------
    dvt_provider
        An active DvtProvider session connected to the target device.
    lockdown
        The lockdown or RSD service used to create the DvtProvider.
        Needed for reconnection.
    """

    def __init__(self, dvt_provider: DvtProvider, lockdown=None) -> None:
        self._dvt = dvt_provider
        self._lockdown = lockdown
        self._location_sim: LocationSimulation | None = None
        self._active = False
        self._reconnect_lock = asyncio.Lock()

    async def close(self) -> None:
        """Close the instrument and whichever DVT provider is current."""
        location_sim = self._location_sim
        self._location_sim = None
        if location_sim is not None:
            await close_async_resource(location_sim)

        dvt = self._dvt
        self._dvt = None
        await close_async_resource(dvt)
        self._active = False

    async def _ensure_instrument(self) -> LocationSimulation:
        """Lazily create, connect, and cache the LocationSimulation instrument."""
        if self._location_sim is None:
            instrument = LocationSimulation(self._dvt)
            try:
                await asyncio.wait_for(instrument.connect(), timeout=_DEVICE_IO_TIMEOUT)
            except Exception:
                await close_async_resource(instrument)
                raise
            self._location_sim = instrument
            logger.debug("DVT LocationSimulation instrument initialised and connected")
        return self._location_sim

    async def _reconnect(self) -> None:
        """Tear down and fully recreate the DVT provider and instrument.

        Retries with exponential backoff (2s, 4s, 8s, 16s, 30s) up to 5
        times.  This handles the case where the RSD/tunnel needs a moment
        to recover after a screen lock or brief WiFi interruption.
        """
        async with self._reconnect_lock:
            # Close the old instrument before its provider.  The instrument
            # owns a DTX channel of its own and dropping only the provider can
            # leave that channel alive across reconnects.
            old_location_sim = self._location_sim
            self._location_sim = None
            await close_async_resource(old_location_sim)
            await close_async_resource(self._dvt)

            if self._lockdown is None:
                raise RuntimeError("Cannot reconnect DVT: no lockdown/RSD reference")

            # Fast-fail: a blip usually recovers within 1-2s. If it doesn't,
            # the device is almost certainly gone (USB unplugged, tunnel dead)
            # — there's no point making the user wait 60s. 2 attempts with
            # 0.5s + 1.5s = ~2s worst case, then raise DeviceLostError.
            delays = [0.5, 1.5]
            last_exc: Exception | None = None
            for attempt, delay in enumerate(delays, start=1):
                new_dvt = None
                try:
                    new_dvt = DvtProvider(self._lockdown)
                    await asyncio.wait_for(new_dvt.__aenter__(), timeout=_DEVICE_IO_TIMEOUT)
                    self._dvt = new_dvt
                    logger.info("DVT provider reconnected on attempt %d", attempt)
                    return
                except Exception as exc:
                    await close_async_resource(new_dvt)
                    last_exc = exc
                    logger.warning(
                        "DVT reconnect attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt, len(delays), type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
            # Final try without delay
            new_dvt = None
            try:
                new_dvt = DvtProvider(self._lockdown)
                await asyncio.wait_for(new_dvt.__aenter__(), timeout=_DEVICE_IO_TIMEOUT)
                self._dvt = new_dvt
                logger.info("DVT provider reconnected on final attempt")
                return
            except Exception as exc:
                await close_async_resource(new_dvt)
                last_exc = exc
            logger.error("DVT provider reconnect exhausted — device likely lost")
            raise DeviceLostError(f"DVT reconnect failed: {last_exc}") from last_exc

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the DVT instrument channel."""
        try:
            sim = await self._ensure_instrument()
            await asyncio.wait_for(sim.set(lat, lng), timeout=_DEVICE_IO_TIMEOUT)
            self._active = True
            logger.info("DVT location set to (%.6f, %.6f)", lat, lng)
        except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                ConnectionResetError, asyncio.TimeoutError) as exc:
            logger.warning("DVT channel dropped (%s: %s); reconnecting and retrying",
                           type(exc).__name__, exc)
            await self._reconnect()
            sim = await self._ensure_instrument()
            await asyncio.wait_for(sim.set(lat, lng), timeout=_DEVICE_IO_TIMEOUT)
            self._active = True
            logger.info("DVT location set to (%.6f, %.6f) after reconnect", lat, lng)
        except Exception:
            logger.exception("Failed to set DVT simulated location")
            raise

    async def clear(self) -> None:
        """Clear the simulated location via the DVT instrument channel."""
        try:
            sim = await self._ensure_instrument()
            await asyncio.wait_for(sim.clear(), timeout=_DEVICE_IO_TIMEOUT)
            self._active = False
            logger.info("DVT simulated location cleared")
        except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                ConnectionResetError, asyncio.TimeoutError) as exc:
            logger.warning("DVT channel dropped during clear (%s: %s); reconnecting",
                           type(exc).__name__, exc)
            await self._reconnect()
            sim = await self._ensure_instrument()
            await asyncio.wait_for(sim.clear(), timeout=_DEVICE_IO_TIMEOUT)
            self._active = False
            logger.info("DVT simulated location cleared after reconnect")
        except Exception:
            logger.exception("Failed to clear DVT simulated location")
            raise


class LegacyLocationService(LocationService):
    """
    Location simulation for iOS < 17 devices via DtSimulateLocation.

    Parameters
    ----------
    lockdown_client
        A lockdown service provider (LockdownClient) for the target device.
    """

    def __init__(self, lockdown_client) -> None:
        self._lockdown = lockdown_client
        self._active = False

    async def _send_command(self, payloads: list[bytes]) -> None:
        """Send one legacy command and always close its transient channel.

        pymobiledevice3 opens a new developer service for every legacy call;
        keeping that channel scoped to one command prevents one leaked socket
        per position update.
        """
        service = await asyncio.wait_for(
            self._lockdown.start_lockdown_developer_service(_LEGACY_SERVICE_NAME),
            timeout=_DEVICE_IO_TIMEOUT,
        )
        try:
            for payload in payloads:
                await asyncio.wait_for(service.sendall(payload), timeout=_DEVICE_IO_TIMEOUT)
        finally:
            await close_async_resource(service)

    async def close(self) -> None:
        self._active = False

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the legacy service."""
        latitude = str(lat).encode()
        longitude = str(lng).encode()
        command = [
            struct.pack(">I", 0),
            struct.pack(">I", len(latitude)) + latitude,
            struct.pack(">I", len(longitude)) + longitude,
        ]
        try:
            await self._send_command(command)
            self._active = True
            logger.info("Legacy location set to (%.6f, %.6f)", lat, lng)
        except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                ConnectionResetError) as exc:
            logger.warning("Legacy location channel dropped (%s: %s); reconnecting and retrying",
                           type(exc).__name__, exc)
            try:
                await self._send_command(command)
                self._active = True
                logger.info("Legacy location set to (%.6f, %.6f) after reconnect", lat, lng)
            except Exception as retry_exc:
                logger.error("Legacy reconnect failed — device likely lost (%s)", retry_exc)
                raise DeviceLostError(f"Legacy reconnect failed: {retry_exc}") from retry_exc
        except Exception:
            logger.exception("Failed to set legacy simulated location")
            raise

    async def clear(self) -> None:
        """Clear the simulated location using the legacy service."""
        try:
            await self._send_command([struct.pack(">I", 1)])
            self._active = False
            logger.info("Legacy simulated location cleared")
        except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                ConnectionResetError) as exc:
            logger.warning("Legacy clear channel dropped (%s: %s); reconnecting",
                           type(exc).__name__, exc)
            try:
                await self._send_command([struct.pack(">I", 1)])
                self._active = False
            except Exception as retry_exc:
                logger.error("Legacy clear failed after reconnect (%s)", retry_exc)
                raise DeviceLostError(f"Legacy clear failed: {retry_exc}") from retry_exc
        except Exception:
            logger.exception("Failed to clear legacy simulated location")
            raise
