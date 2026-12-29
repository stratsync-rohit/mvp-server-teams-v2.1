"""Render database-backed financial risk analysis cards for Microsoft Teams."""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from src.exceptions import AppError
from src.schemas.risk import CardV2Data, RiskDocument
from src.services.card_v2_financial_calculator import CardV2FinancialCalculator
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
            self._omit_element_defaults(content)
        if len(json.dumps(card, default=str, separators=(",", ":")).encode("utf-8")) > self._MAX_CARD_BYTES:
            raise AppError("RISK_V2_CARD_TOO_LARGE", "The V2 card data exceeds the Teams card size limit.", 422)
        return card

    @classmethod
    def _omit_element_defaults(cls, element: dict[str, Any]) -> None:
        """Keep required types while compacting cards near Teams' size limit."""
        defaults: dict[str, Any] = {"separator": False, "isVisible": True}
        element_type = element.get("type")
        if element_type == "Column":
            defaults["width"] = "stretch"
        elif element_type == "TextBlock":
            defaults.update(weight="Default", color="Default")
        elif element_type == "Container":
            defaults["bleed"] = False
        elif element_type == "ActionSet":
            defaults["horizontalAlignment"] = "Left"
        for key, default in defaults.items():
            if key in element and element[key] == default:
                del element[key]
        for key in ("body", "items", "columns"):
            children = element.get(key, [])
            if children:
                # Spacing before the first element in a container is ignored.
                children[0].pop("spacing", None)
            for child in children:
                cls._omit_element_defaults(child)

    def _content(self, risk: Mapping[str, Any], data: CardV2Data) -> dict[str, Any]:
        analysis = CardV2FinancialCalculator.calculate(data)
        content: dict[str, Any] = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"}, "body": [],
        }
        body: list[dict[str, Any]] = content["body"]
        body.extend([
            {"type": "TextBlock", "text": f"{data.sku} discontinuation: {data.stock:,} units exposed",
             "weight": "Bolder", "wrap": True},
            self._stage("discover", True, self._discover(data, analysis)),
            self._stage("quantify", False, self._quantify(data, analysis)),
            self._stage("mitigate", False, self._mitigate(data, analysis)),
            self._details(data, analysis),
            self._evidence(data, synthetic_sample=risk.get("synthetic_sample_data") is True),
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
            {"type": "TextBlock", "text": (
                f"• The brand will discontinue {data.sku} in {data.discontinuation_months} months."
            ), "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": (
                f"• Stock: {data.stock} units. {data.pending} are allocated to a pending customer order; "
                f"{analysis.free_stock} are unallocated."
            ), "wrap": True, "spacing": "Small"},
            self._footer("discover", len(data.evidence)),
        ]

    def _quantify(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        now_loss = Decimal(analysis.free_stock) * (data.unit_cost - data.sell_now_price)
        later_loss = Decimal(analysis.free_stock) * (data.unit_cost - data.sell_later_price)
        return [
            self._tabs("quantify"),
            {"type": "TextBlock", "text": (
                "Worst case: the pending order is cancelled and no stock is sold"
            ), "size": "Medium", "weight": "Bolder", "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": f"• Loss at cost: {self._quantify_money(analysis.stock_at_cost, data.currency)}",
             "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": f"• Revenue at risk: {self._quantify_money(analysis.floor_revenue, data.currency)}",
             "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": "If the pending order holds", "weight": "Bolder", "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": (
                f"• Unallocated stock at risk: {analysis.free_stock:,} units, "
                f"{self._quantify_money(Decimal(analysis.free_stock) * data.unit_cost, data.currency)} at cost"
            ), "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": (
                f"• Sell now at {self._quantify_money(data.sell_now_price, data.currency)}: "
                f"{self._quantify_money(now_loss, data.currency)} loss at cost"
            ), "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": (
                f"• Sell later at {self._quantify_money(data.sell_later_price, data.currency)}: "
                f"{self._quantify_money(later_loss, data.currency)} loss at cost"
            ), "wrap": True, "spacing": "Small"},
            self._footer("quantify", len(data.evidence)),
        ]

    def _mitigate(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        return [
            self._tabs("mitigate"),
            *self._mitigate_content(data, analysis),
            self._footer("mitigate", len(data.evidence)),
        ]

    def _mitigate_content(self, data: CardV2Data, analysis: Any) -> list[dict[str, Any]]:
        actions = [
            f"Confirm the pending {data.pending:,} unit order with the customer.",
            f"Offer the {analysis.free_stock:,} unallocated units to the customer who enquired and to recent buyers of {data.sku}.",
            f"If the order is cancelled, find buyers for all {data.stock:,} units.",
        ]
        return [
            {"type": "TextBlock", "text": "Mitigate", "size": "Medium", "weight": "Bolder", "spacing": "Medium"},
            {"type": "TextBlock", "text": "Category manager", "size": "Small", "isSubtle": True},
            {"type": "TextBlock", "text": "Clear the stock before demand falls", "weight": "Bolder", "wrap": True, "spacing": "Small"},
            self._proposed_action(f"1. {actions[0]}"),
            self._proposed_action(f"2. {actions[1]}"),
            {"type": "TextBlock", "text": f"3. {actions[2]}", "wrap": True, "spacing": "Small"},
        ]

    @staticmethod
    def _proposed_action(text: str) -> dict[str, Any]:
        return {"type": "ColumnSet", "showBorder": True, "roundedCorners": True, "spacing": "Small", "columns": [
            {"type": "Column", "width": "stretch", "items": [{"type": "TextBlock", "text": text, "wrap": True}]},
            {"type": "Column", "width": "auto", "items": [{"type": "Badge", "text": "Proposed", "style": "Informative", "appearance": "Tint",
                                          "fallback": {"type": "TextBlock", "text": "Proposed", "color": "Accent"}}]},
        ]}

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
            {"type": "Column", "width": "auto", "items": [{"type": "ColumnSet", "horizontalAlignment": "Center", "columns": [
                {"type": "Column", "width": "auto", "items": [{"type": "ActionSet", "horizontalAlignment": "Center", "actions": [
                    self._expand_action("Details", "details"),
                ]}]},
                {"type": "Column", "width": "auto", "items": [{"type": "ActionSet", "horizontalAlignment": "Center", "actions": [
                    self._expand_action(f"Evidence ({evidence_count})", "evidence", evidence_count=evidence_count),
                ]}]},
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
    def _expand_action(title: str, element_id: str, *, evidence_count: int = 0) -> dict[str, Any]:
        other_panel = {"details": "evidence", "evidence": "details"}[element_id]
        targets: list[str | dict[str, Any]] = [
            element_id, {"elementId": other_panel, "isVisible": False},
        ]
        if element_id == "evidence":
            # Revealing the panel must also reveal each stored document body.
            # Explicit True avoids inverting records on subsequent open/close clicks.
            targets.extend({"elementId": f"evidence-record-{index}", "isVisible": True}
                           for index in range(1, evidence_count + 1))
        return {"type": "Action.ToggleVisibility", "title": title, "targetElements": targets}

    def _details(self, data: CardV2Data, analysis: Any) -> dict[str, Any]:
        facts = [
            {"title": "Units in stock", "value": f"{data.stock:,}"},
            {"title": "Units on pending customer order", "value": f"{data.pending:,}"},
            {"title": "Unit cost", "value": self._details_money(data.unit_cost, data.currency)},
            {"title": "Floor selling price", "value": self._details_money(data.floor_price, data.currency)},
            {"title": "Clearing price now", "value": self._details_money(data.sell_now_price, data.currency)},
            {"title": "Customer enquiry price, later", "value": self._details_money(data.sell_later_price, data.currency)},
            {"title": "Months to discontinuation", "value": str(data.discontinuation_months)},
            {"title": "Units with no customer", "value": f"{analysis.free_stock:,}"},
            {"title": "Stock at cost", "value": self._details_money(analysis.stock_at_cost, data.currency)},
        ]
        headers = [
            "Scenario", "Revenue lost", "Loss at cost on affected units",
            "Net loss including pending-order profit", "Inventory exposure at cost", "Potential sales proceeds",
        ]
        if data.currency == "USD":
            headers[1:] = [f"{title} ($)" for title in headers[1:]]
        rows = [self._scenario_row(headers, header=True)]
        rows.extend(self._scenario_row([
            f"{scenario.number}. {scenario.assumption}",
            self._details_money(scenario.revenue_shortfall, data.currency),
            self._details_money(scenario.loss_at_cost_on_affected_units, data.currency),
            self._details_money(scenario.net_loss, data.currency),
            self._details_money(scenario.inventory_exposure_at_cost, data.currency),
            self._details_money(scenario.proceeds, data.currency),
        ]) for scenario in analysis.scenarios)
        items: list[dict[str, Any]] = [
            {"type": "TextBlock", "text": "Use case 2: where the numbers come from", "size": "Medium", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": "Revenue lost at the floor price; losses and capital at cost.", "wrap": True, "spacing": "Small"},
            {"type": "TextBlock", "text": "1. Inputs", "weight": "Bolder", "spacing": "Medium"},
            self._inputs_table(facts),
            {"type": "TextBlock", "text": "2. Exposure by scenario", "weight": "Bolder", "spacing": "Medium"},
            {"type": "Container", "items": rows},
            {"type": "TextBlock", "text": (
                "Pending order profit = 1,000 units x ($15 floor less $13 cost). "
                "Sales proceeds become cash only when customers pay. Placeholders: all inputs, especially the $13 unit cost."
            ), "wrap": True, "spacing": "Small"},
        ]
        items.extend(self._mitigate_content(data, analysis))
        return {"type": "Container", "id": "details", "isVisible": False, "spacing": "Medium", "items": items}

    @staticmethod
    def _inputs_table(facts: list[dict[str, str]]) -> dict[str, Any]:
        """Use compact, flexible rows with Teams-native table framing."""
        # Teams requires an explicit type on every column, including hidden panels.
        return {"type": "Container", "style": "default", "showBorder": True, "roundedCorners": True,
                "spacing": "Small", "items": [
            {"type": "ColumnSet", "spacing": "Small", "separator": index > 0, "columns": [
                {"type": "Column", "width": "stretch", "items": [
                    {"type": "TextBlock", "text": fact["title"], "wrap": True, "size": "Small"},
                ]},
                {"type": "Column", "width": "auto", "items": [
                    {"type": "TextBlock", "text": fact["value"], "horizontalAlignment": "Right", "size": "Small"},
                ]},
            ]}
            for index, fact in enumerate(facts)
        ]}

    @staticmethod
    def _scenario_row(values: list[str], *, header: bool = False) -> dict[str, Any]:
        """Keep the six-column comparison compatible with Adaptive Cards 1.4."""
        return {"type": "ColumnSet", "spacing": "Small", "separator": not header, "columns": [
            {"type": "Column", "width": 2 if index == 0 else 1, "items": [
                {"type": "TextBlock", "text": value, "size": "Small", "wrap": True,
                 **({"weight": "Bolder"} if header else {})},
            ]}
            for index, value in enumerate(values)
        ]}

    @staticmethod
    def _evidence(data: CardV2Data, *, synthetic_sample: bool = False) -> dict[str, Any]:
        count = len(data.evidence)
        items: list[dict[str, Any]] = [
            {"type": "TextBlock", "text": "Source Evidence", "size": "Medium", "weight": "Bolder"},
            {"type": "TextBlock", "text": f"Product discontinuation · {count} of {count} documents available", "wrap": True, "spacing": "Small"},
        ]
        if synthetic_sample:
            items.append({"type": "TextBlock", "text": "Synthetic sample data", "size": "Small", "isSubtle": True, "wrap": True, "spacing": "Small"})
        if data.evidence:
            for index, evidence in enumerate(data.evidence, 1):
                # Source-labelled demo records use the first description line
                # as their document title; plain title/description records still work.
                document_title, newline, description = evidence.description.partition("\n")
                header: list[dict[str, Any]] = []
                if newline:
                    header.append({"type": "TextBlock", "text": evidence.title, "size": "Small", "isSubtle": True, "wrap": True})
                else:
                    document_title, description = evidence.title, evidence.description
                header.append({"type": "TextBlock", "text": document_title, "weight": "Bolder", "wrap": True, "spacing": "None"})
                # Preview existing text without rewriting the source document.
                # For emails, skip envelope fields and the opening salutation.
                email_body = description.partition("\n\nBody:\n")[2]
                if email_body:
                    greeting, paragraph_break, message = email_body.partition("\n\n")
                    summary = message.partition("\n\n")[0] if paragraph_break else greeting
                else:
                    summary = "\n".join(description.splitlines()[:2])
                header.append({"type": "TextBlock", "text": summary, "size": "Small", "isSubtle": True,
                               "wrap": True, "maxLines": 2, "spacing": "Small"})
                record_id = f"evidence-record-{index}"
                items.append({"type": "Container", "style": "emphasis", "spacing": "Medium",
                              "separator": True, "bleed": False, "items": [
                    {"type": "Container", "selectAction": {
                        "type": "Action.ToggleVisibility", "title": document_title, "targetElements": [record_id],
                    }, "items": header},
                    {"type": "Container", "id": record_id, "isVisible": False, "spacing": "Small", "separator": True, "items": [
                        {"type": "TextBlock", "text": description, "wrap": True, "spacing": "None"},
                    ]},
                ]})
        else:
            items.append({"type": "TextBlock", "text": "No evidence records are stored for this risk.", "isSubtle": True, "wrap": True})
        return {"type": "Container", "id": "evidence", "isVisible": False, "spacing": "Medium", "items": items}

    @classmethod
    def _details_money(cls, value: Decimal, currency: str) -> str:
        """Keep Quantify's numeric format without dollar signs in Details tables."""
        return cls._quantify_money(value, currency).removeprefix("$")

    @classmethod
    def _quantify_money(cls, value: Decimal, currency: str) -> str:
        """Display USD as whole dollars only in Quantify and its details."""
        if currency == "USD":
            return f"${value:,.0f}"
        return cls._money(value, currency)

    @classmethod
    def _money(cls, value: Decimal, currency: str) -> str:
        return f"{cls._CURRENCY_SYMBOLS[currency]}{value:,.2f} {currency}"
