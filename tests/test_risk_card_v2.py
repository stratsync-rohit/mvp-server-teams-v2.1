"""Coverage for the database-backed V2 financial Teams card."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from botbuilder.schema import Activity, Attachment, ResourceResponse
from botframework.connector import ConnectorClient
from fastapi.testclient import TestClient
from msrest.authentication import Authentication

from src.api.dependencies import Container
from src.application import create_app
from src.clients.teams_conversation_client import TeamsConversationClient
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


def _check_teams_v2_content(content):
    """Strict 1.4 profile for every element/action this renderer emits.

    Based on https://learn.microsoft.com/adaptive-cards/schema-explorer/ .
    An allowlist also rejects host extensions that a permissive schema may
    ignore. Traverse hidden content and action/fallback objects as well.
    """
    assert content["type"] == "AdaptiveCard"
    assert content["version"] == "1.4"
    assert tuple(map(int, content["version"].split("."))) <= (1, 6)
    common = {"type", "id", "spacing", "separator", "isVisible", "fallback"}
    properties = {
        "AdaptiveCard": {"type", "$schema", "version", "msteams", "body"},
        "Container": common | {"style", "bleed", "items", "selectAction"},
        "ColumnSet": common | {"style", "columns", "horizontalAlignment", "selectAction"},
        "Column": common | {"width", "items", "selectAction"},
        "TextBlock": common | {"text", "weight", "size", "wrap", "color", "isSubtle",
                               "horizontalAlignment", "maxLines"},
        "ActionSet": common | {"horizontalAlignment", "actions"},
        "Action.ToggleVisibility": {"type", "title", "targetElements"},
    }
    ids, targets = set(), set()

    def check(node, path="content"):
        assert isinstance(node, dict), path
        kind = node.get("type")
        assert kind in properties, f"{path}: missing/unsupported type {kind!r}"
        assert not (set(node) - properties[kind]), f"{path}: unsupported properties {set(node) - properties[kind]}"
        if "id" in node:
            assert isinstance(node["id"], str) and node["id"] not in ids, path
            ids.add(node["id"])
        if kind == "TextBlock":
            assert isinstance(node.get("text"), str), path
        for key in ("isVisible", "separator", "wrap", "isSubtle", "bleed"):
            if key in node:
                assert isinstance(node[key], bool), path
        for key, values in {
            "spacing": {"None", "Small", "Default", "Medium", "Large", "ExtraLarge", "Padding"},
            "weight": {"Default", "Lighter", "Bolder"},
            "size": {"Default", "Small", "Medium", "Large", "ExtraLarge"},
            "color": {"Default", "Dark", "Light", "Accent", "Good", "Warning", "Attention"},
            "horizontalAlignment": {"Left", "Center", "Right"},
            "style": {"default", "emphasis", "good", "attention", "warning", "accent"},
        }.items():
            if key in node:
                assert node[key] in values, f"{path}.{key}"
        if kind == "Action.ToggleVisibility":
            assert isinstance(node.get("title"), str), path
            assert isinstance(node.get("targetElements"), list) and node["targetElements"], path
            for target in node["targetElements"]:
                if isinstance(target, str):
                    targets.add(target)
                else:
                    # TargetElement is a descriptor, not an element: no type required.
                    assert set(target) <= {"elementId", "isVisible"}, path
                    assert isinstance(target.get("elementId"), str), path
                    if "isVisible" in target:
                        assert isinstance(target["isVisible"], bool), path
                    targets.add(target["elementId"])
        for key in ("body", "items", "columns", "actions"):
            for index, child in enumerate(node.get(key, [])):
                if key == "columns":
                    assert child.get("type") == "Column", path
                elif key == "actions":
                    assert child.get("type", "").startswith("Action."), path
                check(child, f"{path}.{key}[{index}]")
        for key in ("selectAction", "fallback"):
            if key in node:
                check(node[key], f"{path}.{key}")

    check(content)
    assert targets <= ids, f"unknown toggle targets: {targets - ids}"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["proactive", "in_context", "update"])
@pytest.mark.parametrize("sample", ["small", "six_documents", "compacted"])
async def test_v2_outbound_activity_serializes_message_and_typed_card_elements(delivery, sample):
    sent = []

    class TurnContext:
        async def send_activity(self, activity):
            sent.append(activity)
            return ResourceResponse(id="message-1")

        async def update_activity(self, activity):
            return await self.send_activity(activity)

    context = TurnContext()

    class Adapter:
        async def continue_conversation(self, reference, callback, bot_id):
            await callback(context)

    client = TeamsConversationClient(Adapter())
    reference = {"conversation": {"id": "conversation-1"}}
    risk = _risk() if sample in {"small", "compacted"} else json.loads(
        (Path(__file__).resolve().parents[1] / "risk-v2-test.json").read_text()
    )
    renderer = TeamsRiskCardV2Renderer()
    card = renderer.render_notification(risk)
    if sample == "compacted":
        renderer._MAX_CARD_BYTES = len(json.dumps(card, separators=(",", ":")).encode("utf-8")) - 1
        card = renderer.render_notification(risk)
        assert len(json.dumps(card, separators=(",", ":")).encode("utf-8")) <= renderer._MAX_CARD_BYTES
    assert len(json.dumps(card, separators=(",", ":")).encode("utf-8")) <= 28_000
    if delivery == "proactive":
        response = await client.send_activity(reference, card)
    elif delivery == "in_context":
        response = await client.send_card_in_context(context, card)
    else:
        response = await client.update_card({
            "conversation_reference": reference,
            "conversation_id": "conversation-1", "activity_id": "message-1",
        }, card)

    assert response.id == "message-1"
    assert len(sent) == 1
    assert isinstance(sent[0], Activity)
    assert isinstance(sent[0].attachments[0], Attachment)
    # Exercise the connector's wire serializer, not just an attribute-only double.
    payload = ConnectorClient(Authentication())._serialize.body(sent[0], "Activity")
    assert payload["type"] == "message"
    assert payload["attachments"] == [card]
    content = payload["attachments"][0]["content"]
    assert content["type"] == "AdaptiveCard"
    assert payload["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"

    # Hidden panels are parsed too; validate the entire card, including Details.
    _check_teams_v2_content(json.loads(json.dumps(content)))


@pytest.mark.parametrize("defect", ["type", "Badge", "showBorder", "roundedCorners", "unknown_target", "version"])
def test_v2_profile_rejects_invalid_hidden_elements_and_actions(defect):
    content = TeamsRiskCardV2Renderer().render_notification(_risk())["content"]
    hidden = content["body"][3]
    if defect == "type":
        hidden["items"][0]["columns"][0].pop("type")
    elif defect == "Badge":
        hidden["items"].append({"type": "Badge", "text": "Proposed"})
    elif defect in {"showBorder", "roundedCorners"}:
        hidden[defect] = True
    elif defect == "unknown_target":
        hidden["items"][0]["columns"][0]["selectAction"]["targetElements"].append("missing")
    else:
        content["version"] = "1.7"
    with pytest.raises(AssertionError):
        _check_teams_v2_content(content)


def test_v2_card_size_limit_still_rejects_oversized_content_after_compaction():
    risk = _risk()
    risk["card_v2"]["evidence"] = [
        {"title": f"Document {index}", "description": "x" * 600}
        for index in range(24)
    ]
    with pytest.raises(AppError) as error:
        TeamsRiskCardV2Renderer().render_notification(risk)
    assert error.value.code == "RISK_V2_CARD_TOO_LARGE"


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
    assert [scenario.loss_at_cost_on_affected_units for scenario in analysis.scenarios] == [
        Decimal("39000"), Decimal("26000"), Decimal("9000"), Decimal("3000"), Decimal("6000"), Decimal("2000"),
    ]
    assert [scenario.net_loss for scenario in analysis.scenarios] == [
        Decimal("39000"), Decimal("24000"), Decimal("9000"), Decimal("3000"), Decimal("4000"), Decimal("0"),
    ]
    assert [scenario.inventory_exposure_at_cost for scenario in analysis.scenarios] == [
        Decimal("39000"), Decimal("26000"), Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"),
    ]


@pytest.mark.parametrize("stock, pending, floor, affected_losses, net_losses, exposure", [
    (0, 0, "15", [0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0]),
    (10, 10, "15", [130, 0, 30, 10, 0, 0], [130, -20, 30, 10, -20, -20], [130, 0, 0, 0, 0, 0]),
    (10, 0, "15", [130, 130, 30, 10, 30, 10], [130, 130, 30, 10, 30, 10], [130, 130, 0, 0, 0, 0]),
    (10, 4, "11", [130, 78, 30, 10, 18, 6], [130, 86, 30, 10, 26, 14], [130, 78, 0, 0, 0, 0]),
])
def test_details_metrics_handle_empty_stock_allocations_and_pending_order_loss(
    stock, pending, floor, affected_losses, net_losses, exposure,
):
    inputs = _risk()["card_v2"]
    inputs.update({"stock": stock, "pending": pending, "floor_price": floor})
    analysis = CardV2FinancialCalculator.calculate(CardV2Data.model_validate(inputs))

    assert [scenario.loss_at_cost_on_affected_units for scenario in analysis.scenarios] == list(map(Decimal, affected_losses))
    assert [scenario.net_loss for scenario in analysis.scenarios] == list(map(Decimal, net_losses))
    assert [scenario.inventory_exposure_at_cost for scenario in analysis.scenarios] == list(map(Decimal, exposure))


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


def test_v2_renderer_shows_title_without_risk_metadata_and_keeps_dynamic_evidence():
    risk = _risk()
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    content = card["content"]
    containers = {item.get("id"): item for item in content["body"] if item.get("id")}

    assert card["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert content["version"] == "1.4"
    assert content["msteams"] == {"width": "Full"}
    title = content["body"][0]
    assert title["type"] == "TextBlock"
    assert title["text"] == "SKU_X discontinuation: 3,000 units exposed"
    assert title["weight"] == "Bolder"
    assert [item["id"] for item in content["body"][1:]] == [
        "discover", "quantify", "mitigate", "details", "evidence",
    ]
    displayed_content = str(content["body"])
    for metadata_text in (
        "RISK ID", "SEVERITY", "DATA CONTEXT", "REPORTED DATE", "ELAPSED TIME",
        "RSK-101", "HIGH", "BRAND_Z · 3 mo.", "2024-01-01",
    ):
        assert metadata_text not in displayed_content
    assert risk == _risk()
    discover_content = containers["discover"]["items"][1:-1]
    assert [item["text"] for item in discover_content] == [
        "• The brand will discontinue SKU_X in 3 months.",
        "• Stock: 3000 units. 1000 are allocated to a pending customer order; 2000 are unallocated.",
    ]
    assert all(item["type"] == "TextBlock" for item in discover_content)
    assert "Inventory snapshot" not in str(containers["discover"])
    assert containers["discover"]["isVisible"] is True
    assert containers["quantify"]["isVisible"] is False
    assert containers["mitigate"]["isVisible"] is False
    assert containers["details"]["isVisible"] is False
    assert containers["evidence"]["isVisible"] is False
    footer = containers["discover"]["items"][-1]
    center_actions = [
        column["items"][0]["actions"][0]
        for column in footer["columns"][1]["items"][0]["columns"]
    ]
    assert [action["title"] for action in center_actions] == ["Details", "Evidence (2)"]
    assert center_actions[0]["targetElements"] == ["details", {"elementId": "evidence", "isVisible": False}]
    assert center_actions[1]["targetElements"] == [
        "evidence", {"elementId": "details", "isVisible": False},
        {"elementId": "evidence-record-1", "isVisible": True},
        {"elementId": "evidence-record-2", "isVisible": True},
    ]
    navigation = footer["columns"][2]["items"][0]["actions"][0]["targetElements"]
    assert navigation == [
        {"elementId": "discover", "isVisible": False},
        {"elementId": "quantify", "isVisible": True},
        {"elementId": "mitigate", "isVisible": False},
    ]
    assert "actions" not in content
    # Include hidden Details/Evidence content, which is revealed by client-side toggles.
    assert "Ask AI" not in str(content)
    assert "ask_ai" not in str(content)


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
    mitigate = containers["mitigate"]["items"][1:-1]

    assert [item["text"] for item in quantify[1:-1]] == [
        "Worst case: the pending order is cancelled and no stock is sold",
        "• Loss at cost: $39,000",
        "• Revenue at risk: $45,000",
        "If the pending order holds",
        "• Unallocated stock at risk: 2,000 units, $26,000 at cost",
        "• Sell now at $12: $2,000 loss at cost",
        "• Sell later at $10: $6,000 loss at cost",
    ]
    assert [item["text"] for item in mitigate[:3]] == [
        "Mitigate", "Category manager", "Clear the stock before demand falls",
    ]
    assert [mitigate[index]["columns"][0]["items"][0]["text"] for index in (3, 4)] + [mitigate[5]["text"]] == [
        "1. Confirm the pending 1,000 unit order with the customer.",
        "2. Offer the 2,000 unallocated units to the customer who enquired and to recent buyers of SKU_X.",
        "3. If the order is cancelled, find buyers for all 3,000 units.",
    ]


@pytest.mark.parametrize("location", ["mitigate", "details"])
def test_v2_mitigation_layout_emphasizes_first_two_actions_with_proposed_labels(location):
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}
    items = containers[location]["items"][1:-1] if location == "mitigate" else containers[location]["items"][7:]

    assert len(items) == 6
    assert [item["text"] for item in items[:3]] == [
        "Mitigate", "Category manager", "Clear the stock before demand falls",
    ]
    assert items[0]["size"] == "Medium"
    assert items[0]["weight"] == "Bolder"
    assert items[1]["size"] == "Small"
    assert items[1]["isSubtle"] is True
    assert items[2]["weight"] == "Bolder"
    for number, box in enumerate(items[3:5], 1):
        assert box["type"] == "ColumnSet"
        assert box["style"] == "emphasis"
        assert not {"showBorder", "roundedCorners"}.intersection(box)
        assert box["spacing"] == "Small"
        text_column, status_column = box["columns"]
        assert text_column["width"] == "stretch"
        assert status_column["width"] == "auto"
        text = text_column["items"][0]
        assert text["wrap"] is True
        assert "maxLines" not in text
        assert text["text"].startswith(f"{number}. ")
        pill = status_column["items"][0]
        assert pill["type"] == "TextBlock"
        assert pill["text"] == "Proposed"
        assert pill["color"] == "Accent"
        assert "selectAction" not in pill
    assert items[5]["type"] == "TextBlock"
    assert items[5]["text"] == "3. If the order is cancelled, find buyers for all 3,000 units."
    assert items[5]["wrap"] is True
    assert not {"showBorder", "roundedCorners", "columns", "items"}.intersection(items[5])


def test_v2_details_omit_dollar_signs_without_reformatting_quantify_or_source_evidence():
    risk = _risk()
    risk["card_v2"]["evidence"][1]["description"] = "Stock at cost: $39,000.00 USD; unit cost: $13.00 USD."
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    assert " USD" not in json.dumps(containers["quantify"])
    assert " USD" not in json.dumps(containers["details"])
    details = containers["details"]["items"]
    assert "$" not in json.dumps(details[3])
    assert "$" not in json.dumps(details[5]["items"][1:])
    assert containers["quantify"]["items"][2]["text"] == "• Loss at cost: $39,000"
    stored_description = containers["evidence"]["items"][3]["items"][1]["items"][0]["text"]
    assert stored_description == "Stock at cost: $39,000.00 USD; unit cost: $13.00 USD."
    assert risk["card_v2"]["currency"] == "USD"


def test_v2_whole_dollar_display_rounds_results_without_rounding_financial_inputs():
    risk = _risk()
    risk["card_v2"].update({
        "stock": 17, "pending": 5, "unit_cost": "3.25", "floor_price": "4.75",
        "sell_now_price": "2.10", "sell_later_price": "1.05",
    })
    original = json.dumps(risk, sort_keys=True)
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    assert [item["text"] for item in containers["quantify"]["items"][1:-1]] == [
        "Worst case: the pending order is cancelled and no stock is sold",
        "• Loss at cost: $55",
        "• Revenue at risk: $81",
        "If the pending order holds",
        "• Unallocated stock at risk: 12 units, $39 at cost",
        "• Sell now at $2: $14 loss at cost",
        "• Sell later at $1: $26 loss at cost",
    ]
    details = containers["details"]["items"]
    assert [row["columns"][1]["items"][0]["text"] for row in details[3]["items"]] == [
        "17", "5", "3", "5", "2", "1", "3", "12", "55",
    ]
    assert [
        [column["items"][0]["text"] for column in row["columns"][1:]]
        for row in details[5]["items"][1:]
    ] == [
        ["81", "55", "55", "55", "0"],
        ["57", "39", "32", "39", "24"],
        ["63", "37", "37", "0", "18"],
        ["45", "20", "20", "0", "36"],
        ["44", "26", "19", "0", "36"],
        ["32", "14", "6", "0", "49"],
    ]
    assert json.dumps(risk, sort_keys=True) == original
    analysis = CardV2FinancialCalculator.calculate(CardV2Data.model_validate(risk["card_v2"]))
    assert analysis.stock_at_cost == Decimal("55.25")
    assert analysis.pending_revenue == Decimal("23.75")
    assert analysis.scenarios[5].proceeds == Decimal("48.95")
    assert analysis.scenarios[5].net_loss == Decimal("6.30")


def test_v2_content_uses_different_stored_inputs_and_fractional_prices():
    risk = _risk()
    risk["card_v2"].update({
        "brand": "Other brand", "sku": "OTHER-SKU", "stock": 17, "pending": 5,
        "unit_cost": "3.25", "floor_price": "4.75", "sell_now_price": "2.10",
        "sell_later_price": "1.05", "discontinuation_months": 5, "currency": "EUR",
    })
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    assert card["content"]["body"][0]["text"] == "OTHER-SKU discontinuation: 17 units exposed"
    assert [item["text"] for item in containers["discover"]["items"][1:-1]] == [
        "• The brand will discontinue OTHER-SKU in 5 months.",
        "• Stock: 17 units. 5 are allocated to a pending customer order; 12 are unallocated.",
    ]
    quantify = containers["quantify"]["items"]
    assert [item["text"] for item in quantify[1:-1]] == [
        "Worst case: the pending order is cancelled and no stock is sold",
        "• Loss at cost: €55.25 EUR",
        "• Revenue at risk: €80.75 EUR",
        "If the pending order holds",
        "• Unallocated stock at risk: 12 units, €39.00 EUR at cost",
        "• Sell now at €2.10 EUR: €13.80 EUR loss at cost",
        "• Sell later at €1.05 EUR: €26.40 EUR loss at cost",
    ]
    mitigate = containers["mitigate"]["items"][1:-1]
    assert [mitigate[index]["columns"][0]["items"][0]["text"] for index in (3, 4)] + [mitigate[5]["text"]] == [
        "1. Confirm the pending 5 unit order with the customer.",
        "2. Offer the 12 unallocated units to the customer who enquired and to recent buyers of OTHER-SKU.",
        "3. If the order is cancelled, find buyers for all 17 units.",
    ]
    details = {
        row["columns"][0]["items"][0]["text"]: row["columns"][1]["items"][0]["text"]
        for row in containers["details"]["items"][3]["items"]
    }
    assert details["Unit cost"] == "€3.25 EUR"
    assert details["Floor selling price"] == "€4.75 EUR"
    assert details["Clearing price now"] == "€2.10 EUR"
    assert details["Customer enquiry price, later"] == "€1.05 EUR"
    assert details["Units with no customer"] == "12"
    rows = containers["details"]["items"][5]["items"][1:]
    assert [[column["items"][0]["text"] for column in row["columns"][1:]] for row in rows] == [
        ["€80.75 EUR", "€55.25 EUR", "€55.25 EUR", "€55.25 EUR", "€0.00 EUR"],
        ["€57.00 EUR", "€39.00 EUR", "€31.50 EUR", "€39.00 EUR", "€23.75 EUR"],
        ["€62.90 EUR", "€37.40 EUR", "€37.40 EUR", "€0.00 EUR", "€17.85 EUR"],
        ["€45.05 EUR", "€19.55 EUR", "€19.55 EUR", "€0.00 EUR", "€35.70 EUR"],
        ["€44.40 EUR", "€26.40 EUR", "€18.90 EUR", "€0.00 EUR", "€36.35 EUR"],
        ["€31.80 EUR", "€13.80 EUR", "€6.30 EUR", "€0.00 EUR", "€48.95 EUR"],
    ]
    assert containers["details"]["items"][7:] == containers["mitigate"]["items"][1:-1]


def test_v2_details_include_inputs_and_all_six_calculated_scenarios():
    card = TeamsRiskCardV2Renderer().render_notification(_risk())
    details = next(item for item in card["content"]["body"] if item.get("id") == "details")
    items = details["items"]

    assert details["isVisible"] is False
    assert [item.get("text") for item in items] == [
        "Use case 2: where the numbers come from",
        "Revenue lost at the floor price; losses and capital at cost.",
        "1. Inputs", None, "2. Exposure by scenario", None,
        "Pending order profit = 1,000 units x ($15 floor less $13 cost). "
        "Sales proceeds become cash only when customers pay. Placeholders: all inputs, especially the $13 unit cost.",
        "Mitigate", "Category manager", "Clear the stock before demand falls",
        None, None, "3. If the order is cancelled, find buyers for all 3,000 units.",
    ]
    table = items[3]
    assert table["type"] == "Container"
    assert table["style"] == "default"
    assert not {"showBorder", "roundedCorners"}.intersection(table)
    input_rows = table["items"]
    assert len(input_rows) == 9
    assert [tuple(column["items"][0]["text"] for column in row["columns"]) for row in input_rows] == [
        ("Units in stock", "3,000"), ("Units on pending customer order", "1,000"),
        ("Unit cost", "13"), ("Floor selling price", "15"),
        ("Clearing price now", "12"), ("Customer enquiry price, later", "10"),
        ("Months to discontinuation", "3"), ("Units with no customer", "2,000"), ("Stock at cost", "39,000"),
    ]
    for index, row in enumerate(input_rows):
        assert row["type"] == "ColumnSet"
        assert row["spacing"] == "Small"
        assert row["separator"] is (index > 0)
        label_column, value_column = row["columns"]
        assert label_column["width"] == "stretch"
        assert value_column["width"] == "auto"
        label, value = label_column["items"][0], value_column["items"][0]
        assert label["wrap"] is True
        assert "maxLines" not in label
        assert value["horizontalAlignment"] == "Right"
        assert label["size"] == value["size"] == "Small"
    rows = items[5]["items"]
    assert len(rows) == 7
    assert [column["items"][0]["text"] for column in rows[0]["columns"]] == [
        "Scenario", "Revenue lost ($)", "Loss at cost on affected units ($)", "Net loss including pending-order profit ($)",
        "Inventory exposure at cost ($)", "Potential sales proceeds ($)",
    ]
    assumptions = [
        "Pending order is cancelled; no inventory is sold (zero recovery model).",
        "Pending order holds at the floor price; remaining inventory is unsold.",
        "Pending order is cancelled; all inventory sells later.",
        "Pending order is cancelled; all inventory sells now.",
        "Pending order holds at the floor price; free inventory sells later.",
        "Pending order holds at the floor price; free inventory sells now.",
    ]
    expected_values = [
        ["45,000", "39,000", "39,000", "39,000", "0"],
        ["30,000", "26,000", "24,000", "26,000", "15,000"],
        ["15,000", "9,000", "9,000", "0", "30,000"],
        ["9,000", "3,000", "3,000", "0", "36,000"],
        ["10,000", "6,000", "4,000", "0", "35,000"],
        ["6,000", "2,000", "0", "0", "39,000"],
    ]
    for number, (row, values) in enumerate(zip(rows[1:], expected_values, strict=True), 1):
        assert row["type"] == "ColumnSet"
        assert [column["items"][0]["text"] for column in row["columns"]] == [
            f"{number}. {assumptions[number - 1]}", *values,
        ]


def test_v2_quantify_keeps_signed_losses_and_details_distinguish_financial_results():
    risk = _risk()
    risk["card_v2"].update({"sell_now_price": "20", "sell_later_price": "13"})
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}
    quantify = containers["quantify"]["items"]

    assert [item["text"] for item in quantify[6:8]] == [
        "• Sell now at $20: $-14,000 loss at cost",
        "• Sell later at $13: $0 loss at cost",
    ]
    rows = containers["details"]["items"][5]["items"]
    assert [column["items"][0]["text"] for column in rows[3]["columns"][1:]] == [
        "6,000", "0", "0", "0", "39,000",
    ]
    assert [column["items"][0]["text"] for column in rows[4]["columns"][1:]] == [
        "-15,000", "-21,000", "-21,000", "0", "60,000",
    ]
    assert [column["items"][0]["text"] for column in rows[6]["columns"][1:]] == [
        "-10,000", "-14,000", "-16,000", "0", "55,000",
    ]


@pytest.mark.parametrize("count", [0, 1, 3, 7])
def test_v2_evidence_displays_only_stored_records_and_the_actual_count(count):
    risk = _risk()
    records = [{"title": f"Stored source {i}", "description": f"Stored finding {i}"} for i in range(count)]
    risk["card_v2"]["evidence"] = records
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}

    for stage in ("discover", "quantify", "mitigate"):
        center = containers[stage]["items"][-1]["columns"][1]
        assert center["width"] == "auto"
        assert len(center["items"]) == 1
        row = center["items"][0]
        assert row["type"] == "ColumnSet"
        assert row["horizontalAlignment"] == "Center"
        assert len(row["columns"]) == 2
        actions = []
        for column in row["columns"]:
            assert column["width"] == "auto"
            assert len(column["items"]) == 1
            action_set = column["items"][0]
            assert action_set["type"] == "ActionSet"
            assert len(action_set["actions"]) == 1
            actions.extend(action_set["actions"])
        assert actions == [
            {"type": "Action.ToggleVisibility", "title": "Details", "targetElements": [
                "details", {"elementId": "evidence", "isVisible": False},
            ]},
            {"type": "Action.ToggleVisibility", "title": f"Evidence ({count})", "targetElements": [
                "evidence", {"elementId": "details", "isVisible": False},
                *[{"elementId": f"evidence-record-{index}", "isVisible": True} for index in range(1, count + 1)],
            ]},
        ]
    evidence = containers["evidence"]["items"]
    assert evidence[0]["text"] == "Source Evidence"
    assert evidence[1]["text"] == f"Product discontinuation · {count} of {count} documents available"
    assert "Synthetic sample data" not in str(evidence)
    if count:
        assert [(item["items"][0]["items"][0]["text"], item["items"][1]["items"][0]["text"]) for item in evidence[2:]] == [
            (record["title"], record["description"]) for record in records
        ]
        assert [item["items"][0]["items"][1]["text"] for item in evidence[2:]] == [
            record["description"] for record in records
        ]
    else:
        assert len(evidence) == 3
        assert evidence[2]["text"] == "No evidence records are stored for this risk."


def test_v2_demo_has_six_expandable_source_documents_and_a_synthetic_label():
    risk = json.loads((Path(__file__).resolve().parents[1] / "risk-v2-test.json").read_text())
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}
    panel = containers["evidence"]

    assert panel["isVisible"] is False
    assert [item["text"] for item in panel["items"][:3]] == [
        "Source Evidence", "Product discontinuation · 6 of 6 documents available", "Synthetic sample data",
    ]
    expected = [
        ("EMAIL · BRAND EMAIL", "BRAND_Z: discontinuation notice for SKU_X", (
            "From: partners@brand-z.example\nTo: category@distributor.example\nDate: Jan 12, 09:20\n"
            "Subject: Notice: SKU_X to be discontinued\n\nBody:\nDear partner,\n\n"
            "As part of a range review, SKU_X will be discontinued in 3 months. "
            "Marketing support ends on Apr 12 and no further production is planned.\n\n"
            "Please plan your remaining stock accordingly.\n\nRegards,\nBRAND_Z partner team"
        )),
        ("INVENTORY · ERP · STOCK", "Stock record SKU_X", (
            "On hand: 3,000 units\nUnit cost: $13.00\nStock at cost: $39,000\n"
            "Allocated to SO-20917 (pending): 1,000 units\nUnallocated: 2,000 units ($26,000 at cost)"
        )),
        ("SALES ORDER · CRM · ORDERS", "Pending sales order SO-20917", (
            "Customer: CUSTOMER_K\nQuantity: 1,000 units of SKU_X\nUnit price: $15.00\n"
            "Order value: $15,000\nProfit at $13 cost: $2,000\nStatus: Pending customer confirmation"
        )),
        ("EMAIL · CUSTOMER EMAIL", "CUSTOMER_M: enquiry about SKU_X", (
            "From: purchasing@customer-m.example\nTo: sales@distributor.example\nDate: Jan 12, 09:35\n"
            "Subject: SKU_X end of line stock\n\nBody:\nHi,\n\n"
            "We heard SKU_X may be ending. If you still have stock in a couple of months "
            "we could take a quantity at around $10 per unit.\n\nLet us know.\n\nCUSTOMER_M purchasing\n\n"
            "This is an enquiry, not a committed order. A $12 sell-now price is hypothetical in this simulation."
        )),
        ("POLICY · PRICE POLICY", "Floor price policy, SKU_X", (
            "Floor price: $15.00 per unit\nBelow floor: Requires a price exception approved by Finance\n"
            "Full stock at floor: $45,000 potential sales. Not booked revenue; only $15,000 has an identified order."
        )),
        ("PURCHASE ORDERS · ERP · PURCHASING", "Open purchase orders for SKU_X", (
            "Open purchase orders: To be reviewed by the Buyer\nQuantities: Unknown\n"
            "Exposure: Not calculated. No figure is shown until the review is complete."
        )),
    ]
    records = panel["items"][3:]
    assert len(records) == len(risk["card_v2"]["evidence"]) == 6
    for index, (record, (label, title, description)) in enumerate(zip(records, expected, strict=True), 1):
        assert record["type"] == "Container"
        assert record["style"] == "emphasis"
        assert record["spacing"] == "Medium"
        assert record["separator"] is True
        assert record.get("bleed", False) is False
        header, expanded = record["items"]
        assert [item["text"] for item in header["items"][:2]] == [label, title]
        assert len(header["items"]) == 3
        summary = header["items"][2]
        assert summary["text"] in description
        assert summary["wrap"] is True
        assert summary["maxLines"] == 2
        assert summary["isSubtle"] is True
        assert "id" not in header
        assert header["selectAction"] == {
            "type": "Action.ToggleVisibility", "title": title, "targetElements": [f"evidence-record-{index}"],
        }
        assert expanded["id"] == f"evidence-record-{index}"
        assert expanded["isVisible"] is False
        assert expanded["separator"] is True
        assert expanded["items"][0]["text"] == description
    assert records[0]["items"][0]["items"][2]["text"].startswith("As part of a range review,")
    assert records[3]["items"][0]["items"][2]["text"].startswith("We heard SKU_X may be ending.")
    for stage in ("discover", "quantify", "mitigate"):
        buttons = containers[stage]["items"][-1]["columns"][1]["items"][0]["columns"]
        assert buttons[1]["items"][0]["actions"][0]["title"] == "Evidence (6)"

    persisted = RiskCreateRequest.model_validate({
        "title": risk["title"], "reported_date": "2024-01-01T00:00:00Z", "reported_timezone": "UTC",
        "synthetic_sample_data": risk["synthetic_sample_data"], "card_v2": risk["card_v2"],
    }).as_document()
    assert persisted["synthetic_sample_data"] is True
    assert persisted["card_v2"]["evidence"] == risk["card_v2"]["evidence"]


def test_v2_demo_document_figures_match_the_decimal_risk_inputs():
    risk = json.loads((Path(__file__).resolve().parents[1] / "risk-v2-test.json").read_text())
    data = CardV2Data.model_validate(risk["card_v2"])
    analysis = CardV2FinancialCalculator.calculate(data)
    brand, inventory, order, enquiry, policy, purchases = [item.description for item in data.evidence]
    pending_profit = Decimal(data.pending) * (data.floor_price - data.unit_cost)

    assert f"{data.sku} will be discontinued in {data.discontinuation_months} months" in brand
    assert f"On hand: {data.stock:,} units" in inventory
    assert f"Unit cost: ${data.unit_cost:,.2f}" in inventory
    assert f"Stock at cost: ${analysis.stock_at_cost:,.0f}" in inventory
    assert f"Allocated to SO-20917 (pending): {data.pending:,} units" in inventory
    assert (
        f"Unallocated: {analysis.free_stock:,} units (${analysis.scenarios[1].inventory_exposure_at_cost:,.0f} at cost)"
    ) in inventory
    assert f"Quantity: {data.pending:,} units of {data.sku}" in order
    assert f"Unit price: ${data.floor_price:,.2f}" in order
    assert f"Order value: ${analysis.pending_revenue:,.0f}" in order
    assert f"Profit at ${data.unit_cost:,.0f} cost: ${pending_profit:,.0f}" in order
    assert f"around ${data.sell_later_price:,.0f} per unit" in enquiry
    assert f"A ${data.sell_now_price:,.0f} sell-now price is hypothetical" in enquiry
    assert f"Floor price: ${data.floor_price:,.2f} per unit" in policy
    assert f"Full stock at floor: ${analysis.floor_revenue:,.0f} potential sales." in policy
    assert f"Not booked revenue; only ${analysis.pending_revenue:,.0f} has an identified order." in policy
    assert purchases.partition("\n")[2] == (
        "Open purchase orders: To be reviewed by the Buyer\nQuantities: Unknown\n"
        "Exposure: Not calculated. No figure is shown until the review is complete."
    )


def test_v2_evidence_is_fully_hidden_on_load_and_only_revealed_by_its_local_toggle():
    risk = json.loads((Path(__file__).resolve().parents[1] / "risk-v2-test.json").read_text())
    renderer = TeamsRiskCardV2Renderer()
    card = renderer.render_notification(risk)

    def elements(node, *, visible_only=False):
        if visible_only and node.get("isVisible") is False:
            return
        yield node
        for key in ("body", "items", "columns"):
            for child in node.get(key, []):
                yield from elements(child, visible_only=visible_only)

    nodes = {node["id"]: node for node in elements(card["content"]) if "id" in node}
    panel = nodes["evidence"]
    records = panel["items"][3:]
    assert len(records) == 6
    assert panel["isVisible"] is False
    assert nodes["details"]["isVisible"] is False
    assert list(elements(panel, visible_only=True)) == []
    assert "Source Evidence" not in [node.get("text") for node in elements(card["content"], visible_only=True)]

    columns = nodes["discover"]["items"][-1]["columns"][1]["items"][0]["columns"]
    details_action, evidence_action = [column["items"][0]["actions"][0] for column in columns]

    def click(action):
        assert action["type"] == "Action.ToggleVisibility"
        for target in action["targetElements"]:
            if isinstance(target, str):
                nodes[target]["isVisible"] = not nodes[target].get("isVisible", True)
            else:
                nodes[target["elementId"]]["isVisible"] = target["isVisible"]

    for details_open in (False, True):
        if details_open:
            click(details_action)
            assert nodes["details"]["isVisible"] is True
        click(evidence_action)
        visible = list(elements(card["content"], visible_only=True))
        assert panel in visible
        assert all(record in visible and record["items"][1] in visible for record in records)
        assert "Source Evidence" in [node.get("text") for node in visible]
        assert "Product discontinuation · 6 of 6 documents available" in [node.get("text") for node in visible]
        assert nodes["details"]["isVisible"] is False
        click(evidence_action)
        assert list(elements(panel, visible_only=True)) == []

    # Client-side visibility changes must never become the next card's default.
    click(evidence_action)
    fresh_card = renderer.render_notification(risk)
    fresh_panel = next(node for node in fresh_card["content"]["body"] if node.get("id") == "evidence")
    assert fresh_panel["isVisible"] is False
    assert list(elements(fresh_panel, visible_only=True)) == []


@pytest.mark.parametrize("stage", ["discover", "quantify", "mitigate"])
def test_v2_evidence_reveals_all_six_records_locally_and_remains_exclusive_with_details(stage):
    risk = json.loads((Path(__file__).resolve().parents[1] / "risk-v2-test.json").read_text())
    card = TeamsRiskCardV2Renderer().render_notification(risk)
    containers = {item.get("id"): item for item in card["content"]["body"] if item.get("id")}
    columns = containers[stage]["items"][-1]["columns"][1]["items"][0]["columns"]
    actions = [column["items"][0]["actions"][0] for column in columns]
    visibility = {panel: containers[panel]["isVisible"] for panel in ("details", "evidence")}
    records = containers["evidence"]["items"][3:]
    record_bodies = [record["items"][1] for record in records]
    assert len(record_bodies) == 6
    visibility.update({body["id"]: body["isVisible"] for body in record_bodies})
    for action in actions:
        assert action["type"] == "Action.ToggleVisibility"
        assert not {"data", "verb", "url", "card"}.intersection(action)
    assert actions[1]["title"] == "Evidence (6)"
    for action_index, expected in [
        (1, (False, True)), (1, (False, False)),
        (0, (True, False)), (1, (False, True)), (1, (False, False)),
        (0, (True, False)), (0, (False, False)), (1, (False, True)), (0, (True, False)),
    ]:
        for target in actions[action_index]["targetElements"]:
            if isinstance(target, str):
                visibility[target] = not visibility[target]
            else:
                visibility[target["elementId"]] = target["isVisible"]
        assert (visibility["details"], visibility["evidence"]) == expected
        if visibility["evidence"]:
            assert all(visibility[body["id"]] for body in record_bodies)
            # A user can still collapse a record; reopening Evidence reveals it again.
            target = records[0]["items"][0]["selectAction"]["targetElements"][0]
            visibility[target] = not visibility[target]
            assert visibility[record_bodies[0]["id"]] is False
            assert visibility["evidence"] is True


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
