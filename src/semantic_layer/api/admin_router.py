from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/ping")
async def admin_ping() -> dict[str, str]:
    """Scaffold liveness check for the admin control-plane router (Spec 05/06)."""
    return {"status": "ok", "scope": "admin"}
