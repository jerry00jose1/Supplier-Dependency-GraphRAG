"""Slack Socket Mode listener and per-thread request dispatcher."""

from __future__ import annotations

import hashlib
import logging
import threading
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.language_models.chat_models import BaseChatModel
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from procurement_agent.agent.conversation import BuyerIntent
from procurement_agent.agent.model import openai_chat_model
from procurement_agent.config import Settings, get_settings
from procurement_agent.domain.orders import DraftPurchaseOrder, OrderVault, StoredProposal
from procurement_agent.knowledge_graph.conversation import Context, GraphConversation, Reply
from procurement_agent.knowledge_graph.demo import ROOT
from procurement_agent.knowledge_graph.operations import ACTIVE, GraphVault
from procurement_agent.knowledge_graph.procurement import load_graph_evidence, order_answer
from procurement_agent.knowledge_graph.retrieval import GraphReader, demo_aliases
from procurement_agent.knowledge_graph.store import GraphSettings
from procurement_agent.slack.item_reply import ItemReply, reply_to_text
from procurement_agent.slack.router import ThreadState, route_question
from procurement_agent.slack.storage import ThreadStore, slack_text


class _ScopedVault:
    """In-turn OrderVault adapter backed by the already-loaded ThreadState."""

    def __init__(
        self, vault: OrderVault, state: ThreadState, router_state: dict[str, Any]
    ) -> None:
        self._vault = vault
        self._state = state
        self._router_state = router_state
        self.committed = False

    def conversation(self, conversation_id: str) -> str | None:
        return self._state.procurement

    def save_conversation(self, conversation_id: str, state_json: str) -> None:
        self._state.procurement = state_json

    def stage(
        self,
        idempotency_key: str,
        order: DraftPurchaseOrder,
        *,
        conversation: tuple[str, str] | None = None,
    ) -> StoredProposal:
        if conversation is not None:
            cid, body = conversation
            self._state.procurement = body
            self._state.router = self._router_state
            stored = self._vault.stage(
                idempotency_key,
                order,
                conversation=(cid, self._state.model_dump_json()),
            )
            self.committed = True
            return stored
        return self._vault.stage(idempotency_key, order)


