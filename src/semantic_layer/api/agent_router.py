from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])


@router.get("/ping")
async def agent_ping() -> dict[str, str]:
    """Scaffold liveness check for the OpenAPI agent tool router (Spec 05)."""
    return {"status": "ok", "scope": "agent"}
