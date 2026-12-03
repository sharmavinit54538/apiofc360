"""Comprehensive tests for OFC360 Connect real-time messaging, idempotency, unread counts, and Redis Pub/Sub."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.exceptions import ConflictException
from app.db.database import get_db_session
from app.main import app
from app.middleware.auth import get_current_user, get_current_user_claims
from app.models.company import Company
from app.models.connect import (
    ConnectChannel,
    ConnectChannelMember,
    ConnectConversation,
    ConnectConversationParticipant,
    ConnectMessage,
    ConnectMessageAttachment,
    ConnectMessageReaction,
    ConnectNotification,
    ConnectSharedFile,
    ConnectUserPresence,
)
from app.models.user import User
from app.models.user.role import UserRole
from app.repositories.connect_repository import ConnectRepository
from app.schemas.connect import SendMessageRequest
from app.services.connect_service import ConnectService
from app.services.connect_ws_manager import ConnectWSManager
from app.utils.jwt import create_access_token, create_refresh_token


COMPANY_A_ID = uuid.UUID("a1111111-1111-4111-8111-111111111111")
COMPANY_B_ID = uuid.UUID("b2222222-2222-4222-8222-222222222222")
USER_A_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
USER_B_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
USER_OUTSIDER_ID = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
USER_COMPANY_B_ID = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")


class MockWebSocket:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.closed = False

    async def send_text(self, text: str) -> None:
        if self.closed:
            raise RuntimeError("WebSocket closed")
        self.sent_messages.append(json.loads(text))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True


@pytest_asyncio.fixture
async def sqlite_session():
    """Real async SQLite database with Connect tables, partial unique indexes, and seeded users."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", use_insertmanyvalues=False)
    tables = [
        Company.__table__,
        User.__table__,
        ConnectConversation.__table__,
        ConnectConversationParticipant.__table__,
        ConnectChannel.__table__,
        ConnectChannelMember.__table__,
        ConnectMessage.__table__,
        ConnectMessageReaction.__table__,
        ConnectMessageAttachment.__table__,
        ConnectNotification.__table__,
        ConnectSharedFile.__table__,
        ConnectUserPresence.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: [t.create(sync_conn, checkfirst=True) for t in tables])

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        session.add_all([
            Company(id=COMPANY_A_ID, name="Acme Corp"),
            Company(id=COMPANY_B_ID, name="Other Corp"),
            User(
                id=USER_A_ID,
                name="Alice",
                email="alice@acme.com",
                phone="9000000001",
                password_hash="hashed",
                role=UserRole.EMPLOYEE,
                company_id=COMPANY_A_ID,
                is_active=True,
                is_deleted=False,
            ),
            User(
                id=USER_B_ID,
                name="Bob",
                email="bob@acme.com",
                phone="9000000002",
                password_hash="hashed",
                role=UserRole.EMPLOYEE,
                company_id=COMPANY_A_ID,
                is_active=True,
                is_deleted=False,
            ),
            User(
                id=USER_OUTSIDER_ID,
                name="Charlie",
                email="charlie@acme.com",
                phone="9000000003",
                password_hash="hashed",
                role=UserRole.EMPLOYEE,
                company_id=COMPANY_A_ID,
                is_active=True,
                is_deleted=False,
            ),
            User(
                id=USER_COMPANY_B_ID,
                name="Mallory",
                email="mallory@other.com",
                phone="9000000004",
                password_hash="hashed",
                role=UserRole.EMPLOYEE,
                company_id=COMPANY_B_ID,
                is_active=True,
                is_deleted=False,
            ),
        ])
        await session.commit()
        yield session

    await engine.dispose()


