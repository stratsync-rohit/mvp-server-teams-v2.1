"""Minimal, short-lived binding between a Teams user and an Ask AI dialog."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from src.repositories._base import MongoRepository, maybe_await, utcnow


class AskAISessionRepository(MongoRepository):
    """Store no question/answer text, tokens, or risk payloads."""

    collection_name = "ask_ai_sessions"

    async def create(self, session: dict[str, Any], *, ttl_seconds: int) -> None:
        value = dict(session)
        value["created_at"] = utcnow()
        value["expires_at"] = value["created_at"] + timedelta(seconds=ttl_seconds)
        await maybe_await(self.collection.insert_one(value))

    async def get_active(self, session_id: str) -> dict[str, Any] | None:
        return await maybe_await(self.collection.find_one({
            "session_id": session_id,
            "expires_at": {"$gt": utcnow()},
        }))
