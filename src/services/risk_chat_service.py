"""Authorized, bounded Ask AI orchestration for Teams risk dialogs.

The Foundry implementation is intentionally an injected dependency.  This
repository does not contain a Foundry client or credentials; keeping that
boundary prevents this feature from inventing a second authentication stack.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from src.schemas.teams import TeamsContext
from src.services.ask_ai_card import render_ask_ai_dialog
from src.services.card_v2_financial_calculator import CardV2FinancialCalculator
from src.schemas.risk import CardV2Data


class RiskChatAgent(Protocol):
    """Existing Foundry integration contract; tools must be read-only."""

    async def ask(self, *, question: str, risk: Mapping[str, Any], context: "RiskChatContext") -> str:
        """Answer from the latest authorized risk and scoped dialog context."""


class RiskChatUnavailableError(Exception):
    """The configured Foundry agent cannot currently answer."""


class RiskChatThrottledError(Exception):
    """The configured Foundry agent has throttled the request."""


class UnavailableRiskChatAgent:
    """Safe default until an application's existing Foundry adapter is wired."""

    async def ask(self, **_: Any) -> str:
        raise RiskChatUnavailableError("Foundry agent is not configured")


@dataclass(frozen=True)
class RiskChatContext:
    tenant_id: str
    conversation_id: str
    user_id: str
    risk_id: str
    session_id: str


@dataclass(frozen=True)
class AskAIResolution:
    notification_id: str
    risk_id: str
    teams_message_id: str
    title: str | None


