"""System utility endpoints — open files / folders for the user.

USAGE.md is rendered inline by the frontend (UsageModal.tsx imports it at
build time via Vite ?raw), so no backend endpoint is needed for it.
"""

import logging
import os
import platform
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/system", tags=["system"])

logger = logging.getLogger(__name__)


def _open_native(path: Path) -> None:
    """Open a file or folder with the OS default application (macOS only)."""
    subprocess.Popen(["open", str(path)])


@router.post("/open-log")
async def open_log():
    """Open backend.log in the OS default text editor so the user can copy
    it for bug reports. Falls back to opening the log folder if the file
    is missing."""
    log_dir = Path.home() / ".ios-locctl" / "logs"
    log_file = log_dir / "backend.log"
    target = log_file if log_file.exists() else log_dir
    if not target.exists():
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir
    try:
        _open_native(target)
    except Exception as exc:
        logger.exception("Failed to open log path %s", target)
        raise HTTPException(status_code=500, detail={"code": "open_log_failed",
                                                     "message": f"無法開啟 log:{exc}"})
    return {"status": "opened", "path": str(target)}


@router.post("/open-log-folder")
async def open_log_folder():
    """Open the ~/.ios-locctl/logs folder in the file manager."""
    log_dir = Path.home() / ".ios-locctl" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        _open_native(log_dir)
    except Exception as exc:
        logger.exception("Failed to open log folder %s", log_dir)
        raise HTTPException(status_code=500, detail={"code": "open_log_failed",
                                                     "message": f"無法開啟資料夾:{exc}"})
    return {"status": "opened", "path": str(log_dir)}




def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return f"<{cmd[0]} failed: {exc.__class__.__name__}: {exc}>"


def _pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:  # noqa: BLE001
        return "unknown"


@router.get("/diagnostics")
async def diagnostics(log_lines: int = 400):
    """Plain-text diagnostic report the user can paste into a bug report."""
    from main import app_state

    dm = app_state.device_manager
    out: list[str] = ["===== ios-locctl diagnostics ====="]
    out.append(f"frozen(Electron bundle): {getattr(sys, 'frozen', False)}")
    out.append(f"euid: {os.geteuid()} (0 = root / dev)")
    out.append(f"macOS: {platform.mac_ver()[0]}  arch: {platform.machine()}")
    out.append(f"python: {sys.version.split()[0]}")
    for pkg in ("pymobiledevice3", "developer_disk_image", "cryptography", "fastapi", "uvicorn"):
        out.append(f"{pkg}: {_pkg_version(pkg)}")

    out.append("")
    out.append("--- usbmux devices ---")
    try:
        from pymobiledevice3.usbmux import list_devices
        for d in await list_devices():
            out.append(f"{d.serial} [{getattr(d, 'connection_type', '?')}]")
    except Exception as exc:  # noqa: BLE001
        out.append(f"list_devices failed: {exc.__class__.__name__}: {exc}")

    out.append("")
    out.append("--- active connections ---")
    for udid, conn in dm._connections.items():
        out.append(f"{udid} iOS {conn.ios_version} via {conn.connection_type} name={conn.device_name}")
    if not dm._connections:
        out.append("(none)")

    out.append("")
    out.append("--- pair records (~/.pymobiledevice3) ---")
    try:
        home = Path.home() / ".pymobiledevice3"
        out.extend(sorted(p.name for p in home.glob("*.plist")) or ["(none)"])
    except Exception as exc:  # noqa: BLE001
        out.append(f"<{exc}>")

    out.append("")
    out.append("--- tunnel interfaces / routes ---")
    out.append(_run(["/bin/sh", "-c", "ifconfig | grep -E '^utun|inet6 fd' | head -30"]))
    out.append(_run(["/bin/sh", "-c", "netstat -rn -f inet6 | grep -E 'utun|fd[0-9a-f]{2}:' | head -20"]))

    out.append("")
    out.append(f"--- backend.log (last {log_lines} lines) ---")
    import main as _main
    log_file = _main.LOG_FILE or (Path.home() / ".ios-locctl" / "logs" / "backend.log")
    out.append(f"(log file: {log_file})")
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        out.extend(lines[-max(1, min(log_lines, 3000)):])
    except Exception as exc:  # noqa: BLE001
        out.append(f"<cannot read log: {exc}>")

    out.append("")
    out.append("--- electron.log (last 60 lines) ---")
    try:
        el = (Path.home() / ".ios-locctl" / "logs" / "electron.log").read_text(
            encoding="utf-8", errors="replace").splitlines()
        out.extend(el[-60:])
    except Exception as exc:  # noqa: BLE001
        out.append(f"<no electron.log: {exc.__class__.__name__}>")

    return {"text": "\n".join(out)}
