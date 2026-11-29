from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.location_service import DeviceLostError

from models.schemas import (
    MovementMode,
    TeleportRequest,
    NavigateRequest,
    LoopRequest,
    MultiStopRequest,
    RandomWalkRequest,
    JoystickStartRequest,
    SimulationStatus,
    Coordinate,
    CooldownSettings,
    CooldownStatus,
    CoordFormatRequest,
    CoordinateFormat,
)

router = APIRouter(prefix="/api/location", tags=["location"])


async def _engine():
    """Return the active SimulationEngine for an explicitly connected device.

    We allow rebuilding the engine on top of an existing device session, but
    never create a brand-new connection implicitly from a location endpoint.
    """
    from main import app_state
    import logging as _logging
    _log = _logging.getLogger("ios-locctl")

    if app_state.simulation_engine is not None:
        return app_state.simulation_engine

    dm = app_state.device_manager

    target_udid = next(iter(dm._connections.keys()), None)
    if target_udid is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "no_device",
                "message": "尚未連接任何 iOS 裝置,請先在裝置面板手動連線",
            },
        )

    _log.info("simulation_engine missing; rebuilding on active session for %s", target_udid)
    try:
        await app_state.create_engine_for_device(target_udid)
        if app_state.simulation_engine is not None:
            _log.info("Engine rebuild succeeded")
            return app_state.simulation_engine
    except Exception:
        _log.exception("Engine rebuild failed for %s", target_udid)
        try:
            await app_state.stop_engine(forget_position=True)
            await dm.disconnect(target_udid)
        except Exception:
            _log.exception("Engine rebuild cleanup failed for %s", target_udid)

    raise HTTPException(
        status_code=503,
        detail={
            "code": "engine_unavailable",
            "message": "裝置已連線但模擬引擎不可用,請重新連線裝置後再試(詳見 ~/.ios-locctl/logs/backend.log)",
        },
    )


async def _handle_device_lost(exc: Exception) -> "HTTPException":
    """Clean up after a DeviceLostError: disconnect the stale device from
    DeviceManager, drop the simulation engine, broadcast an explicit
    `device_disconnected` WebSocket event so the frontend can banner it.
    Returns an HTTPException the caller should raise."""
    from main import app_state
    from api.websocket import broadcast
    import logging as _logging
    _log = _logging.getLogger("ios-locctl")

    dm = app_state.device_manager
    lost_udids = list(dm._connections.keys())
    try:
        await app_state.stop_engine(forget_position=True)
    except Exception:
        _log.exception("device_lost cleanup: stop simulation failed")
    for udid in lost_udids:
        try:
            await dm.disconnect(udid)
            _log.info("device_lost cleanup: disconnected %s", udid)
        except Exception:
            _log.exception("device_lost cleanup: disconnect failed for %s", udid)

    try:
        await broadcast("device_disconnected", {
            "udids": lost_udids,
            "reason": "device_lost",
            "error": str(exc),
        })
    except Exception:
        _log.exception("Failed to broadcast device_disconnected")

    return HTTPException(
        status_code=503,
        detail={
            "code": "device_lost",
            "message": "裝置連線中斷(USB 拔除或 Tunnel 死亡),請重新插上 USB 後再操作",
        },
    )


def _cooldown():
    from main import app_state
    return app_state.cooldown_timer


def _coord_fmt():
    from main import app_state
    return app_state.coord_formatter


# ── Simulation modes ─────────────────────────────────────

class ApplySpeedRequest(BaseModel):
    mode: MovementMode = MovementMode.WALKING
    speed_kmh: float | None = Field(default=None, ge=0.1, le=300.0)
    speed_min_kmh: float | None = Field(default=None, ge=0.1, le=300.0)
    speed_max_kmh: float | None = Field(default=None, ge=0.1, le=300.0)


@router.post("/apply-speed")
async def apply_speed(req: ApplySpeedRequest):
    """Hot-swap the active navigation's speed profile. The current
    _move_along_route loop re-interpolates from the current position
    with the new speed; already-completed progress is kept."""
    from config import resolve_speed_profile
    engine = await _engine()
    profile = resolve_speed_profile(
        req.mode.value,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh,
        speed_max_kmh=req.speed_max_kmh,
    )
    swapped = engine.apply_speed(profile)
    if not swapped:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_active_route",
                    "message": "目前沒有進行中的路線,無法套用新速度"},
        )
    return {"status": "applied", "speed_mps": profile["speed_mps"]}


@router.post("/teleport")
async def teleport(req: TeleportRequest):
    engine = await _engine()
    cooldown = _cooldown()

    # Enforce cooldown server-side: if enabled and currently active,
    # refuse the teleport so API clients cannot bypass the UI guard.
    if cooldown.enabled and cooldown.is_active and cooldown.remaining > 0:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "cooldown_active",
                "message": f"冷卻中,還需等待 {int(cooldown.remaining)} 秒",
                "remaining_seconds": cooldown.remaining,
            },
        )

    old_pos = engine.current_position
    try:
        await engine.teleport(req.lat, req.lng)
    except HTTPException:
        raise
    except DeviceLostError as e:
        raise (await _handle_device_lost(e))
    except Exception as e:
        import traceback, logging
        logging.getLogger("ios-locctl").error("Teleport failed:\n%s", traceback.format_exc())
        # Also inspect the cause — nested DeviceLostError (e.g. re-raised from
        # the simulation engine retry loop) should still trigger cleanup.
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))

    # Start cooldown if enabled and there was a previous position
    if old_pos and cooldown.enabled:
        await cooldown.start(old_pos.lat, old_pos.lng, req.lat, req.lng)

    return {"status": "ok", "lat": req.lat, "lng": req.lng}


