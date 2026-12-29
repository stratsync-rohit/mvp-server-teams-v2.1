"""Ask AI task-module flow without calling Teams or Foundry."""

import asyncio
from types import SimpleNamespace

import pytest
from botbuilder.core import TurnContext
from botbuilder.core.adapters import TestAdapter as BotTestAdapter
from botbuilder.schema import Activity

from src.bot.handlers.risk_bot import RiskBot
from src.renderers.teams_risk_card_renderer import TeamsRiskCardRenderer
from src.services.ask_ai_card import bind_ask_ai_notification
from src.services.risk_chat_service import (
    RiskChatService,
    RiskChatThrottledError,
    RiskChatUnavailableError,
)


def _activity(
    *, user="user-1", tenant="tenant-1", reply_to_id="message-1",
    conversation_id="conversation-1", channel_id="channel-1", reply_chain_id=None,
):
    payload = {
        "channelId": "msteams", "replyToId": reply_to_id,
        "conversation": {"id": conversation_id, "conversationType": "channel"},
        "from": {"id": user},
        "channelData": {
            "tenant": {"id": tenant}, "team": {"id": "team-1"},
            "channel": {"id": channel_id},
            **({"replyChain": {"id": reply_chain_id}} if reply_chain_id else {}),
        },
    }
    return SimpleNamespace(serialize=lambda: payload)


class _Notifications:
    def __init__(self, records=None):
        self.records = records if records is not None else [{
            "notification_id": "notification-1", "risk_id": "RSK-1",
            "teams_message_id": "message-1",
            "tenant_id": "tenant-1", "team_id": "team-1", "channel_id": "channel-1",
            "message_reference": {
                "tenant_id": "tenant-1", "channel_id": "channel-1",
                "channel_conversation_id": "channel-1", "activity_id": "message-1",
            },
        }]
        self.calls = []

    async def find_for_ask_ai(self, **kwargs):
        self.calls.append(kwargs)
        return self.records


class _Sessions:
    def __init__(self):
        self.values = {}

    async def create(self, value, *, ttl_seconds):
        self.values[value["session_id"]] = dict(value)

    async def get_active(self, session_id):
        return self.values.get(session_id)


class _Risks:
    async def get(self, risk_id):
        assert risk_id == "RSK-1"
        return {
            "risk_id": risk_id, "title": "Supply interruption",
            "card_v2": {"brand": "A", "sku": "B", "stock": 5, "pending": 1,
                        "unit_cost": "3", "floor_price": "4", "sell_now_price": "2",
                        "sell_later_price": "1", "discontinuation_months": 1,
                        "currency": "USD", "evidence": []},
        }


