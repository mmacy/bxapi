"""Campaigns and their adventures."""

from fastapi import APIRouter

__all__ = ["router"]

router = APIRouter(prefix="/campaigns", tags=["campaigns"])