class RiskChatService:
    """Validate card ownership, load fresh risk data, then call one agent."""

    def __init__(
        self, notification_repository: Any, session_repository: Any,
        risk_service: Any, agent: RiskChatAgent | None = None, *,
        timeout_seconds: float = 20, session_ttl_seconds: int = 1800,
    ) -> None:
        self.notification_repository = notification_repository
        self.session_repository = session_repository
        self.risk_service = risk_service
        self.agent: RiskChatAgent = agent or UnavailableRiskChatAgent()
        self.timeout_seconds = timeout_seconds
        self.session_ttl_seconds = session_ttl_seconds

    async def open_dialog(self, activity: Any, data: Any) -> dict[str, Any]:
        """Resolve the original card and issue a user-bound dialog session."""
        context = TeamsContext.from_activity(activity)
        notification_id = self._string(self._data_value(data, "notification_id"))
        supplied_risk_id = self._string(self._data_value(data, "risk_id"))
        message_id = self._root_message_id(activity)
        resolution, reason = await self._resolve_card(
            context, notification_id, message_id, supplied_risk_id
        )
        if resolution is None:
            return render_ask_ai_dialog(
                risk_id=None, title=None, session_id=None, notice=reason,
                error=True,
            )
        session_id = secrets.token_urlsafe(24)
        await self.session_repository.create({
            "session_id": session_id,
            "notification_id": resolution.notification_id,
            "risk_id": resolution.risk_id,
            "teams_message_id": resolution.teams_message_id,
            "tenant_id": context.tenant_id,
            "team_id": context.team_id,
            "channel_id": context.channel_id,
            "conversation_id": context.channel_conversation_id,
            "user_id": context.sender_id,
        }, ttl_seconds=self.session_ttl_seconds)
        try:
            risk = await self.risk_service.get(resolution.risk_id)
        except Exception:
            return self._error_dialog(
                resolution, None,
                "The current risk data is unavailable. Please reopen the card later.",
            )
        return render_ask_ai_dialog(
            risk_id=resolution.risk_id,
            title=self._string(risk.get("title")) if isinstance(risk, Mapping) else resolution.title,
            session_id=session_id,
            notice="Ask a question. Answers use the latest authorized risk data.",
        )

    async def answer(self, activity: Any, data: Any) -> dict[str, Any]:
        """Validate every submit, then request one bounded Foundry answer."""
        context = TeamsContext.from_activity(activity)
        session_id = self._string(self._data_value(data, "session_id"))
        question = self._string(self._data_value(data, "question"))
        if not session_id:
            return self._error_dialog(None, None, "This Ask AI dialog has expired. Open it from the risk card again.")
        session = await self.session_repository.get_active(session_id)
        if not isinstance(session, Mapping) or not self._session_matches(session, context):
            return self._error_dialog(None, None, "This Ask AI dialog is not available for this Teams user or conversation.")
        resolution, reason = await self._resolve_card(
            context, self._string(session.get("notification_id")),
            self._string(session.get("teams_message_id")), self._string(session.get("risk_id")),
        )
        if resolution is None:
            return self._error_dialog(None, None, reason)
        if not question:
            return self._error_dialog(resolution, session_id, "Enter a question before sending it.")
        try:
            # RiskService reloads MongoDB on every turn; the agent receives no
            # write handles and only the calculator-backed persisted values.
            risk = await self.risk_service.get(resolution.risk_id)
            answer = await asyncio.wait_for(self.agent.ask(
                question=question,
                risk=self._agent_risk_context(risk),
                context=RiskChatContext(
                    tenant_id=context.tenant_id or "",
                    conversation_id=context.channel_conversation_id or "",
                    user_id=context.sender_id or "",
                    risk_id=resolution.risk_id,
                    session_id=session_id,
                ),
            ), timeout=self.timeout_seconds)
            if not isinstance(answer, str) or not answer.strip():
                raise RiskChatUnavailableError("Foundry agent returned no answer")
        except TimeoutError:
            return self._error_dialog(resolution, session_id, "Ask AI is taking too long. Please try again.")
        except RiskChatThrottledError:
            return self._error_dialog(resolution, session_id, "Ask AI is busy. Please try again shortly.")
        except RiskChatUnavailableError:
            return self._error_dialog(resolution, session_id, "Ask AI is unavailable right now. Please try again later.")
        except Exception as exc:
            # Never put provider errors, request payloads, credentials, or
            # tracebacks into a Teams task module.
            if getattr(exc, "status_code", None) == 429 or getattr(exc, "status", None) == 429:
                return self._error_dialog(resolution, session_id, "Ask AI is busy. Please try again shortly.")
            return self._error_dialog(resolution, session_id, "Ask AI could not answer right now. Please try again.")
        return render_ask_ai_dialog(
            risk_id=resolution.risk_id, title=resolution.title, session_id=session_id,
            answer=answer.strip(), notice="You can ask a follow-up question below.",
        )

    async def _resolve_card(
        self, context: TeamsContext, notification_id: str | None,
        message_id: str | None, supplied_risk_id: str | None,
    ) -> tuple[AskAIResolution | None, str]:
        required = (context.tenant_id, context.team_id, context.channel_id,
                    context.channel_conversation_id, context.sender_id,
                    notification_id, message_id, supplied_risk_id)
        if not all(isinstance(value, str) and value for value in required):
            return None, "The original risk notification could not be verified in this Teams context."
        records = await self.notification_repository.find_for_ask_ai(
            notification_id=notification_id,
        )
        if not isinstance(records, list) or len(records) != 1:
            return None, "The original risk notification could not be resolved uniquely."
        record = records[0]
        risk_id = self._string(record.get("risk_id"))
        reference = record.get("message_reference")
        if not isinstance(reference, Mapping):
            return None, "The original risk notification could not be verified in this Teams context."
        reference_conversation_id = self._string(
            reference.get("channel_conversation_id")
        ) or self._string(reference.get("channel_id")) or self._stable_conversation_id(
            reference.get("conversation_id")
        )
        if not all((
            self._string(record.get("notification_id")) == notification_id,
            self._string(record.get("tenant_id")) == context.tenant_id,
            self._string(record.get("team_id")) == context.team_id,
            self._string(record.get("channel_id")) == context.channel_id,
            self._string(reference.get("tenant_id")) == context.tenant_id,
            self._string(reference.get("channel_id")) == context.channel_id,
            reference_conversation_id == context.channel_conversation_id,
            self._string(record.get("teams_message_id")) == message_id,
            self._string(reference.get("activity_id")) == message_id,
        )):
            return None, "The original risk notification could not be verified in this Teams context."
        if not risk_id or supplied_risk_id != risk_id:
            return None, "The original risk notification does not match this request."
        return AskAIResolution(
            notification_id=notification_id, risk_id=risk_id,
            teams_message_id=self._string(record.get("teams_message_id")) or "",
            title=self._string(record.get("risk_title")),
        ), ""

    @staticmethod
    def _data_value(data: Any, name: str) -> Any:
        return data.get(name) if isinstance(data, Mapping) else getattr(data, name, None)

    @staticmethod
    def _string(value: Any) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _root_message_id(activity: Any) -> str | None:
        """Read the root card activity ID from either Teams task/fetch shape."""
        value = getattr(activity, "reply_to_id", None) or getattr(activity, "replyToId", None)
        reply_chain_id = None
        payload = activity if isinstance(activity, Mapping) else (
            activity.serialize() if hasattr(activity, "serialize") else None
        )
        if isinstance(payload, Mapping):
            value = value or payload.get("replyToId") or payload.get("reply_to_id")
            channel_data = payload.get("channelData") or payload.get("channel_data")
            if isinstance(channel_data, Mapping):
                reply_chain = channel_data.get("replyChain") or channel_data.get("reply_chain")
                if isinstance(reply_chain, Mapping):
                    reply_chain_id = reply_chain.get("id")
        root_id = RiskChatService._string(value)
        reply_chain_id = RiskChatService._string(reply_chain_id)
        # Both fields identify the root card when Teams supplies both.  A
        # disagreement is not a safe authorization context.
        if root_id and reply_chain_id and root_id != reply_chain_id:
            return None
        return root_id or reply_chain_id

    @staticmethod
    def _stable_conversation_id(value: Any) -> str | None:
        value = RiskChatService._string(value)
        if value is None:
            return None
        marker_index = value.lower().find(";messageid=")
        return value[:marker_index] if marker_index >= 0 else value

    @staticmethod
    def _session_matches(session: Mapping[str, Any], context: TeamsContext) -> bool:
        return all(session.get(field) == getattr(context, field) for field in (
            "tenant_id", "team_id", "channel_id",
        )) and (
            session.get("conversation_id") == context.channel_conversation_id
            and session.get("user_id") == context.sender_id
        )

    @staticmethod
    def _agent_risk_context(risk: Mapping[str, Any]) -> dict[str, Any]:
        """Add only calculator-derived V2 figures; never ask the model to do math."""
        context = dict(risk)
        card_v2 = risk.get("card_v2")
        if not isinstance(card_v2, Mapping):
            return context
        try:
            analysis = CardV2FinancialCalculator.calculate(CardV2Data.model_validate(card_v2))
        except Exception:
            # RiskService's validated data is still useful; malformed V2
            # detail is simply not presented as an authoritative calculation.
            return context
        context["authoritative_financials"] = {
            "free_stock": analysis.free_stock,
            "stock_at_cost": str(analysis.stock_at_cost),
            "floor_revenue": str(analysis.floor_revenue),
            "pending_revenue": str(analysis.pending_revenue),
            "scenarios": [{
                "number": item.number,
                "assumption": item.assumption,
                "proceeds": str(item.proceeds),
                "net_result": str(item.net_result),
                "revenue_shortfall": str(item.revenue_shortfall),
            } for item in analysis.scenarios],
        }
        return context

    @staticmethod
    def _error_dialog(
        resolution: AskAIResolution | None, session_id: str | None,
        notice: str,
    ) -> dict[str, Any]:
        return render_ask_ai_dialog(
            risk_id=resolution.risk_id if resolution else None,
            title=resolution.title if resolution else None,
            session_id=session_id, notice=notice, error=True,
        )