class _Agent:
    def __init__(self, result="The current free stock is 4 units."):
        self.result = result
        self.calls = []

    async def ask(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == "timeout":
            await asyncio.sleep(1)
        return self.result


@pytest.mark.asyncio
async def test_open_dialog_binds_original_notification_and_answer_keeps_follow_up():
    notifications, sessions, agent = _Notifications(), _Sessions(), _Agent()
    service = RiskChatService(notifications, sessions, _Risks(), agent, timeout_seconds=0.01)

    opened = await service.open_dialog(_activity(), {
        "action": "ask_ai", "notification_id": "notification-1", "risk_id": "RSK-1",
    })
    session_id = opened["actions"][0]["data"]["session_id"]
    answered = await service.answer(_activity(), {
        "action": "ask_ai_question", "session_id": session_id, "question": "What is exposed?",
    })

    assert "Supply interruption" in str(opened)
    assert notifications.calls[0] == {"notification_id": "notification-1"}
    assert "The current free stock" in str(answered)
    assert answered["actions"][0]["data"]["session_id"] == session_id
    assert agent.calls[0]["context"].user_id == "user-1"
    assert agent.calls[0]["risk"]["authoritative_financials"]["free_stock"] == 4


@pytest.mark.asyncio
async def test_empty_question_and_cross_user_session_are_rejected_without_agent_call():
    sessions, agent = _Sessions(), _Agent()
    service = RiskChatService(_Notifications(), sessions, _Risks(), agent)
    opened = await service.open_dialog(_activity(), {
        "notification_id": "notification-1", "risk_id": "RSK-1",
    })
    session_id = opened["actions"][0]["data"]["session_id"]

    empty = await service.answer(_activity(), {"session_id": session_id, "question": "  "})
    other_user = await service.answer(_activity(user="user-2"), {"session_id": session_id, "question": "hello"})

    assert "Enter a question" in str(empty)
    assert "not available for this Teams user" in str(other_user)
    assert agent.calls == []


@pytest.mark.asyncio
async def test_missing_or_ambiguous_original_notification_never_calls_agent():
    for records in ([], [{"risk_id": "RSK-1"}, {"risk_id": "RSK-1"}]):
        service = RiskChatService(_Notifications(records), _Sessions(), _Risks(), _Agent())
        card = await service.open_dialog(_activity(), {
            "notification_id": "notification-1", "risk_id": "RSK-1",
        })
        assert "could not be resolved uniquely" in str(card)
        assert card["actions"] == []


@pytest.mark.asyncio
async def test_task_fetch_uses_stable_channel_and_root_reply_chain_to_authorize_exact_notification():
    stable_channel_id = "19:channel@thread.tacv2"
    root_message_id = "1746123456789"
    notifications, sessions, agent = _Notifications([{
        "notification_id": "notification-1", "risk_id": "RSK-1",
        "teams_message_id": root_message_id,
        "tenant_id": "tenant-1", "team_id": "team-1", "channel_id": stable_channel_id,
        "message_reference": {
            "tenant_id": "tenant-1", "channel_id": stable_channel_id,
            "channel_conversation_id": stable_channel_id, "activity_id": root_message_id,
        },
    }]), _Sessions(), _Agent()
    service = RiskChatService(notifications, sessions, _Risks(), agent)

    dialog = await service.open_dialog(_activity(
        conversation_id=f"{stable_channel_id};messageid={root_message_id}",
        channel_id=stable_channel_id, reply_to_id=root_message_id,
        reply_chain_id=root_message_id,
    ), {"action": "ask_ai", "notification_id": "notification-1", "risk_id": "RSK-1"})

    assert dialog["actions"]
    assert sessions.values[dialog["actions"][0]["data"]["session_id"]]["conversation_id"] == stable_channel_id
    assert notifications.calls == [{"notification_id": "notification-1"}]
    assert agent.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("record_overrides, data_overrides", [
    ({"notification_id": "different-notification"}, {}),
    ({"tenant_id": "other-tenant"}, {}),
    ({"message_reference": {
        "tenant_id": "tenant-1", "channel_id": "channel-1",
        "channel_conversation_id": "channel-1", "activity_id": "other-root",
    }}, {}),
    ({}, {"risk_id": "RSK-client-supplied"}),
])
async def test_task_fetch_rejects_notification_reference_or_risk_mismatches_before_risk_or_agent(
    record_overrides, data_overrides,
):
    record = dict(_Notifications().records[0])
    record.update(record_overrides)

    class RiskServiceMustNotRun:
        async def get(self, risk_id):
            raise AssertionError("risk/Foundry path must not run before authorization")

    agent = _Agent()
    service = RiskChatService(_Notifications([record]), _Sessions(), RiskServiceMustNotRun(), agent)
    card = await service.open_dialog(_activity(), {
        "action": "ask_ai", "notification_id": "notification-1", "risk_id": "RSK-1",
        **data_overrides,
    })

    assert card["actions"] == []
    assert agent.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result, expected", [
    (RiskChatThrottledError(), "Ask AI is busy"),
    (RiskChatUnavailableError(), "Ask AI is unavailable"),
    ("timeout", "taking too long"),
    (RuntimeError("provider payload"), "could not answer"),
])
async def test_agent_failures_are_safe_and_recoverable(result, expected):
    sessions, agent = _Sessions(), _Agent(result)
    service = RiskChatService(_Notifications(), sessions, _Risks(), agent, timeout_seconds=0.001)
    opened = await service.open_dialog(_activity(), {
        "notification_id": "notification-1", "risk_id": "RSK-1",
    })
    session_id = opened["actions"][0]["data"]["session_id"]
    card = await service.answer(_activity(), {"session_id": session_id, "question": "question"})

    assert expected in str(card)
    assert card["actions"][0]["data"]["session_id"] == session_id
    assert "provider payload" not in str(card)


