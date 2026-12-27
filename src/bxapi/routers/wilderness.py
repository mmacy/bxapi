"""The wilderness rules, and rolls on the tables for wilderness travel and wandering encounters."""

from fastapi import APIRouter

__all__ = ["generate_router", "rules_router"]

rules_router = APIRouter(prefix="/rules/wilderness", tags=["rules"])

generate_router = APIRouter(prefix="/generate", tags=["generate"])
