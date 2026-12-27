"""Campaigns that start from a session or a document, and the documents that leave the server."""

from fastapi import APIRouter

__all__ = ["router"]

router = APIRouter(tags=["campaigns"])
