import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import API_HOST, API_PORT, SETTINGS_FILE, DEFAULT_LOCATION
from core.device_manager import DeviceManager
from services.cooldown import CooldownTimer
from services.bookmarks import BookmarkManager
from services.coord_format import CoordinateFormatter
from services.reconnect import ReconnectManager
from services.routes import RouteManager

# Configure logging
_log_fmt = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
_log_dir = Path.home() / ".ios-locctl" / "logs"
LOG_FILE: Path | None = None
_handlers = [logging.StreamHandler()]
try:
    _log_dir.mkdir(parents=True, exist_ok=True)
    # A previous `sudo` dev run can leave backend.log root-owned; a normal-user
    # (packaged) backend then cannot open it. Fall back to a per-uid file so
    # logging (and the diagnostics report) never silently disappears.
    for _name in ("backend.log", f"backend-{os.getuid()}.log"):
        try:
            _file_handler = RotatingFileHandler(
                _log_dir / _name,
                maxBytes=2 * 1024 * 1024,  # 2 MB
                backupCount=3,
                encoding="utf-8",
            )
        except OSError:
            continue
        _file_handler.setFormatter(logging.Formatter(_log_fmt))
        _file_handler.setLevel(logging.INFO)
        _handlers.append(_file_handler)
        LOG_FILE = _log_dir / _name
        break
except Exception:
    pass
logging.basicConfig(level=logging.INFO, format=_log_fmt, handlers=_handlers, force=True)
logger = logging.getLogger("ios-locctl")


def _install_crash_logging() -> None:
    """Make sure uncaught errors land in the log file, not just on a console
    nobody sees in the packaged app."""
    import sys
    import threading

    def _hook(exc_type, exc, tb):
        logger.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook
    threading.excepthook = lambda a: logger.critical(
        "Uncaught thread exception in %s", getattr(a.thread, "name", "?"),
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback),
    )


def _log_startup_banner() -> None:
    import platform
    import sys
    from importlib.metadata import version as _v

    def pv(n):
        try:
            return _v(n)
        except Exception:
            return "?"

    logger.info(
        "=== ios-locctl backend start === frozen=%s euid=%s macOS=%s arch=%s python=%s "
        "pymobiledevice3=%s log=%s",
        getattr(sys, "frozen", False), os.geteuid(), platform.mac_ver()[0],
        platform.machine(), sys.version.split()[0], pv("pymobiledevice3"), LOG_FILE,
    )
    if LOG_FILE is None:
        logger.error("Could not open any log file in %s; logging to console only", _log_dir)


_install_crash_logging()


