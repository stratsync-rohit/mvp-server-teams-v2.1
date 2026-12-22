"""Pure Decimal-based calculations used by the V2 financial risk card."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from src.schemas.risk import CardV2Data


@dataclass(frozen=True)
class FinancialScenario:
    """A named recovery model relative to the full inventory cost basis."""

    number: int
    assumption: str
    proceeds: Decimal
    net_result: Decimal
    revenue_shortfall: Decimal


@dataclass(frozen=True)
class FinancialAnalysis:
    free_stock: int
    stock_at_cost: Decimal
    floor_revenue: Decimal
    pending_revenue: Decimal
    scenarios: tuple[FinancialScenario, ...]


class CardV2FinancialCalculator:
    """Calculate explicit operational scenarios without renderer-side arithmetic."""

    @staticmethod
    def calculate(data: CardV2Data) -> FinancialAnalysis:
        free_stock = data.stock - data.pending
        cost_basis = Decimal(data.stock) * data.unit_cost
        floor_revenue = Decimal(data.stock) * data.floor_price
        pending_revenue = Decimal(data.pending) * data.floor_price
        proceeds = (
            Decimal("0"),
            pending_revenue,
            Decimal(data.stock) * data.sell_later_price,
            Decimal(data.stock) * data.sell_now_price,
            pending_revenue + Decimal(free_stock) * data.sell_later_price,
            pending_revenue + Decimal(free_stock) * data.sell_now_price,
        )
        assumptions = (
            "Pending order is cancelled; no inventory is sold (zero recovery model).",
            "Pending order holds at the floor price; remaining inventory is unsold.",
            "Pending order is cancelled; all inventory sells later.",
            "Pending order is cancelled; all inventory sells now.",
            "Pending order holds at the floor price; free inventory sells later.",
            "Pending order holds at the floor price; free inventory sells now.",
        )
        scenarios = tuple(
            FinancialScenario(
                number=index + 1,
                assumption=assumptions[index],
                proceeds=value,
                net_result=value - cost_basis,
                revenue_shortfall=floor_revenue - value,
            )
            for index, value in enumerate(proceeds)
        )
        return FinancialAnalysis(
            free_stock=free_stock,
            stock_at_cost=cost_basis,
            floor_revenue=floor_revenue,
            pending_revenue=pending_revenue,
            scenarios=scenarios,
        )