@pytest.mark.asyncio
async def test_idempotent_create_message_and_conflict_handling(sqlite_session: AsyncSession):
    """Idempotent retry returns canonical row once; conflicting payload raises 409 ConflictException."""
    repo = ConnectRepository(sqlite_session)
    conv, _ = await repo.get_or_create_dm_conversation(COMPANY_A_ID, USER_A_ID, USER_B_ID)

    client_msg_id = str(uuid.uuid4())
    msg1 = await repo.create_message(
        company_id=COMPANY_A_ID,
        sender_id=USER_A_ID,
        conversation_id=conv.id,
        content="Hello Bob",
        client_message_id=client_msg_id,
    )
    assert getattr(msg1, "_idempotent_reused", False) is False

    # Same client_message_id + matching payload -> returns exact same DB row
    msg_retry = await repo.create_message(
        company_id=COMPANY_A_ID,
        sender_id=USER_A_ID,
        conversation_id=conv.id,
        content="Hello Bob",
        client_message_id=client_msg_id,
    )
    assert msg_retry.id == msg1.id
    assert getattr(msg_retry, "_idempotent_reused", False) is True

    # Verify DB only has 1 row
    count_res = await sqlite_session.execute(
        select(func.count(ConnectMessage.id)).where(ConnectMessage.conversation_id == conv.id)
    )
    assert count_res.scalar_one() == 1

    # Conflicting content reusing same client_message_id -> ConflictException (409)
    with pytest.raises(ConflictException) as exc_info:
        await repo.create_message(
            company_id=COMPANY_A_ID,
            sender_id=USER_A_ID,
            conversation_id=conv.id,
            content="Completely different message",
            client_message_id=client_msg_id,
        )
    assert exc_info.value.status_code == 409

    # Different client_message_id with identical content ("Hello Bob") creates a second message cleanly
    msg2 = await repo.create_message(
        company_id=COMPANY_A_ID,
        sender_id=USER_A_ID,
        conversation_id=conv.id,
        content="Hello Bob",
        client_message_id=str(uuid.uuid4()),
    )
    assert msg2.id != msg1.id


@pytest.mark.asyncio
async def test_after_cursor_chronological_and_tenant_scoped(sqlite_session: AsyncSession):
    """after_id cursor returns strictly the next chronological messages and blocks cross-room probing."""
    repo = ConnectRepository(sqlite_session)
    conv1, _ = await repo.get_or_create_dm_conversation(COMPANY_A_ID, USER_A_ID, USER_B_ID)
    conv2, _ = await repo.get_or_create_dm_conversation(COMPANY_A_ID, USER_A_ID, USER_OUTSIDER_ID)

    from datetime import timedelta
    base_time = datetime.now(timezone.utc) - timedelta(seconds=60)
    msgs = []
    for idx in range(1, 6):
        m = await repo.create_message(
            company_id=COMPANY_A_ID,
            sender_id=USER_A_ID,
            conversation_id=conv1.id,
            content=f"msg-{idx}",
            client_message_id=str(uuid.uuid4()),
        )
        m.created_at = base_time + timedelta(seconds=idx)
        sqlite_session.add(m)
        await sqlite_session.commit()
        msgs.append(m)

    # Fetch 2 messages immediately after m2 -> MUST return [msg-3, msg-4], NOT [msg-4, msg-5]
    delta = await repo.get_conversation_messages(
        conversation_id=conv1.id,
        company_id=COMPANY_A_ID,
        after_id=msgs[1].id,
        limit=2,
    )
    assert [m.content for m in delta] == ["msg-3", "msg-4"]

    # Cursor from conv1 used inside conv2 returns empty list (no cross-room leak)
    cross_room = await repo.get_conversation_messages(
        conversation_id=conv2.id,
        company_id=COMPANY_A_ID,
        after_id=msgs[1].id,
        limit=10,
    )
    assert cross_room == []