class AppState:
    """Central application state — shared across API endpoints."""

    def __init__(self):
        self.device_manager = DeviceManager()
        self.simulation_engine = None  # Created when a device connects
        self.cooldown_timer = CooldownTimer()
        self.bookmark_manager = BookmarkManager()
        self.route_manager = RouteManager()
        self.coord_formatter = CoordinateFormatter()
        self.reconnect_manager = None
        self._engine_lock = asyncio.Lock()
        self._last_position = None
        self._last_save_time = 0
        self._load_settings()

    def _load_settings(self):
        if SETTINGS_FILE.exists():
            try:
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                pos = data.get("last_position")
                if pos:
                    # A previous sudo-launched dev build can leave this file
                    # root-owned. Do not trust an unwritable stale location:
                    # it cannot be cleared persistently by the normal user.
                    if os.access(SETTINGS_FILE, os.W_OK):
                        self._last_position = pos
                    else:
                        logger.warning(
                            "Ignoring last_position from unwritable settings file %s",
                            SETTINGS_FILE,
                        )
                fmt = data.get("coord_format")
                if fmt:
                    from models.schemas import CoordinateFormat
                    self.coord_formatter.format = CoordinateFormat(fmt)
                cd = data.get("cooldown_enabled")
                if cd is not None:
                    self.cooldown_timer.enabled = cd
            except (json.JSONDecodeError, OSError, ValueError, KeyError):
                logger.warning("Settings file malformed or unreadable; using defaults", exc_info=True)

    def save_settings(self):
        data = {
            "last_position": self._last_position,
            "coord_format": self.coord_formatter.format.value,
            "cooldown_enabled": self.cooldown_timer.enabled,
        }
        try:
            SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning("Failed to save settings: %s", e)

    def get_initial_position(self) -> dict:
        if self._last_position:
            return self._last_position
        # Could try IP geolocation here; fallback to default
        return DEFAULT_LOCATION

    def update_last_position(self, lat: float, lng: float):
        import time
        self._last_position = {"lat": lat, "lng": lng}
        # 節流：每 5 秒最多存一次，避免頻繁寫檔
        now = time.time()
        if now - self._last_save_time >= 5:
            self._last_save_time = now
            self.save_settings()

    def clear_last_position(self):
        """Forget the persisted simulated position after a successful restore."""
        self._last_position = None
        self._last_save_time = 0
        self.save_settings()

    async def create_engine_for_device(self, udid: str):
        """Create a SimulationEngine for the connected device."""
        from core.simulation_engine import SimulationEngine
        from api.websocket import broadcast

        async with self._engine_lock:
            old_engine = self.simulation_engine
            if old_engine is not None:
                await old_engine.stop()
                self.simulation_engine = None

            loc_service = await self.device_manager.get_location_service(udid)

            async def event_callback(event_type: str, data: dict):
                await broadcast(event_type, data)
                if event_type == "position_update" and "lat" in data:
                    self.update_last_position(data["lat"], data["lng"])

            async def device_lost_callback(_exc: Exception):
                """Release all app-side resources after a background task loses the device."""
                try:
                    await self.stop_engine(forget_position=True)
                except Exception:
                    logger.exception("Background device-lost engine cleanup failed")
                try:
                    await self.device_manager.disconnect(udid)
                except Exception:
                    logger.exception("Background device-lost connection cleanup failed for %s", udid)

            self.simulation_engine = SimulationEngine(
                loc_service,
                event_callback,
                on_device_lost=device_lost_callback,
            )

            # Set initial position and push to device
            init = self.get_initial_position()
            from models.schemas import Coordinate
            self.simulation_engine.current_position = Coordinate(
                lat=init["lat"], lng=init["lng"]
            )

            # Actually simulate the position on the device
            try:
                await loc_service.set(init["lat"], init["lng"])
                logger.info("Initial position set on device: (%.6f, %.6f)", init["lat"], init["lng"])
            except Exception as exc:
                logger.exception("Failed to push initial position to device; clearing engine")
                self.simulation_engine = None
                try:
                    await broadcast("device_error", {
                        "udid": udid,
                        "stage": "initial_position",
                        "error": f"{exc.__class__.__name__}: {exc}",
                    })
                except Exception:
                    pass
                raise

            # Setup reconnect manager
            self.reconnect_manager = ReconnectManager(self.device_manager)

            logger.info("Simulation engine created for device %s", udid)

    async def stop_engine(self, *, forget_position: bool = False):
        """Stop and detach the current simulation engine safely.

        ``forget_position`` is used when the device connection is being
        dropped.  In that case the process may no longer be able to send the
        device-side clear command, so retaining the last point would make a
        later reconnect replay stale state.
        """
        async with self._engine_lock:
            engine = self.simulation_engine
            try:
                if engine is not None:
                    await engine.stop()
            finally:
                self.simulation_engine = None
                if forget_position:
                    self.clear_last_position()
                    await self.cooldown_timer.dismiss()
                    if self.reconnect_manager is not None:
                        self.reconnect_manager.cancel()


app_state = AppState()


# ── Lifespan ─────────────────────────────────────────────

