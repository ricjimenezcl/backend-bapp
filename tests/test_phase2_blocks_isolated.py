"""Isolated SQLite and mock tests; no application configuration or external services."""

import importlib.util
import json
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base, relationship

ROOT = Path(__file__).resolve().parents[1]
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String, default="test@example.invalid")


class Provider(Base):
    __tablename__ = "providers"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"))


class Conversation(Base):
    __tablename__ = "chat_conversations"
    id = Column(Integer, primary_key=True)
    client_id = Column(Integer, ForeignKey("users.id"))
    provider_id = Column(Integer, ForeignKey("providers.id"))
    updated_at = Column(DateTime, default=datetime.utcnow)


class Message(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("chat_conversations.id"))
    sender_id = Column(Integer, ForeignKey("users.id"))
    message_content = Column(String)
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    sender = relationship(User)
    conversation = relationship(Conversation)


class Review(Base):
    __tablename__ = "reviews"
    id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, ForeignKey("providers.id"))


class ServiceProvider(Base):
    __tablename__ = "service_providers"
    id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, ForeignKey("providers.id"))


def module(name, **values):
    result = types.ModuleType(name)
    result.__dict__.update(values)
    return result


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


with patch.dict(sys.modules, {"app.core.database": module("app.core.database", Base=Base)}):
    USER_BLOCK_MODULE = load("phase2_isolated_user_block", "app/models/user_block.py")