@router.post("/navigate")
async def navigate(req: NavigateRequest):
    engine = await _engine()
    engine.start_background(engine.navigate(
        Coordinate(lat=req.lat, lng=req.lng), req.mode,
        direct_route=req.direct_route,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
    ))
    return {"status": "started", "destination": {"lat": req.lat, "lng": req.lng}, "mode": req.mode}


@router.post("/loop")
async def loop(req: LoopRequest):
    engine = await _engine()
    engine.start_background(engine.start_loop(
        req.waypoints, req.mode,
        direct_route=req.direct_route,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
    ))
    return {"status": "started", "waypoints": len(req.waypoints), "mode": req.mode}


@router.post("/multistop")
async def multi_stop(req: MultiStopRequest):
    engine = await _engine()
    engine.start_background(engine.multi_stop(
        req.waypoints, req.mode, req.stop_duration, req.loop,
        direct_route=req.direct_route,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
    ))
    return {"status": "started", "stops": len(req.waypoints), "mode": req.mode}


@router.post("/randomwalk")
async def random_walk(req: RandomWalkRequest):
    engine = await _engine()
    engine.start_background(engine.random_walk(
        req.center, req.radius_m, req.mode,
        direct_route=req.direct_route,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
    ))
    return {"status": "started", "radius_m": req.radius_m, "mode": req.mode}


@router.post("/joystick/start")
async def joystick_start(req: JoystickStartRequest):
    engine = await _engine()
    try:
        await engine.joystick_start(
            req.mode,
            speed_kmh=req.speed_kmh,
            speed_min_kmh=req.speed_min_kmh,
            speed_max_kmh=req.speed_max_kmh,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "started", "mode": req.mode}


@router.post("/joystick/stop")
async def joystick_stop():
    engine = await _engine()
    await engine.joystick_stop()
    return {"status": "stopped"}


@router.post("/pause")
async def pause():
    engine = await _engine()
    await engine.pause()
    return {"status": "paused"}


@router.post("/resume")
async def resume():
    engine = await _engine()
    await engine.resume()
    return {"status": "resumed"}


async def _restore_and_forget():
    """Clear the simulated location and forget the persisted position.

    * No device connected (already unplugged): there is nothing left to clear
      over the wire, so forget the stale spoofed position (otherwise a later
      reconnect would replay it) and report success instead of an error the
      user can do nothing about.
    * Device disappears *during* the clear: run the normal device-lost cleanup
      so the UI/engine state does not get stuck.
    """
    from main import app_state
    import logging as _logging
    _log = _logging.getLogger("ios-locctl")

    try:
        engine = await _engine()
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.status_code == 400 and detail.get("code") == "no_device":
            _log.warning("Restore requested with no connected device; forgetting saved position")
            app_state.clear_last_position()
            return {"status": "restored", "device_connected": False}
        raise

    try:
        await engine.restore()
    except HTTPException:
        raise
    except Exception as e:
        _log.exception("Restore failed")
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))

    app_state.clear_last_position()
    return {"status": "restored", "device_connected": True}


@router.post("/restore")
async def restore():
    return await _restore_and_forget()


@router.post("/stop")
async def stop_movement():
    """Stop active movement without clearing the simulated location.
    Keeps the device at its last reported position instead of restoring
    real GPS — restore() is a separate endpoint for that."""
    engine = await _engine()
    await engine.stop()
    return {"status": "stopped"}


@router.delete("/simulation")
async def stop_simulation():
    """Legacy endpoint: stop + restore. Kept for backwards compatibility,
    prefer /stop (movement only) or /restore (clear location)."""
    await _restore_and_forget()
    return {"status": "stopped"}


@router.get("/debug")
async def debug_info():
    """Debug endpoint to check engine and location service state."""
    from main import app_state
    engine = app_state.simulation_engine
    if engine is None:
        return {"engine": None}
    loc_svc = engine.location_service
    return {
        "engine": type(engine).__name__,
        "state": engine.state.value if engine.state else None,
        "current_position": {"lat": engine.current_position.lat, "lng": engine.current_position.lng} if engine.current_position else None,
        "location_service": type(loc_svc).__name__ if loc_svc else None,
        "location_service_active": getattr(loc_svc, '_active', None),
    }


@router.get("/status", response_model=SimulationStatus)
async def get_status():
    engine = await _engine()
    status = engine.get_status()
    cooldown = _cooldown()
    cs = cooldown.get_status()
    status.cooldown_remaining = cs["remaining_seconds"]
    return status


# ── Cooldown ──────────────────────────────────────────────

@router.get("/cooldown/status", response_model=CooldownStatus, tags=["cooldown"])
async def cooldown_status():
    cd = _cooldown()
    s = cd.get_status()
    return CooldownStatus(**s)


@router.put("/cooldown/settings", tags=["cooldown"])
async def cooldown_settings(req: CooldownSettings):
    cd = _cooldown()
    cd.enabled = req.enabled
    if not req.enabled:
        await cd.dismiss()
    return {"enabled": cd.enabled}


@router.post("/cooldown/dismiss", tags=["cooldown"])
async def cooldown_dismiss():
    cd = _cooldown()
    await cd.dismiss()
    return {"status": "dismissed"}


# ── Coordinate format ────────────────────────────────────

@router.get("/settings/coord-format", tags=["settings"])
async def get_coord_format():
    fmt = _coord_fmt()
    return {"format": fmt.format.value}


@router.put("/settings/coord-format", tags=["settings"])
async def set_coord_format(req: CoordFormatRequest):
    fmt = _coord_fmt()
    fmt.format = req.format
    return {"format": fmt.format.value}