@pytest.mark.asyncio
async def test_unread_counts_read_sync_and_thread_counts(sqlite_session: AsyncSession):
    """DM & Channel unread counts update accurately on send and clear cleanly on mark read."""
    repo = ConnectRepository(sqlite_session)
    ws_manager = ConnectWSManager()
    ws_b = MockWebSocket()
    await ws_manager.connect(ws_b, USER_B_ID, COMPANY_A_ID)

    user_a = await sqlite_session.get(User, USER_A_ID)
    user_b = await sqlite_session.get(User, USER_B_ID)
    service = ConnectService(sqlite_session, repo=repo, ws_manager=ws_manager)

    conv, _ = await repo.get_or_create_dm_conversation(COMPANY_A_ID, USER_A_ID, USER_B_ID)

    # Alice sends 2 messages -> Bob gets unread_count == 2, Alice gets 0
    m1 = await service.send_conversation_message(
        COMPANY_A_ID, user_a, conv.id, text="First DM", client_message_id=str(uuid.uuid4())
    )
    await service.send_conversation_message(
        COMPANY_A_ID, user_a, conv.id, text="Second DM", client_message_id=str(uuid.uuid4())
    )

    alice_convs = await service.get_conversations(COMPANY_A_ID, USER_A_ID)
    bob_convs = await service.get_conversations(COMPANY_A_ID, USER_B_ID)
    assert alice_convs[0]["unread_count"] == 0
    assert bob_convs[0]["unread_count"] == 2
    assert bob_convs[0]["last_message_preview"] == "Second DM"

    # Bob marks read -> unread clears to 0 & WS receives conversation.read
    await service.mark_conversation_read(COMPANY_A_ID, user_b, conv.id)
    bob_convs_after = await service.get_conversations(COMPANY_A_ID, USER_B_ID)
    assert bob_convs_after[0]["unread_count"] == 0
    assert any(frame.get("event") == "conversation.read" for frame in ws_b.sent_messages)

    # Alice posts thread reply on m1 -> get_conversation_messages returns thread_count == 1
    await service.post_thread_reply(
        COMPANY_A_ID, user_a, m1["id"], text="Thread reply 1", client_message_id=str(uuid.uuid4())
    )
    dm_msgs = await service.get_conversation_messages(COMPANY_A_ID, user_b, conv.id)
    m1_loaded = next(m for m in dm_msgs if m["id"] == m1["id"])
    assert m1_loaded["thread_count"] == 1

    # Private Channel unread count & isolation
    priv_ch = await repo.create_channel(
        COMPANY_A_ID, USER_A_ID, name="Exec", is_private=True, member_ids=[USER_B_ID]
    )
    ws_outsider = MockWebSocket()
    await ws_manager.connect(ws_outsider, USER_OUTSIDER_ID, COMPANY_A_ID)
    ws_b.sent_messages.clear()

    await service.send_channel_message(
        COMPANY_A_ID, user_a, priv_ch.id, text="Secret channel note", client_message_id=str(uuid.uuid4())
    )

    # Bob (member) received message.created via channel recipients delivery; Outsider did NOT
    assert any(
        f.get("event") == "message.created" and f.get("content") == "Secret channel note"
        for f in ws_b.sent_messages
    )
    assert len(ws_outsider.sent_messages) == 0

    bob_channels = await service.get_channels(COMPANY_A_ID, user_b)
    assert bob_channels[0]["unread_count"] == 1
    await service.mark_channel_read(COMPANY_A_ID, user_b, priv_ch.id)
    bob_channels_after = await service.get_channels(COMPANY_A_ID, user_b)
    assert bob_channels_after[0]["unread_count"] == 0


@pytest.mark.asyncio
async def test_commit_then_broadcast_survives_ws_failure(sqlite_session: AsyncSession):
    """A WebSocket/Redis failure after commit must NEVER abort or hide an already-committed message."""
    repo = ConnectRepository(sqlite_session)
    failing_ws = MagicMock(spec=ConnectWSManager)
    failing_ws.send_to_users = AsyncMock(side_effect=RuntimeError("Redis pubsub outage"))
    failing_ws.send_to_channel_recipients = AsyncMock(side_effect=RuntimeError("Redis pubsub outage"))

    user_a = await sqlite_session.get(User, USER_A_ID)
    conv, _ = await repo.get_or_create_dm_conversation(COMPANY_A_ID, USER_A_ID, USER_B_ID)
    service = ConnectService(sqlite_session, repo=repo, ws_manager=failing_ws)

    cid = str(uuid.uuid4())
    result = await service.send_conversation_message(
        COMPANY_A_ID, user_a, conv.id, text="Must succeed despite WS outage", client_message_id=cid
    )
    assert result["content"] == "Must succeed despite WS outage"
    assert result["client_message_id"] == cid

    persisted = await repo.get_conversation_messages(conv.id, COMPANY_A_ID)
    assert len(persisted) == 1
    assert persisted[0].content == "Must succeed despite WS outage"


