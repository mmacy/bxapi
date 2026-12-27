"""The runs of a campaign: opening, closing, and abandoning one, and linking a session to one."""

from fastapi import APIRouter

__all__ = ["router"]

router = APIRouter(prefix="/campaigns", tags=["campaigns"])
