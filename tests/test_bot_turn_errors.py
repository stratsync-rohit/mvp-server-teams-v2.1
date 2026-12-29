"""Turn failures retain useful diagnostics without exposing provider secrets."""

import logging
from types import SimpleNamespace

import pytest
from botbuilder.core import TurnContext
from botbuilder.core.adapters import TestAdapter as BotTestAdapter
from botbuilder.schema import Activity
from fastapi.testclient import TestClient
from pythonjsonlogger.json import JsonFormatter

from src.api.dependencies import Container
from src.application import create_app
from src.bot.adapter import create_adapter
from src.bot.handlers.risk_bot import RiskBot


def _fail_with_provider_secrets():
    try:
        raise ValueError("Authorization: Bearer private-token; password=private-password")
    except ValueError as cause:
        raise RuntimeError("https://provider/?api_key=private-key") from cause


def _assert_safe_exception(record):
    assert [item["type"] for item in record.exceptions] == ["RuntimeError", "ValueError"]
    assert all(item["frames"] for item in record.exceptions)
    assert record.exceptions[0]["frames"][-1]["function"] == "_fail_with_provider_secrets"
    assert record.activity_id == "failed-action"
    assert record.exc_info is None
    formatted = JsonFormatter().format(record)
    assert "private-token" not in formatted
    assert "private-password" not in formatted
    assert "private-key" not in formatted
    assert "Authorization" not in formatted


@pytest.mark.asyncio
@pytest.mark.parametrize("activity_type", ["message", "invoke"])
async def test_uncaught_turn_exception_emits_safe_diagnostics_and_generic_fallback(caplog, activity_type):
    # Authentication is not exercised here; no credentials or network calls.
    adapter = create_adapter(SimpleNamespace(
        microsoft_app_id="test-app", microsoft_app_password="test-password",
        microsoft_app_tenant_id="test-tenant", microsoft_app_type="SingleTenant",
    ))
    transport = BotTestAdapter()
    activity = Activity().deserialize({
        "type": activity_type, "id": "failed-action", "channelId": "msteams",
        "conversation": {"id": "conversation-1"},
        **({"name": "adaptiveCard/action", "value": {"action": {
            "type": "Action.Execute", "verb": "show_risk_view",
            "data": {"action": "show_risk_view", "risk_id": "RSK-1", "view": "details"},
        }}} if activity_type == "invoke" else {}),
    })

    class FailingService:
        async def register_channel_from_activity(self, context):
            _fail_with_provider_secrets()

    bot = RiskBot(teams_service=FailingService())
    transport.on_turn_error = adapter.on_turn_error
    with caplog.at_level(logging.ERROR):
        await transport.run_pipeline(TurnContext(transport, activity), bot.on_turn)

    assert [reply.text for reply in transport.activity_buffer] == [
        "The risk bot could not process this request.",
    ]
    record = next(record for record in caplog.records if record.message == "bot_turn_error")
    _assert_safe_exception(record)
    assert record.activity_type == activity_type
    assert record.activity_name == activity.name


def test_adapter_exception_escaping_to_http_route_is_also_logged_safely(caplog):
    class FailingAdapter:
        async def process_activity(self, auth_header, activity, callback):
            _fail_with_provider_secrets()

    app = create_app()
    app.state.container = Container(adapter=FailingAdapter(), bot=RiskBot())
    # create_app configures the root logger; restore pytest's capture handler.
    logging.getLogger().addHandler(caplog.handler)
    with caplog.at_level(logging.ERROR):
        response = TestClient(app, raise_server_exceptions=False).post("/api/messages", json={
            "type": "message", "id": "failed-action",
        })
    assert response.status_code == 500
    assert response.json()["error"] == {"code": "INTERNAL_ERROR", "message": "An internal error occurred."}
    record = next(record for record in caplog.records if record.message == "bot_activity_failed")
    _assert_safe_exception(record)
    assert "private-" not in caplog.text
