"""Replays of a save's command log."""

from fastapi import APIRouter

__all__ = ["router"]

router = APIRouter(prefix="/saves", tags=["saves"])
