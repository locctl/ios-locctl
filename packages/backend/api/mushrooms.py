"""Local-only, explicit requests for browser-backed mushroom reads."""

from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request

from models.mushrooms import MushroomSnapshot
from services.mushrooms import MushroomService


def require_local_frontend(request: Request) -> None:
    # Protect these sensitive operations independently of the app's permissive
    # legacy CORS settings. Electron file:// pages have the opaque 'null' origin.
    if request.headers.get("X-Ioslocctl-Mushrooms") != "1":
        raise HTTPException(403, "Explicit mushroom request required")
    origin = request.headers.get("origin")
    if origin and origin != "null":
        parsed = urlparse(origin)
        if not (
            parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
            and parsed.netloc in ("localhost:5173", "127.0.0.1:5173")
        ):
            raise HTTPException(403, "Local frontend required")


router = APIRouter(
    prefix="/api/mushrooms", tags=["mushrooms"],
    dependencies=[Depends(require_local_frontend)],
)
service = MushroomService()


@router.post("/refresh", response_model=MushroomSnapshot)
async def refresh(rediscover: bool = False):
    return await service.refresh(rediscover=rediscover)


@router.post("/login")
async def open_login():
    return await service.open_login()