class _KeyedLocks:
    """Serialize messages within the same Slack thread without blocking other threads."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def for_key(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.app_log_level)
    bot_token, app_token, signing_secret = _tokens(settings)
    model = openai_chat_model(settings)
    graph_settings = GraphSettings()
    driver = graph_settings.driver()
    vault = GraphVault(driver, graph_settings.database)
    receipts = ThreadStore(ROOT / ".cache/unified_deliveries.sqlite3")
    locks = _KeyedLocks()
    app = App(token=bot_token, signing_secret=signing_secret)

    @app.command("/propose")
    def propose(ack: Any, command: dict[str, Any], client: Any) -> None:
        ack()
        channel = str(command["channel_id"])
        conversation_id = conversation_key(channel, str(command["user_id"]))
        with locks.for_key(conversation_id):
            handle_command(command, client, channel, conversation_id)

    def handle_command(
        command: dict[str, Any], client: Any, channel: str, conversation_id: str
    ) -> None:
        text = str(command.get("text") or "")
        event_id = str(command.get("trigger_id") or command.get("command_ts") or "")
        _deliver(
            client,
            vault,
            channel,
            _unified_answer(
                settings, vault, model, driver, text, conversation_id, event_id=event_id
            ),
            conversation_id=conversation_id,
        )

    @app.event("message")
    def on_message(event: dict[str, Any], client: Any) -> None:
        if event.get("channel") != settings.slack_channel_id:
            return
        if event.get("bot_id") or event.get("subtype") or not event.get("user"):
            return
        channel = settings.slack_channel_id
        root_ts = str(event.get("thread_ts") or event["ts"])
        conversation_id = conversation_key(channel, str(event.get("user") or ""), root_ts)
        with locks.for_key(conversation_id):
            handle_message(event, client, channel, root_ts, conversation_id)

    def handle_message(
        event: dict[str, Any],
        client: Any,
        channel: str,
        root_ts: str,
        conversation_id: str,
    ) -> None:
        event_id = f"{event['channel']}:{event['ts']}"
        if receipts.seen(event_id):
            return
        saved = vault.conversation(conversation_id)
        if saved is None:
            saved = vault.conversation(conversation_key(channel, "", root_ts))
        reply = _unified_answer(
            settings,
            vault,
            model,
            driver,
            str(event.get("text") or ""),
            conversation_id,
            event_id=event_id,
            initial_state=ThreadState.from_json(saved),
        )
        if not receipts.reserve(
            event_id,
            conversation_id,
            Reply(
                text=reply.text,
                context=Context(),
                status="handled",
            ),
        ):
            return
        _deliver(
            client,
            vault,
            settings.slack_channel_id,
            reply,
            thread_ts=root_ts,
            conversation_id=conversation_id,
        )
        receipts.sent(event_id)

    print("Graph-only Slack ready: direct Neo4j orders and procurement research.", flush=True)
    try:
        socket: Any = SocketModeHandler(app, app_token)
        socket.start()
    finally:
        driver.close()


def _unified_answer(
    settings: Settings,
    vault: OrderVault,
    model: BaseChatModel,
    driver: Any,
    text: str,
    conversation_id: str,
    *,
    event_id: str | None = None,
    initial_state: ThreadState | None = None,
) -> ItemReply:
    try:
        thread_state = (
            initial_state
            if initial_state is not None
            else ThreadState.from_json(vault.conversation(conversation_id))
        )
        route, state = route_question(model, thread_state, text)
        committed = False
        if route.workflow == "procurement":
            scoped = _ScopedVault(vault, thread_state, state)
            reply = _answer(
                settings,
                scoped,
                model,
                text,
                conversation_id=conversation_id,
                driver=driver,
                event_id=event_id,
                intent=route.intent,
            )
            committed = scoped.committed
        else:
            if route.workflow == "orders":
                answer = order_answer(driver, GraphSettings().database, ACTIVE, state)
            else:
                reader = GraphReader(
                    driver, GraphSettings().database, ACTIVE, demo_aliases(ROOT)
                )
                result = GraphConversation(reader, model).answer(text, thread_state.graph)
                thread_state.graph = result.context
                answer = "Synthetic dependency demo investigation:\n" + result.text
            escaped = slack_text(answer)
            chunks = [escaped[i : i + 2900] for i in range(0, len(escaped), 2900)]
            reply = ItemReply(
                escaped[:3900],
                [
                    {"type": "section", "text": {"type": "plain_text", "text": chunk}}
                    for chunk in chunks[:45]
                ],
                None,
            )
        if not committed:
            thread_state.router = state
            vault.save_conversation(conversation_id, thread_state.model_dump_json())
        return reply
    except Exception as exc:
        logging.getLogger(__name__).exception("Unified Slack request failed")
        return ItemReply(str(exc) or type(exc).__name__, None, None)


def _answer(
    settings: Settings,
    vault: OrderVault,
    model: BaseChatModel,
    text: str,
    *,
    conversation_id: str = "default",
    driver: Any | None = None,
    event_id: str | None = None,
    intent: BuyerIntent | None = None,
) -> ItemReply:
    if not text.strip():
        return ItemReply("Name an item, for example: I need S-66100", None, None)
    try:
        source = load_graph_evidence(driver)
    except Exception as exc:
        logging.getLogger(__name__).exception("Graph evidence lookup failed")
        return ItemReply(str(exc) or type(exc).__name__, None, None)
    reply = reply_to_text(
        vault,
        text,
        model=model,
        today=datetime.now(ZoneInfo(settings.app_timezone)).date(),
        conversation_id=conversation_id,
        embedder=source.embedder,
        source=source,
        event_id=event_id,
        intent=intent,
    )

    return ItemReply(
        f"Graph evidence refreshed {source.refreshed}.\n\n" + reply.text,
        reply.blocks,
        reply.proposal_id,
    )


def conversation_key(channel: str, user: str, thread_ts: str = "commands") -> str:
    return "slack:" + hashlib.sha256(f"{channel}:{user}:{thread_ts}".encode()).hexdigest()


def _deliver(
    client: Any,
    vault: OrderVault,
    channel: str,
    reply: ItemReply,
    *,
    thread_ts: str | None = None,
    conversation_id: str | None = None,
) -> None:
    payload: dict[str, Any] = {"channel": channel, "text": reply.text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    if reply.blocks:
        payload["blocks"] = reply.blocks
    response = client.chat_postMessage(**payload)
    getter = getattr(response, "get", None)
    ts = getter("ts") if callable(getter) else None
    if conversation_id and not thread_ts and isinstance(ts, str):
        saved = vault.conversation(conversation_id)
        if saved:
            vault.save_conversation(conversation_key(channel, "", ts), saved)


def _tokens(settings: Settings) -> tuple[str, str, str]:
    bot = settings.slack_bot_token
    app = settings.slack_app_token
    secret = settings.slack_signing_secret
    if bot is None or app is None or secret is None:
        raise SystemExit("Set SLACK_BOT_TOKEN, SLACK_APP_TOKEN, and SLACK_SIGNING_SECRET in .env.")
    return (
        bot.get_secret_value(),
        app.get_secret_value(),
        secret.get_secret_value(),
    )


if __name__ == "__main__":
    main()