class IsolatedBlocks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.modules = patch.dict(sys.modules, {
            "app.core.database": module("app.core.database", Base=Base, get_db_async=lambda: None),
            "app.models.user": module("app.models.user", User=User),
            "app.models.provider": module("app.models.provider", Provider=Provider),
            "app.models.chat": module("app.models.chat", ChatConversation=Conversation, ChatMessage=Message),
            "app.models.user_block": USER_BLOCK_MODULE,
            "app.dependencies": module("app.dependencies", get_current_user=lambda: None),
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.block_module = load("app.services.block_service", "app/services/block_service.py")
        self.chat_module = load("app.services.chat_service", "app/services/chat_service.py")
        self.rest = load("phase2_blocks_rest", "app/api/v1/endpoints/blocks.py")
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.db = self.sessions()
        self.db.add_all([User(id=1), User(id=2), User(id=3), Provider(id=50, user_id=2)])
        await self.db.commit()
        self.blocks = self.block_module.BlockService(self.db)
        self.chat = self.chat_module.ChatService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def test_directed_idempotence_and_validation(self):
        await self.blocks.create(1, 2)
        await self.blocks.create(1, 2)
        self.assertEqual([x['user_id'] for x in await self.blocks.list_own(1)], [2])
        self.assertEqual(await self.blocks.list_own(2), [])
        await self.blocks.remove(2, 1)
        self.assertTrue(await self.blocks.is_blocked(1, 2))
        await self.blocks.create(2, 1)
        await self.blocks.remove(1, 2)
        self.assertTrue(await self.blocks.is_blocked(1, 2))
        await self.blocks.remove(2, 1)
        await self.blocks.remove(2, 1)
        self.assertFalse(await self.blocks.is_blocked(1, 2))
        with self.assertRaises(ValueError):
            await self.blocks.create(1, 1)
        with self.assertRaises(LookupError):
            await self.blocks.create(1, 999)

    async def test_chat_both_directions_existing_history_and_unblock(self):
        conversation = await self.chat.get_or_create_conversation(1, 50)
        conversation_id = conversation.id
        first = await self.chat.send_message(conversation_id, 1, "before")
        first_id = first.id
        await self.blocks.create(2, 1)
        for sender in (1, 2, 3):
            with self.assertRaises(self.block_module.ChatUnavailable):
                await self.chat.send_message(conversation_id, sender, "blocked")
        with self.assertRaises(self.block_module.ChatUnavailable):
            await self.chat.get_or_create_conversation(1, 50)
        messages, total = await self.chat.get_conversation_messages(conversation_id)
        self.assertEqual((total, messages[0].id), (1, first_id))
        await self.blocks.remove(2, 1)
        with self.assertRaises(self.block_module.ChatUnavailable):
            await self.chat.send_message(conversation_id, 3, "outsider")
        second = await self.chat.send_message(conversation_id, 2, "after")
        self.assertEqual(second.sender_id, 2)

    async def test_rest_contract(self):
        from fastapi import HTTPException
        caller = types.SimpleNamespace(id=1)
        self.assertEqual((await self.rest.create_block(2, caller, self.db)).status_code, 204)
        self.assertEqual((await self.rest.create_block(2, caller, self.db)).status_code, 204)
        self.assertEqual([x['user_id'] for x in await self.rest.list_blocks(caller, self.db)], [2])
        with self.assertRaises(HTTPException) as self_error:
            await self.rest.create_block(1, caller, self.db)
        self.assertEqual((self_error.exception.status_code, self_error.exception.detail), (400, {'code': 'SELF_BLOCK'}))
        with self.assertRaises(HTTPException) as absent:
            await self.rest.create_block(999, caller, self.db)
        self.assertEqual((absent.exception.status_code, absent.exception.detail), (404, {'code': 'USER_NOT_FOUND'}))
        self.assertEqual((await self.rest.delete_block(2, caller, self.db)).status_code, 204)
        self.assertEqual((await self.rest.delete_block(999, caller, self.db)).status_code, 204)

    async def test_http_chat_denies_both_directions_and_outsider(self):
        from fastapi import BackgroundTasks, HTTPException
        conversation = await self.chat.get_or_create_conversation(1, 50)
        conversation_id = conversation.id
        await self.blocks.create(2, 1)
        schemas = {name: MagicMock() for name in (
            'ConversationResponse', 'ConversationDetailResponse', 'MessageResponse',
            'MessageCreateRequest', 'ConversationListResponse', 'UserBasicResponse')}
        dependencies = {
            'app.core.database': module('app.core.database', Base=Base, get_db_async=lambda: None, AsyncSessionLocal=self.sessions),
            'app.models.user': module('app.models.user', User=User, UserProfile=User),
            'app.models.provider': module("app.models.provider", Provider=Provider),
            'app.services.content_filter': module('app.services.content_filter', ContentFilterService=MagicMock()),
            'app.services.premium_service': module('app.services.premium_service', PremiumService=MagicMock()),
            'app.infra.redis': module('app.infra.redis', **{name: MagicMock() for name in (
                'get_chat_messages_cache', 'set_chat_messages_cache', 'get_chat_conversations_cache',
                'set_chat_conversations_cache', 'invalidate_chat_cache')}),
            'app.services.notification_dispatcher': module('app.services.notification_dispatcher', NotificationDispatcher=MagicMock()),
            'app.api.websocket.connection_manager': module('app.api.websocket.connection_manager', connection_manager=MagicMock()),
            'app.schemas.chat': module('app.schemas.chat', **schemas),
            'app.core.redis': module('app.core.redis', track_distinct_set_member=MagicMock()),
        }
        # FastAPI examines schema annotations at registration time.
        from pydantic import BaseModel
        class FakeSchema(BaseModel):
            content: str = ''
        dependencies['app.schemas.chat'] = module('app.schemas.chat', **{name: FakeSchema for name in schemas})
        with patch.dict(sys.modules, dependencies):
            http = load('phase2_isolated_http_chat', 'app/api/v1/endpoints/chat.py')
            for sender in (1, 2, 3):
                with self.assertRaises(HTTPException) as error:
                    await http.send_message(conversation_id, FakeSchema(content='blocked'), BackgroundTasks(), types.SimpleNamespace(id=sender), self.db)
                self.assertEqual(error.exception.status_code, 403)
            with self.assertRaises(HTTPException) as error:
                await http.get_or_create_conversation(50, types.SimpleNamespace(id=1), self.db)
            self.assertEqual(error.exception.detail, {'code': 'CHAT_UNAVAILABLE'})
            self.assertEqual((await self.chat.get_conversation_messages(conversation_id))[1], 0)

            # A blocked pair with no existing conversation must not consume contact quota.
            await self.blocks.create(3, 2)
            premium = MagicMock()
            premium.validate_provider_access = AsyncMock()
            http.PremiumService = MagicMock(return_value=premium)
            http.track_distinct_set_member = MagicMock(return_value=(True, 1))
            with self.assertRaises(HTTPException) as error:
                await http.get_or_create_conversation(
                    50, types.SimpleNamespace(id=3, role='CLIENT', is_premium_active=False), self.db
                )
            self.assertEqual(error.exception.detail, {'code': 'CHAT_UNAVAILABLE'})
            premium.validate_provider_access.assert_not_awaited()
            http.track_distinct_set_member.assert_not_called()

    async def test_both_open_sockets_recheck_and_refuse_without_broadcast(self):
        from fastapi import WebSocketDisconnect

        conversation = await self.chat.get_or_create_conversation(1, 50)
        conversation_id = conversation.id
        manager_module = load("phase2_isolated_manager", "app/api/websocket/connection_manager.py")
        manager = manager_module.ConnectionManager()
        manager.broadcast_to_chat_room = AsyncMock()
        manager.broadcast_to_user = AsyncMock()
        services = {
            "app.core.config": module("app.core.config", settings=types.SimpleNamespace(ACCESS_COOKIE_NAME="test")),
            "app.services.content_filter": module("app.services.content_filter", ContentFilterService=MagicMock()),
            "app.services.notification_service": module("app.services.notification_service", NotificationService=MagicMock()),
            "app.api.websocket.connection_manager": module("app.api.websocket.connection_manager", connection_manager=manager),
            "app.infra.pubsub": module("app.infra.pubsub", flush_offline_queue_async=AsyncMock(return_value=[])),
            "app.core.redis": module("app.core.redis", rate_limit=lambda *args: True, cache_get=lambda *args: None),
        }

        class FakeSocket:
            cookies = {}

            def __init__(self, events):
                self.events = list(events)
                self.sent = []

            async def accept(self):
                pass

            async def close(self, **kwargs):
                self.sent.append(kwargs)

            async def send_json(self, payload):
                self.sent.append(payload)

            async def receive_text(self):
                if not self.events:
                    raise WebSocketDisconnect()
                event = self.events.pop(0)
                if event == 'block':
                    async with self_outer.sessions() as other:
                        await self_outer.block_module.BlockService(other).create(2, 1)
                    event = {'type': 'message', 'channel': 'chat', 'conversation_id': conversation_id, 'data': {'content': 'blocked'}}
                return json.dumps(event)

        self_outer = self
        with patch.dict(sys.modules, services):
            ws_module = load("phase2_isolated_websocket", "app/api/v1/endpoints/websocket.py")
            ws_module.verify_ws_token = lambda token: 1
            unified = FakeSocket([{'type': 'join', 'channel': 'chat', 'conversation_id': conversation_id}, 'block'])
            await ws_module.websocket_unified_endpoint(unified, 'test', self.db)
            self.assertTrue(any(x.get('type') == 'joined' for x in unified.sent))
            self.assertTrue(any(x.get('code') == 'CHAT_UNAVAILABLE' for x in unified.sent))
            self.assertEqual(manager.broadcast_to_chat_room.await_count, 0)
            self.assertEqual(manager.broadcast_to_user.await_count, 0)
            await self.blocks.remove(2, 1)
            manager.broadcast_to_chat_room.reset_mock()
            ws_module.verify_ws_token = lambda token: 2
            dedicated = FakeSocket(['block'])
            await ws_module.websocket_chat_endpoint(dedicated, conversation_id, 'test', self.db)
            self.assertTrue(any(x.get('code') == 'CHAT_UNAVAILABLE' for x in dedicated.sent))
            # Only the existing connection-presence event is broadcast.
            self.assertEqual(manager.broadcast_to_chat_room.await_count, 1)
            self.assertEqual(manager.broadcast_to_user.await_count, 0)
            messages, total = await self.chat.get_conversation_messages(conversation_id)
            self.assertEqual(total, 0)

    async def test_report_target_resolution_and_rejection(self):
        from enum import Enum as PyEnum
        from fastapi import HTTPException

        class ReportedEntityType(PyEnum):
            USER = "USER"
            REVIEW = "REVIEW"
            SERVICE = "SERVICE"
            CHAT_MESSAGE = "CHAT_MESSAGE"

        class ReportType(PyEnum):
            HARASSMENT = "HARASSMENT"

        class ReportStatus(PyEnum):
            PENDING = "PENDING"

        class ModerationAction(PyEnum):
            WARNING = "WARNING"

        class ModerationType(PyEnum):
            USER_WARNING = "USER_WARNING"

        report_types = {
            "app.models.report": module("app.models.report",
                Report=MagicMock(), ReportType=ReportType, ReportStatus=ReportStatus,
                ReportedEntityType=ReportedEntityType, ModerationAction=ModerationAction),
            "app.models.moderation_history": module("app.models.moderation_history",
                ModerationHistory=MagicMock(), ModerationType=ModerationType),
            "app.schemas.report": module("app.schemas.report",
                ReportCreate=MagicMock(), ReportResponse=MagicMock(),
                ReportReview=MagicMock(), ReportStatsResponse=MagicMock()),
            "app.models.review": module("app.models.review", Review=Review),
            "app.models.provider": module("app.models.provider", Provider=Provider, ServiceProvider=ServiceProvider),
            "app.models.chat": module("app.models.chat", ChatMessage=Message),
        }

        with patch.dict(sys.modules, report_types):
            report_module = load("phase2_isolated_report_service", "app/services/report_service.py")

        service = report_module.ReportService(AsyncMock())

        def request(entity_type, entity_id, supplied=None):
            return types.SimpleNamespace(
                reported_entity_type=entity_type,
                reported_entity_id=entity_id,
                reported_user_id=supplied,
            )

        def result(value):
            response = MagicMock()
            response.scalar_one_or_none.return_value = value
            return response

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(User(id=2))])
        self.assertEqual(await service._resolve_report_target(1, request(ReportedEntityType.USER, 2, 2)), 2)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(Review(id=10, provider_id=50)), result(2)])
        self.assertEqual(await service._resolve_report_target(1, request(ReportedEntityType.REVIEW, 10, None)), 2)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(ServiceProvider(id=20, provider_id=50)), result(2)])
        self.assertEqual(await service._resolve_report_target(1, request(ReportedEntityType.SERVICE, 20, 2)), 2)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(Message(id=30, conversation_id=7, sender_id=2))])
        self.assertEqual(await service._resolve_report_target(1, request(ReportedEntityType.CHAT_MESSAGE, 30, 2)), 2)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(User(id=1))])
        with self.assertRaises(HTTPException) as own_error:
            await service._resolve_report_target(1, request(ReportedEntityType.USER, 1, 1))
        self.assertEqual(own_error.exception.status_code, 400)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(None)])
        with self.assertRaises(HTTPException) as missing_error:
            await service._resolve_report_target(1, request(ReportedEntityType.USER, 999, None))
        self.assertEqual(missing_error.exception.status_code, 404)

        service.db = AsyncMock()
        service.db.execute = AsyncMock(side_effect=[result(User(id=2))])
        with self.assertRaises(HTTPException) as mismatch_error:
            await service._resolve_report_target(1, request(ReportedEntityType.USER, 2, 3))
        self.assertEqual(mismatch_error.exception.status_code, 400)

    def test_report_stats_route_is_registered_before_dynamic_id(self):
        import ast

        path = ROOT / "app/api/v1/endpoints/reports.py"
        tree = ast.parse(path.read_text(), filename=str(path))
        routes = []
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if not isinstance(func, ast.Attribute) or func.attr not in ("get", "put", "delete", "post"):
                    continue
                if decorator.args:
                    route = ast.literal_eval(decorator.args[0])
                    routes.append((route, node.name, node.lineno))

        stats = [(line, name) for route, name, line in routes if route == "/stats"]
        dynamic = [(line, name) for route, name, line in routes if route == "/{report_id}" and name == "get_report_by_id"]
        self.assertEqual(len(stats), 1)
        self.assertEqual(len(dynamic), 1)
        self.assertLess(stats[0][0], dynamic[0][0])


if __name__ == "__main__":
    unittest.main()