import json
from unittest.mock import MagicMock, Mock, patch

import pytest
from langchain_core.messages import AIMessage

from procurement_agent.config import Settings
from procurement_agent.domain.orders import InMemoryVault
from procurement_agent.knowledge_graph.conversation import Context, Reply
from procurement_agent.slack.item_reply import ItemReply
from procurement_agent.slack.listener import (
    _deliver,
    _KeyedLocks,
    _unified_answer,
    conversation_key,
)
from procurement_agent.slack.router import ThreadState, order_answer, route_question


def test_order_followup_paginates_and_keeps_supplier() -> None:
    prior = ThreadState(router={"workflow": "orders", "supplier": "Emirates", "offset": 0})
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(content="", tool_calls=[{
        "name": "QueryOrders", "args": {"followup": True, "next_page": True}, "id": "1",
    }])
    _, state = route_question(model, prior, "next page")
    assert state["supplier"] == "Emirates"
    assert state["offset"] == 20


def test_router_rejects_invented_supplier() -> None:
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(content="", tool_calls=[{
        "name": "QueryOrders", "args": {"supplier": "Invented"}, "id": "1",
    }])
    with pytest.raises(ValueError, match="grounded"):
        route_question(model, ThreadState(), "show my orders")


def test_missing_snapshot_does_not_query_orders() -> None:
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    session.run.return_value.single.return_value = None
    assert "not initialized" in order_answer(driver, "neo4j", "procurement:active", {})
    assert session.run.call_count == 1


def test_purchase_routes_to_existing_workflow_without_using_graph() -> None:
    vault, model, driver = InMemoryVault(), Mock(), Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(content="")
    expected = ItemReply("Prepared", [{"type": "section"}], "proposal", None, None)
    with patch("procurement_agent.slack.listener._answer", return_value=expected) as mock_answer:
        result = _unified_answer(
            Settings(_env_file=None), vault, model, driver,
            "Prepare an order for 2 units of ITEM-A", "thread", event_id="C1:1.0",
        )
        assert result is expected
        mock_answer.assert_called_once()
    driver.session.assert_not_called()
    assert list(vault.conversations.keys()) == ["thread"]


def test_keyed_locks_scope_concurrency_per_conversation() -> None:
    locks = _KeyedLocks()
    lock_a1 = locks.for_key("slack:thread-a")
    lock_a2 = locks.for_key("slack:thread-a")
    lock_b = locks.for_key("slack:thread-b")
    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b


def test_router_normalizes_conversational_status_words_and_keeps_valid_statuses() -> None:
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[{"name": "QueryOrders", "args": {"status": "current"}, "id": "1"}],
    )
    route, state = route_question(model, ThreadState(), "show me all of my current orders")
    assert route.workflow == "orders"
    assert route.status is None
    assert "status" not in state

    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[{"name": "QueryOrders", "args": {"status": "Open"}, "id": "2"}],
    )
    route_open, state_open = route_question(model, ThreadState(), "show me my open orders")
    assert route_open.status == "Open"
    assert state_open["status"] == "Open"


def test_router_extracts_buyer_intent_in_single_llm_call() -> None:
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "ProcurementAssistant",
                "args": {
                    "action": "purchase",
                    "item": "S-66100",
                    "supplier": "Jebel Enterprises LLC 120",
                    "qty": 2,
                    "required_by": "next Thursday",
                },
                "id": "1",
            }
        ],
    )
    route, _ = route_question(
        model,
        ThreadState(),
        "Order 2 units of S-66100 from Jebel Enterprises LLC 120 next Thursday",
    )
    assert route.workflow == "procurement"
    assert route.intent is not None
    assert route.intent.action == "purchase"
    assert route.intent.item == "S-66100"
    assert route.intent.qty == 2.0


def test_unified_answer_uses_single_read_and_single_write_for_all_workflows() -> None:
    vault = Mock(spec=InMemoryVault)
    vault.conversation.return_value = None
    model, driver = Mock(), Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[{"name": "InvestigateDependencies", "args": {}, "id": "1"}],
    )
    graph_reply = Reply(
        text="FAC-X is shut down.",
        context=Context(snapshot="procurement:active", facility="synthetic:Facility:FAC-X"),
        status="answered",
    )
    with (
        patch("procurement_agent.slack.listener.GraphReader"),
        patch("procurement_agent.slack.listener.demo_aliases", return_value={}),
        patch("procurement_agent.slack.listener.GraphConversation") as mock_gc,
    ):
        mock_gc.return_value.answer.return_value = graph_reply
        _unified_answer(
            Settings(_env_file=None), vault, model, driver,
            "What is exposed to FAC-X?", "slack:thread-1",
        )

    vault.conversation.assert_called_once_with("slack:thread-1")
    vault.save_conversation.assert_called_once()
    saved_key, saved_json = vault.save_conversation.call_args.args
    assert saved_key == "slack:thread-1"
    saved = ThreadState.from_json(saved_json)
    assert saved.router["workflow"] == "graph"
    assert saved.graph.facility == "synthetic:Facility:FAC-X"


def test_propose_handoff_preserves_router_graph_and_procurement_state() -> None:
    vault = InMemoryVault()
    cmd_key = conversation_key("C1", "U1")
    initial = ThreadState(
        router={"workflow": "orders", "supplier": "Emirates", "offset": 0},
        procurement=json.dumps({"context_item": "S-66100"}),
        graph=Context(snapshot="procurement:active", facility="synthetic:Facility:FAC-X"),
    )
    vault.save_conversation(cmd_key, initial.model_dump_json())

    client = Mock()
    client.chat_postMessage.return_value = {"ts": "1700.1"}
    _deliver(
        client, vault, "C1", ItemReply("Orders list", None, None, None, None),
        conversation_id=cmd_key,
    )

    handoff_raw = vault.conversation(conversation_key("C1", "", "1700.1"))
    assert handoff_raw is not None
    handed_off = ThreadState.from_json(handoff_raw)
    assert handed_off.router == {"workflow": "orders", "supplier": "Emirates", "offset": 0}
    assert handed_off.procurement == json.dumps({"context_item": "S-66100"})
    assert handed_off.graph.facility == "synthetic:Facility:FAC-X"


