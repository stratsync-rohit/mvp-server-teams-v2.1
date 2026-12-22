"""Coverage for the database-backed V2 financial Teams card."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.api.dependencies import Container
from src.application import create_app
from src.exceptions import AppError
from src.renderers.teams_risk_card_renderer import TeamsRiskCardRenderer
from src.renderers.teams_risk_card_v2_renderer import TeamsRiskCardV2Renderer
from src.schemas.risk import CardV2Data, RiskCreateRequest
from src.services.card_v2_financial_calculator import CardV2FinancialCalculator
from src.services.notification_service import NotificationService
from src.services.teams_message_update_service import TeamsMessageUpdateService


def _risk() -> dict:
    return {
        "risk_id": "RSK-101", "title": "SKU DISCONTINUATION RISK", "severity": "high", "is_active": True,
        "reported_date": "2024-01-01T00:00:00Z", "reported_timezone": "UTC",
        "card_v2": {"brand": "BRAND_Z", "sku": "SKU_X", "stock": 3000, "pending": 1000,
                    "unit_cost": "13", "floor_price": "15", "sell_now_price": "12", "sell_later_price": "10",
                    "discontinuation_months": 3, "currency": "USD", "evidence": [
                        {"title": "Brand email", "description": "Discontinued in three months."},
                        {"title": "ERP", "description": "Inventory allocation record."},
                    ]},
    }


def test_financial_calculator_uses_decimal_and_all_six_required_scenarios():
    analysis = CardV2FinancialCalculator.calculate(CardV2Data.model_validate(_risk()["card_v2"]))

    assert analysis.free_stock == 2000
    assert analysis.stock_at_cost == Decimal("39000")
    assert analysis.floor_revenue == Decimal("45000")
    assert analysis.pending_revenue == Decimal("15000")
    assert [scenario.proceeds for scenario in analysis.scenarios] == [
        Decimal("0"), Decimal("15000"), Decimal("30000"), Decimal("36000"), Decimal("35000"), Decimal("39000"),
    ]
    assert analysis.scenarios[4].net_result == Decimal("-4000")
    assert analysis.scenarios[5].revenue_shortfall == Decimal("6000")


def test_card_v2_create_contract_validates_and_persists_decimal_safe_values():
    payload = RiskCreateRequest.model_validate({
        "title": "Discontinuation", "reported_date": "2024-01-01T00:00:00Z", "reported_timezone": "UTC",
        "card_v2": _risk()["card_v2"],
    })
    persisted = payload.as_document()
    assert persisted["card_v2"]["unit_cost"] == "13"

    invalid = _risk()["card_v2"].copy()
    invalid["pending"] = invalid["stock"] + 1
    with pytest.raises(ValueError, match="pending"):
        CardV2Data.model_validate(invalid)


def test_v2_renderer_has_compact_context_header_and_dynamic_evidence():
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    content = card["content"]
    containers = {item.get("id"): item for item in content["body"] if item.get("id")}
    header = content["body"][0]

    assert card["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert content["version"] == "1.4"
    assert content["msteams"] == {"width": "Full"}
    assert header["style"] == "attention"
    assert header["items"][0]["text"] == "SKU_X discontinuation: 3000 units exposed"
    assert [column["items"][0]["text"] for column in header["items"][1]["columns"]] == [
        "RISK ID", "SEVERITY", "DATA CONTEXT",
    ]
    assert [column["items"][0]["text"] for column in header["items"][2]["columns"]] == [
        "REPORTED DATE", "ELAPSED TIME",
    ]
    assert containers["discover"]["isVisible"] is True
    assert containers["quantify"]["isVisible"] is False
    assert containers["mitigate"]["isVisible"] is False
    assert containers["details"]["isVisible"] is False
    assert containers["evidence"]["isVisible"] is False
    footer = containers["discover"]["items"][-1]
    center_actions = footer["columns"][1]["items"][0]["actions"]
    assert [action["title"] for action in center_actions] == ["Details", "Evidence (2)"]
    assert center_actions[0]["targetElements"] == ["details"]
    assert center_actions[1]["targetElements"] == ["evidence"]
    navigation = footer["columns"][2]["items"][0]["actions"][0]["targetElements"]
    assert navigation == [
        {"elementId": "discover", "isVisible": False},
        {"elementId": "quantify", "isVisible": True},
        {"elementId": "mitigate", "isVisible": False},
    ]


def test_v2_tabs_keep_each_view_active_and_toggle_all_stage_visibility():
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    for active in ("discover", "quantify", "mitigate"):
        tabs = containers[active]["items"][0]["columns"]
        assert [tab["items"][0]["text"] for tab in tabs] == ["Discover", "Quantify", "Mitigate"]
        for tab, target in zip(tabs, ("discover", "quantify", "mitigate"), strict=True):
            assert tab["selectAction"]["type"] == "Action.ToggleVisibility"
            assert tab["selectAction"]["targetElements"] == [
                {"elementId": stage, "isVisible": stage == target}
                for stage in ("discover", "quantify", "mitigate")
            ]
            assert tab["items"][0]["color"] == ("Accent" if target == active else "Default")
            assert tab["items"][1]["text"] == ("━━━━" if target == active else " ")


def test_v2_quantify_and_mitigate_are_driven_by_decimal_database_values():
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}
    quantify = containers["quantify"]["items"]
    financial_values = [column["items"][1]["text"] for column in quantify[2]["columns"]]
    clearance_losses = [fact["value"] for fact in quantify[5]["facts"]]
    mitigate = containers["mitigate"]["items"][2]["text"]

    assert financial_values == ["$39,000.00 USD", "$45,000.00 USD"]
    assert "2,000 free units · cost basis $26,000.00 USD" == quantify[3]["items"][1]["text"]
    assert clearance_losses == ["$2,000.00 USD", "$6,000.00 USD"]
    assert "1,000-unit pending allocation" in mitigate
    assert "2,000 free units" in mitigate
    assert "$12.00 USD/unit" in mitigate
    assert "$10.00 USD/unit" in mitigate


def test_v2_footer_keeps_previous_left_and_next_right_for_all_stages():
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    discover_footer = containers["discover"]["items"][-1]
    quantify_footer = containers["quantify"]["items"][-1]
    mitigate_footer = containers["mitigate"]["items"][-1]
    assert discover_footer["columns"][0]["items"][0]["type"] == "TextBlock"
    assert discover_footer["columns"][2]["items"][0]["actions"][0]["title"] == "Quantify →"
    assert quantify_footer["columns"][0]["items"][0]["actions"][0]["title"] == "← Discover"
    assert quantify_footer["columns"][2]["items"][0]["actions"][0]["title"] == "Mitigate →"
    assert mitigate_footer["columns"][0]["items"][0]["actions"][0]["title"] == "← Quantify"
    assert mitigate_footer["columns"][2]["items"][0]["type"] == "TextBlock"


def test_v2_renderer_rejects_absent_or_invalid_data_without_v1_fallback():
    renderer = TeamsRiskCardV2Renderer()
    with pytest.raises(AppError, match="card_v2") as missing:
        renderer.render_notification({"risk_id": "RSK-1", "is_active": True})
    assert missing.value.code == "RISK_V2_DATA_REQUIRED"

    invalid = _risk()
    invalid["card_v2"]["pending"] = 3001
    with pytest.raises(AppError) as malformed:
        renderer.render_notification(invalid)
    assert malformed.value.code == "RISK_V2_DATA_INVALID"


class _Destination:
    is_active = True
    tenant_id = "tenant"
    team_id = "team"
    channel_id = "channel"
    conversation_reference = {"conversation": {"id": "channel"}}


class _DestinationService:
    async def get(self, destination_id): return _Destination()


class _Repository:
    def __init__(self): self.created = []
    async def create(self, value): self.created.append(value)
    async def mark_sent(self, *args): pass


class _Client:
    async def send_activity(self, reference, card): return {"id": "message"}


class _RiskService:
    async def get(self, risk_id): return _risk()


def test_v2_api_routes_and_persists_selected_version():
    repository = _Repository()
    app = create_app()
    app.state.container = Container(
        adapter=object(), bot=object(), risk_service=_RiskService(),
        risk_card_renderer=TeamsRiskCardRenderer(), risk_card_v2_renderer=TeamsRiskCardV2Renderer(),
        notification_service=NotificationService(repository, _DestinationService(), _Client()),
    )
    response = TestClient(app).post("/api/notifications/send", json={
        "destination_id": "tenant:team:channel", "risk_id": "RSK-101", "card_version": "v2",
    })
    assert response.status_code == 200
    assert repository.created[0]["card_version"] == "v2"
    assert repository.created[0]["card"]["content"]["version"] == "1.4"


def test_notification_version_is_optional_but_rejects_unsupported_values():
    repository = _Repository()
    app = create_app()
    app.state.container = Container(
        adapter=object(), bot=object(), risk_service=_RiskService(),
        risk_card_renderer=TeamsRiskCardRenderer(), risk_card_v2_renderer=TeamsRiskCardV2Renderer(),
        notification_service=NotificationService(repository, _DestinationService(), _Client()),
    )
    client = TestClient(app)
    v1 = client.post("/api/notifications/send", json={
        "destination_id": "tenant:team:channel", "risk_id": "RSK-101",
    })
    unsupported = client.post("/api/notifications/send", json={
        "destination_id": "tenant:team:channel", "risk_id": "RSK-101", "card_version": "v3",
    })
    assert v1.status_code == 200
    assert repository.created[0]["card_version"] == "v1"
    assert unsupported.status_code == 422


def test_v2_api_returns_actionable_error_when_data_is_missing():
    class NoV2RiskService:
        async def get(self, risk_id): return {"risk_id": risk_id, "is_active": True}

    app = create_app()
    app.state.container = Container(
        adapter=object(), bot=object(), risk_service=NoV2RiskService(),
        risk_card_renderer=TeamsRiskCardRenderer(), risk_card_v2_renderer=TeamsRiskCardV2Renderer(),
        notification_service=NotificationService(_Repository(), _DestinationService(), _Client()),
    )
    response = TestClient(app).post("/api/notifications/send", json={
        "destination_id": "tenant:team:channel", "risk_id": "RSK-101", "card_version": "v2",
    })
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "RISK_V2_DATA_REQUIRED"


def test_v2_hourly_refresh_uses_v2_renderer_and_same_message_reference():
    updates = []

    class Client:
        async def update_card(self, reference, card): updates.append((reference, card))

    reference = {"activity_id": "message", "tenant_id": "tenant"}
    service = TeamsMessageUpdateService(_RiskService(), TeamsRiskCardRenderer(), Client(), TeamsRiskCardV2Renderer())

    # The service does not alter message identity; its caller updates exactly this reference.
    import asyncio
    result = asyncio.run(service.update_notification({
        "risk_id": "RSK-101", "tenant_id": "tenant", "teams_message_id": "message",
        "message_reference": reference, "card_version": "v2",
    }))
    assert updates == [(reference, result)]
    assert result["content"]["version"] == "1.4"
