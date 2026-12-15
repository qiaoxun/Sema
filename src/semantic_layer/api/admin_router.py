from typing import Annotated

from fastapi import APIRouter, Depends

from semantic_layer.auth.context import CallerContext, require_caller_context

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@router.get("/ping")
async def admin_ping(
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> dict[str, str]:
    """Scaffold liveness check for the admin control-plane router (Spec 05/06)."""
    return {"status": "ok", "scope": "admin"}