def test_notification_binding_is_opaque_and_does_not_replace_existing_actions():
    card = {"content": {"actions": [
        {"type": "Action.Execute", "data": {"action": "show_risk_view"}},
        {"type": "Action.Submit", "data": {"action": "ask_ai", "risk_id": "RSK-1"}},
    ]}}
    bound = bind_ask_ai_notification(card, "notification-1")

    assert "notification_id" not in str(card)
    assert bound["content"]["actions"][0]["data"] == {"action": "show_risk_view"}
    assert bound["content"]["actions"][1]["data"]["notification_id"] == "notification-1"


@pytest.mark.asyncio
async def test_bot_uses_sdk_task_module_response_for_fetch_and_submit():
    class Chat:
        async def open_dialog(self, activity, data):
            return {"type": "AdaptiveCard", "version": "1.4", "body": []}

        async def answer(self, activity, data):
            return {"type": "AdaptiveCard", "version": "1.4", "body": [{"type": "TextBlock", "text": "answer"}]}

    bot = RiskBot(risk_chat_service=Chat())
    turn = SimpleNamespace(activity=_activity())
    fetch = await bot.on_teams_task_module_fetch(turn, SimpleNamespace(data={"action": "ask_ai"}))
    submit = await bot.on_teams_task_module_submit(turn, SimpleNamespace(data={"action": "ask_ai_question"}))

    assert fetch.task.type == "continue"
    assert fetch.task.value.card.content_type == "application/vnd.microsoft.card.adaptive"
    assert submit.task.value.card.content["body"][0]["text"] == "answer"


@pytest.mark.asyncio
async def test_actual_submit_actions_dispatch_task_fetch_and_submit_through_sdk():
    sessions, agent = _Sessions(), _Agent()
    bot = RiskBot(risk_chat_service=RiskChatService(
        _Notifications(), sessions, _Risks(), agent, timeout_seconds=0.01,
    ))
    notification = bind_ask_ai_notification(
        TeamsRiskCardRenderer().render_notification({"risk_id": "RSK-1"}), "notification-1",
    )
    action = next(action for action in notification["content"]["actions"]
                  if action["data"].get("action") == "ask_ai")
    adapter = BotTestAdapter()

    async def submit(action, name, **inputs):
        assert action["type"] == "Action.Submit"
        if name == "task/fetch":
            assert action["data"]["msteams"]["type"] == name
        activity = Activity().deserialize({
            **_activity().serialize(), "type": "invoke", "id": name, "name": name,
            "value": {"data": {**action["data"], **inputs}},
        })
        await bot.on_turn(TurnContext(adapter, activity))
        response = adapter.activity_buffer.pop()
        assert response.type == "invokeResponse"
        assert response.value.status == 200
        task = response.value.body["task"]
        assert task["type"] == "continue"
        attachment = task["value"]["card"]
        assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
        return attachment["content"]

    opened = await submit(action, "task/fetch")
    answered = await submit(opened["actions"][0], "task/submit", question="What is exposed?")
    assert agent.calls[0]["question"] == "What is exposed?"
    assert answered["actions"][0]["data"]["session_id"] == opened["actions"][0]["data"]["session_id"]
    assert adapter.activity_buffer == []
