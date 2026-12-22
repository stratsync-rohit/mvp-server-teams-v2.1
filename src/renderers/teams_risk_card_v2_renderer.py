"""Render database-backed financial risk analysis cards for Microsoft Teams."""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from src.exceptions import AppError
from src.schemas.risk import CardV2Data, RiskDocument
from src.services.card_v2_financial_calculator import CardV2FinancialCalculator, FinancialScenario
from src.services.risk_timing import RiskTimingService


class TeamsRiskCardV2Renderer:
    """Build a compact Adaptive Cards 1.4 financial-risk experience for Teams."""

    _MAX_CARD_BYTES = 28_000
    _CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹"}
    _SEVERITY_COLORS = {"critical": "Attention", "high": "Attention", "medium": "Warning", "low": "Good"}
    _STAGES = ("discover", "quantify", "mitigate")

    def __init__(self, timing_service: RiskTimingService | None = None) -> None:
        self.timing_service = timing_service or RiskTimingService()

    def render_notification(self, risk: Mapping[str, Any]) -> dict[str, Any]:
        """Validate stored V2 data and return a Teams-ready card attachment."""
        try:
            document = RiskDocument.model_validate(risk)
        except Exception as exc:
            raise AppError("RISK_V2_DATA_INVALID", "The risk's V2 card data is invalid.", 422) from exc
        if document.card_v2 is None:
            raise AppError(
                "RISK_V2_DATA_REQUIRED",
                "card_v2 is required to send this risk using card_version v2.",
                422,
            )
        content = self._content(document.as_mapping(), document.card_v2)
        card = {"contentType": "application/vnd.microsoft.card.adaptive", "content": content}
        if len(json.dumps(card, default=str, separators=(",", ":")).encode("utf-8")) > self._MAX_CARD_BYTES:
            raise AppError("RISK_V2_CARD_TOO_LARGE", "The V2 card data exceeds the Teams card size limit.", 422)
        return card

    def _content(self, risk: Mapping[str, Any], data: CardV2Data) -> dict[str, Any]:
        analysis = CardV2FinancialCalculator.calculate(data)
        content: dict[str, Any] = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"}, "body": [],
        }
        body: list[dict[str, Any]] = content["body"]
        body.extend([
            self._header(risk, data),
            self._stage("discover", True, self._discover(data, analysis)),
            self._stage("quantify", False, self._quantify(data, analysis)),
            self._stage("mitigate", False, self._mitigate(data, analysis)),
            self._details(data, analysis),
            self._evidence(data),
        ])
        return content

    def _header(self, risk: Mapping[str, Any], data: CardV2Data) -> dict[str, Any]:
        """Keep alert context compact instead of dedicating a KPI banner to it."""
        risk_id = str(risk.get("risk_id") or "Not specified")
        severity = str(risk.get("severity_label") or risk.get("severity") or "Unspecified").upper()
        timing = self.timing_service.calculate(risk.get("reported_date"), risk.get("reported_timezone"))
        return {"type": "Container", "style": "attention", "spacing": "None", "items": [
            {"type": "TextBlock", "text": f"{data.sku} discontinuation: {data.stock} units exposed",
             "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "ColumnSet", "spacing": "Small", "columns": [
                self._fact_column("RISK ID", risk_id),
                self._fact_column("SEVERITY", severity, self._SEVERITY_COLORS.get(severity.lower(), "Default")),
                self._fact_column("DATA CONTEXT", f"{data.brand} · {data.discontinuation_months} mo."),
            ]},
            {"type": "ColumnSet", "spacing": "Small", "columns": [
                self._fact_column("REPORTED DATE", timing.reported_date),
                self._fact_column("ELAPSED TIME", timing.elapsed_time),
            ]},
        ]}

    @staticmethod
    def _fact_column(label: str, value: str, color: str = "Default") -> dict[str, Any]:
        return {"type": "Column", "width": "stretch", "items": [
            {"type": "TextBlock", "text": label, "size": "Small", "isSubtle": True,
             "weight": "Bolder", "wrap": True, "spacing": "None"},
            {"type": "TextBlock", "text": value, "weight": "Bolder", "color": color,
             "wrap": True, "spacing": "None"},
        ]}

    def _stage(self, element_id: str, visible: bool, items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "Container", "id": element_id, "isVisible": visible, "spacing": "Medium", "items": items}

    def _discover(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        return [
            self._tabs("discover"),
            {"type": "TextBlock", "text": "Inventory snapshot", "size": "Medium", "weight": "Bolder", "spacing": "Small"},
            {"type": "FactSet", "spacing": "Small", "facts": [
                {"title": "Brand", "value": data.brand},
                {"title": "SKU", "value": data.sku},
                {"title": "Discontinuation", "value": f"In {data.discontinuation_months} month(s)"},
                {"title": "Stock", "value": f"{data.stock:,} units"},
                {"title": "Pending allocation", "value": f"{data.pending:,} units"},
                {"title": "Free stock", "value": f"{analysis.free_stock:,} units"},
            ]},
            self._footer("discover", len(data.evidence)),
        ]

    def _quantify(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        now_loss = Decimal(analysis.free_stock) * (data.unit_cost - data.sell_now_price)
        later_loss = Decimal(analysis.free_stock) * (data.unit_cost - data.sell_later_price)
        return [
            self._tabs("quantify"),
            {"type": "TextBlock", "text": "Financial exposure", "size": "Medium", "weight": "Bolder", "spacing": "Small"},
            {"type": "ColumnSet", "spacing": "Small", "columns": [
                self._financial_column("WORST-CASE LOSS AT COST", self._money(analysis.stock_at_cost, data.currency), "Attention"),
                self._financial_column("REVENUE AT RISK", self._money(analysis.floor_revenue, data.currency), "Attention"),
            ]},
            {"type": "Container", "style": "emphasis", "spacing": "Small", "items": [
                {"type": "TextBlock", "text": "Remaining stock", "weight": "Bolder", "wrap": True},
                {"type": "TextBlock", "text": (
                    f"{analysis.free_stock:,} free units · cost basis "
                    f"{self._money(Decimal(analysis.free_stock) * data.unit_cost, data.currency)}"
                ), "wrap": True, "spacing": "None"},
            ]},
            {"type": "TextBlock", "text": "Clearance loss on free stock", "weight": "Bolder", "spacing": "Small"},
            {"type": "FactSet", "spacing": "None", "facts": [
                {"title": f"Current selling price ({self._money(data.sell_now_price, data.currency)}/unit)",
                 "value": self._money(now_loss, data.currency)},
                {"title": f"Future selling price ({self._money(data.sell_later_price, data.currency)}/unit)",
                 "value": self._money(later_loss, data.currency)},
            ]},
            self._footer("quantify", len(data.evidence)),
        ]

    def _mitigate(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        actions = [
            f"Protect the {data.pending:,}-unit pending allocation at the {self._money(data.floor_price, data.currency)}/unit floor.",
            f"Target buyers or transfers for {analysis.free_stock:,} free units before the {data.discontinuation_months}-month discontinuation window closes.",
            f"Use the current clearance price of {self._money(data.sell_now_price, data.currency)}/unit before moving to {self._money(data.sell_later_price, data.currency)}/unit.",
            "Obtain Finance approval before any sale below the floor-price benchmark.",
        ]
        return [
            self._tabs("mitigate"),
            {"type": "TextBlock", "text": "Recovery actions", "size": "Medium", "weight": "Bolder", "spacing": "Small"},
            {"type": "TextBlock", "text": "\n".join(f"{index}. {action}" for index, action in enumerate(actions, 1)),
             "wrap": True, "spacing": "Small"},
            self._footer("mitigate", len(data.evidence)),
        ]

    def _tabs(self, active: str) -> dict[str, Any]:
        """Use supported column select actions; Teams has no native tab control."""
        columns = []
        for stage, label in (("discover", "Discover"), ("quantify", "Quantify"), ("mitigate", "Mitigate")):
            is_active = stage == active
            columns.append({"type": "Column", "width": "stretch", "selectAction": {
                "type": "Action.ToggleVisibility", "title": label, "targetElements": self._targets(stage),
            }, "items": [
                {"type": "TextBlock", "text": label, "horizontalAlignment": "Center", "wrap": True,
                 "weight": "Bolder" if is_active else "Default", "color": "Accent" if is_active else "Default",
                 "spacing": "None"},
                # A coloured rule is the closest portable underline in Adaptive Cards 1.4.
                {"type": "TextBlock", "text": "━━━━" if is_active else " ", "color": "Accent",
                 "horizontalAlignment": "Center", "spacing": "None"},
            ]})
        return {"type": "ColumnSet", "spacing": "None", "columns": columns}

    @staticmethod
    def _financial_column(label: str, value: str, color: str) -> dict[str, Any]:
        return {"type": "Column", "width": "stretch", "items": [
            {"type": "TextBlock", "text": label, "size": "Small", "isSubtle": True,
             "weight": "Bolder", "wrap": True, "spacing": "None"},
            {"type": "TextBlock", "text": value, "size": "Medium", "weight": "Bolder",
             "color": color, "wrap": True, "spacing": "None"},
        ]}

    def _footer(self, active: str, evidence_count: int) -> dict[str, Any]:
        previous = {"quantify": ("← Discover", "discover"), "mitigate": ("← Quantify", "quantify")}.get(active)
        following = {"discover": ("Quantify →", "quantify"), "quantify": ("Mitigate →", "mitigate")}.get(active)
        return {"type": "ColumnSet", "separator": True, "spacing": "Medium", "columns": [
            self._navigation_column(previous, "Left"),
            {"type": "Column", "width": "stretch", "items": [{"type": "ActionSet", "horizontalAlignment": "Center", "actions": [
                self._expand_action("Details", "details"),
                self._expand_action(f"Evidence ({evidence_count})", "evidence"),
            ]}]},
            self._navigation_column(following, "Right"),
        ]}

    def _navigation_column(self, navigation: tuple[str, str] | None, alignment: str) -> dict[str, Any]:
        if navigation is None:
            return {"type": "Column", "width": "stretch", "items": [{"type": "TextBlock", "text": " ", "spacing": "None"}]}
        title, target = navigation
        return {"type": "Column", "width": "stretch", "items": [{"type": "ActionSet", "horizontalAlignment": alignment, "actions": [{
            "type": "Action.ToggleVisibility", "title": title, "targetElements": self._targets(target),
        }]}]}

    @classmethod
    def _targets(cls, target: str) -> list[dict[str, Any]]:
        return [{"elementId": stage, "isVisible": stage == target} for stage in cls._STAGES]

    @staticmethod
    def _expand_action(title: str, element_id: str) -> dict[str, Any]:
        return {"type": "Action.ToggleVisibility", "title": title, "targetElements": [element_id]}

    def _details(self, data: CardV2Data, analysis: Any) -> dict[str, Any]:
        facts = [
            {"title": "Unit cost", "value": self._money(data.unit_cost, data.currency)},
            {"title": "Floor price", "value": self._money(data.floor_price, data.currency)},
            {"title": "Total stock value at cost", "value": self._money(analysis.stock_at_cost, data.currency)},
            {"title": "Financial assumptions", "value": "Unsold inventory has zero recovery only in Scenario 1's explicit worst-case model."},
        ]
        items: list[dict[str, Any]] = [{"type": "TextBlock", "text": "Details", "size": "Medium", "weight": "Bolder"}, {"type": "FactSet", "facts": facts}]
        items.extend(self._scenario_block(scenario, data.currency) for scenario in analysis.scenarios)
        return {"type": "Container", "id": "details", "isVisible": False, "spacing": "Medium", "items": items}

    def _scenario_block(self, scenario: FinancialScenario, currency: str) -> dict[str, Any]:
        result_label = "Profit" if scenario.net_result >= 0 else "Loss"
        result_value = abs(scenario.net_result)
        return {"type": "Container", "style": "emphasis", "spacing": "Small", "items": [
            {"type": "TextBlock", "text": f"Scenario {scenario.number}", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": scenario.assumption, "size": "Small", "wrap": True},
            {"type": "FactSet", "facts": [
                {"title": "Proceeds", "value": self._money(scenario.proceeds, currency)},
                {"title": result_label, "value": self._money(result_value, currency)},
                {"title": "Revenue shortfall", "value": self._money(scenario.revenue_shortfall, currency)},
            ]},
        ]}

    @staticmethod
    def _evidence(data: CardV2Data) -> dict[str, Any]:
        items: list[dict[str, Any]] = [{"type": "TextBlock", "text": "Evidence", "size": "Medium", "weight": "Bolder"}]
        if data.evidence:
            items.extend({"type": "Container", "spacing": "Small", "items": [
                {"type": "TextBlock", "text": evidence.title, "weight": "Bolder", "wrap": True},
                {"type": "TextBlock", "text": evidence.description, "wrap": True, "spacing": "None"},
            ]} for evidence in data.evidence)
        else:
            items.append({"type": "TextBlock", "text": "No evidence records are stored for this risk.", "isSubtle": True, "wrap": True})
        return {"type": "Container", "id": "evidence", "isVisible": False, "spacing": "Medium", "items": items}

    @classmethod
    def _money(cls, value: Decimal, currency: str) -> str:
        return f"{cls._CURRENCY_SYMBOLS[currency]}{value:,.2f} {currency}"
