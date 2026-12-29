"""Adaptive Card helpers for the Teams Ask AI task module."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any


def bind_ask_ai_notification(card: Mapping[str, Any], notification_id: str) -> dict[str, Any]:
    """Attach a server-issued notification ID to Ask AI card actions.

    Renderers deliberately do not know a notification ID.  Binding it between
    notification creation and Bot Framework delivery makes the card action a
    capability for one persisted Teams message, rather than trusting a
    caller-provided risk ID.
    """
    bound = deepcopy(dict(card))
    content = bound.get("content")
    if not isinstance(content, dict):
        return bound
    actions = content.get("actions")
    if not isinstance(actions, list):
        return bound
    for action in actions:
        if not isinstance(action, dict):
            continue
        data = action.get("data")
        if isinstance(data, dict) and data.get("action") == "ask_ai":
            data["notification_id"] = notification_id
    return bound


def render_ask_ai_dialog(
    *,
    risk_id: str | None,
    title: str | None,
    session_id: str | None,
    answer: str | None = None,
    notice: str | None = None,
    error: bool = False,
) -> dict[str, Any]:
    """Render a compact task-module card; no question text is persisted."""
    display_title = title or "Risk"
    body: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": "Ask AI about this risk", "size": "Medium", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": display_title, "weight": "Bolder", "wrap": True, "spacing": "Small"},
        {"type": "TextBlock", "text": f"Risk ID: {risk_id or 'Unavailable'}", "isSubtle": True, "wrap": True, "spacing": "None"},
    ]
    if notice:
        body.append({"type": "TextBlock", "text": notice, "color": "Attention" if error else "Default", "wrap": True, "spacing": "Medium"})
    if answer:
        body.append({"type": "Container", "style": "emphasis", "spacing": "Medium", "items": [
            {"type": "TextBlock", "text": "Answer", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": answer, "wrap": True, "spacing": "Small"},
        ]})
    elif session_id:
        body.append({"type": "Container", "style": "emphasis", "spacing": "Medium", "items": [
            {"type": "TextBlock", "text": "Answer", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": "Your answer will appear here after Send.", "isSubtle": True, "wrap": True, "spacing": "Small"},
        ]})
    if session_id:
        prompt = "Ask a follow-up question" if answer else "Ask a question about this risk"
        body.append({"type": "Input.Text", "id": "question", "placeholder": prompt, "isMultiline": True, "maxLength": 2000, "spacing": "Medium"})
        actions = [{"type": "Action.Submit", "title": "Send", "data": {
            "action": "ask_ai_question", "session_id": session_id,
        }}]
    else:
        actions = []
    return {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard", "version": "1.4", "body": body, "actions": actions,
    }