@pytest.mark.asyncio
async def test_redis_pubsub_cross_worker_relay_and_self_dedup():
    """Events published by worker 1 relay through Redis Pub/Sub to worker 2 without echoing back to worker 1."""
    worker1 = ConnectWSManager()
    worker2 = ConnectWSManager()

    ws_alice = MockWebSocket()
    ws_bob = MockWebSocket()
    await worker1.connect(ws_alice, USER_A_ID, COMPANY_A_ID)
    await worker2.connect(ws_bob, USER_B_ID, COMPANY_A_ID)

    published_frames: list[str] = []

    class FakeRedis:
        async def publish(self, channel: str, msg: str) -> int:
            published_frames.append(msg)
            return 1

    fake_redis_client = MagicMock()
    fake_redis_client.is_connected = True
    fake_redis_client._redis = FakeRedis()

    with patch("app.core.redis_client.redis_client", fake_redis_client):
        await worker1.send_to_users(
            [USER_A_ID, USER_B_ID],
            COMPANY_A_ID,
            "message.created",
            {"id": "msg-x", "content": "Cross-worker delivery"},
        )

    assert len(published_frames) == 1
    assert len(ws_alice.sent_messages) == 1
    assert len(ws_bob.sent_messages) == 0

    # Worker 1 ignores its own origin frame -> Alice keeps exact count 1
    await worker1.handle_pubsub_message(published_frames[0])
    assert len(ws_alice.sent_messages) == 1

    # Worker 2 delivers remote frame to Bob -> Bob receives once
    await worker2.handle_pubsub_message(published_frames[0])
    assert len(ws_bob.sent_messages) == 1
    assert ws_bob.sent_messages[0]["event"] == "message.created"
    assert ws_bob.sent_messages[0]["content"] == "Cross-worker delivery"


def test_attachment_input_accepts_string_file_ids_and_objects():
    """SendMessageRequest accepts both legacy string fileId arrays and AttachmentInput objects."""
    fid = str(uuid.uuid4())
    req_strings = SendMessageRequest.model_validate({
        "content": "See file",
        "attachments": [fid],
        "clientMessageId": "cid-1",
    })
    assert len(req_strings.attachments) == 1
    assert req_strings.attachments[0].fileId == uuid.UUID(fid)
    assert req_strings.attachments[0].fileUrl == f"/api/v1/connect/files/{fid}/download"
    assert req_strings.clientMessageId == "cid-1"

    req_objects = SendMessageRequest.model_validate({
        "content": "See file",
        "attachments": [{
            "fileId": fid,
            "fileName": "report.pdf",
            "fileUrl": f"/api/v1/connect/files/{fid}/download",
            "fileType": "application/pdf",
            "fileSize": 1024,
        }],
    })
    assert req_objects.attachments[0].fileName == "report.pdf"
    assert req_objects.attachments[0].fileSize == 1024


def test_ws_security_refresh_token_subprotocol_and_forbidden_room():
    """WS rejects refresh tokens, negotiates Sec-WebSocket-Protocol bearer subprotocol, and blocks unauthorized rooms."""
    refresh = create_refresh_token(USER_A_ID)
    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect(f"/api/v1/connect/ws?token={refresh}"):
                pass

    access = create_access_token(user_id=USER_A_ID, role="employee", company_id=COMPANY_A_ID)
    with TestClient(app) as client:
        with client.websocket_connect(
            "/api/v1/connect/ws",
            subprotocols=["bearer", access],
        ) as ws:
            assert ws.accepted_subprotocol == "bearer"
            # Mock room authorization denying private/cross-tenant room access
            with patch(
                "app.api.connect._authorize_ws_room_access",
                new_callable=AsyncMock,
                return_value=False,
            ):
                ws.send_json({"event": "join_room", "data": {"room_id": f"channel:{uuid.uuid4()}"}})
                err_frame = ws.receive_json()
                assert err_frame.get("code") == "FORBIDDEN_ROOM"
                assert err_frame.get("success") is False
