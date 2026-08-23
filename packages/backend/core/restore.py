"""Restore handler -- stop simulation and clear device location."""

from __future__ import annotations

import asyncio
import logging

from models.schemas import SimulationState

logger = logging.getLogger(__name__)


class RestoreHandler:
    """Stops all active simulation and clears the simulated location
    on the device, restoring the real GPS signal."""

    def __init__(self, engine):
        self.engine = engine

    async def restore(self) -> None:
        """Stop everything and clear the location service.

        1. Stop any active movement task.
        2. Clear the simulated location on the device.
        3. Reset engine state to IDLE.
        """
        engine = self.engine

        # Stop any running movement, including route-planning tasks that have
        # not changed the public state to NAVIGATING yet.
        if engine.has_active_work():
            await engine.stop()

        # Clear the simulated location on the device
        clear_error: Exception | None = None
        try:
            await asyncio.wait_for(engine.location_service.clear(), timeout=5.0)
        except Exception as exc:
            clear_error = exc
            logger.exception("Failed to clear device location")

        # Always leave movement stopped.  Only erase the last position after
        # the device acknowledged clear; otherwise a failed restore can be
        # retried and the UI still reflects the possibly spoofed position.
        engine.state = SimulationState.IDLE
        if clear_error is None:
            engine.current_position = None
            engine.distance_traveled = 0.0
            engine.distance_remaining = 0.0
            engine.lap_count = 0
            engine.segment_index = 0

        await engine._emit("state_change", {"state": engine.state.value})

        if clear_error is not None:
            await engine._emit("simulation_error", {
                "message": f"還原位置失敗: {clear_error}",
            })
            raise clear_error

        await engine._emit("restored", {})
        logger.info("Device location simulation cleared (restored real GPS)")

        logger.info("Simulation fully restored")