async def _usbmux_presence_watchdog():
    """Poll usbmuxd every 2 s for both directions:

    * **Disappearance** — a UDID present in DeviceManager._connections that
      drops off the usbmux list for 2 consecutive polls is treated as USB
      unplug: disconnect, clear simulation_engine, broadcast device_disconnected.
    WiFi (Network) devices are skipped — those are covered by the WiFi
    tunnel watchdog. Consecutive-miss debouncing protects against usbmuxd
    re-enumeration hiccups.
    """
    import asyncio
    from pymobiledevice3.usbmux import list_devices
    from api.websocket import broadcast

    miss_counts: dict[str, int] = {}
    miss_threshold = 2

    while True:
        await asyncio.sleep(2.0)
        try:
            dm = app_state.device_manager
            connected = {
                udid for udid, conn in dm._connections.items()
                if getattr(conn, "connection_type", "USB") == "USB"
            }

            try:
                raw = await list_devices()
            except Exception:
                logger.debug("usbmux list_devices failed in watchdog", exc_info=True)
                continue
            present_usb = {
                r.serial for r in raw
                if getattr(r, "connection_type", "USB") == "USB"
            }

            # --- Disappearance detection ---
            lost_now: list[str] = []
            for udid in connected:
                if udid in present_usb:
                    miss_counts.pop(udid, None)
                else:
                    miss_counts[udid] = miss_counts.get(udid, 0) + 1
                    if miss_counts[udid] >= miss_threshold:
                        lost_now.append(udid)

            if lost_now:
                logger.warning("usbmux watchdog: device(s) gone → %s", lost_now)
                for udid in lost_now:
                    miss_counts.pop(udid, None)
                    try:
                        await app_state.stop_engine(forget_position=True)
                        await dm.disconnect(udid)
                    except Exception:
                        logger.exception("watchdog: disconnect failed for %s", udid)
                try:
                    await broadcast("device_disconnected", {
                        "udids": lost_now,
                        "reason": "usb_unplugged",
                    })
                except Exception:
                    logger.exception("watchdog: broadcast (disconnected) failed")
                continue  # skip appearance logic this tick

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("usbmux watchdog iteration crashed; continuing")


@asynccontextmanager
async def lifespan(application: FastAPI):
    import asyncio
    # ── Startup ──
    _log_startup_banner()
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, ctx: logger.error(
            "Unhandled asyncio error: %s", ctx.get("message"), exc_info=ctx.get("exception")
        )
    )
    logger.info("Starting backend services…")
    try:
        devices = await app_state.device_manager.discover_devices()
        if devices:
            logger.info("Discovered %d device(s) on startup; waiting for explicit connect", len(devices))
        else:
            logger.info("No iOS devices found on startup")
    except Exception:
        logger.exception("Startup device scan failed")

    watchdog_task = asyncio.create_task(_usbmux_presence_watchdog())

    yield

    # ── Shutdown ──
    watchdog_task.cancel()
    try:
        await watchdog_task
    except (asyncio.CancelledError, Exception):
        pass

    await app_state.stop_engine(forget_position=True)
    app_state.save_settings()
    await app_state.device_manager.disconnect_all()
    logger.info("Shut down")


# ── FastAPI app ───────────────────────────────────────────

app = FastAPI(title="ios-locctl", version="0.1.0", description="iOS Location Simulator", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
from api.device import router as device_router
from api.location import router as location_router
from api.route import router as route_router
from api.geocode import router as geocode_router
from api.bookmarks import router as bookmarks_router
from api.websocket import router as ws_router
from api.system import router as system_router
from api.mushrooms import router as mushrooms_router

app.include_router(device_router)
app.include_router(location_router)
app.include_router(route_router)
app.include_router(geocode_router)
app.include_router(system_router)
app.include_router(bookmarks_router)
app.include_router(ws_router)
app.include_router(mushrooms_router)


@app.get("/")
async def root():
    return {
        "name": "ios-locctl",
        "version": "0.1.0",
        "status": "running",
        "initial_position": app_state.get_initial_position(),
    }



if __name__ == "__main__":
    # Disable uvloop — incompatible with Python 3.13 TLS-PSK (WiFi RemotePairing)
    # log_config=None: let uvicorn errors propagate to our root logger (file);
    # access_log=False: the UI polls constantly and would flood the file.
    uvicorn.run("main:app", host=API_HOST, port=API_PORT, reload=False, loop="asyncio",
                log_config=None, access_log=False)
