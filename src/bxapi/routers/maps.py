"""Settings, which are maps that several adventures share, and checks of an adventure's placement on one."""

from fastapi import APIRouter

__all__ = ["router"]

router = APIRouter(tags=["settings"])
