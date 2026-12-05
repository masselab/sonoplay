import time

from fastapi import APIRouter

router = APIRouter(tags=["health"])

_startup_time: float = 0.0


def set_startup_time(t: float) -> None:
    global _startup_time
    _startup_time = t


@router.get("/health")
async def health_check():
    uptime = time.time() - _startup_time if _startup_time > 0 else 0
    return {
        "status": "healthy",
        "uptime_seconds": round(uptime, 2)
    }
