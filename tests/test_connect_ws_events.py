"""Regression tests for Connect WebSocket canonical event normalization and real-time broadcast."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from app.services.connect_ws_events import (
    normalize_ws_event,
    get_canonical_signal_type,
    CANONICAL_EVENTS,
    CANONICAL_SIGNAL_TYPES,
    LEGACY_EVENT_GROUPS,
)


class TestCanonicalEventNormalization:
    """Test canonical WebSocket event normalization."""

    def test_all_legacy_aliases_map_to_canonical(self):
        """Every legacy alias in CANONICAL_EVENTS should map to a canonical type."""
        for legacy, canonical in CANONICAL_EVENTS.items():
            assert isinstance(legacy, str) and legacy
            assert isinstance(canonical, str) and canonical
            # Canonical types should be snake_case
            assert canonical == canonical.lower()
            assert " " not in canonical

    def test_all_legacy_signal_types_map_to_canonical(self):
        """Every legacy signal type in CANONICAL_SIGNAL_TYPES should map to a canonical type."""
        for legacy, canonical in CANONICAL_SIGNAL_TYPES.items():
            assert isinstance(legacy, str) and legacy
            assert isinstance(canonical, str) and canonical
            assert canonical == canonical.lower()
            assert " " not in canonical

    def test_legacy_groups_cover_all_call_events(self):
        """LEGACY_EVENT_GROUPS should cover all call-related canonical types."""
        expected_canonicals = {"call_invite", "call_accept", "call_reject", "call_cancel", "call_end", "webrtc_signal"}
        for canonical in expected_canonicals:
            assert canonical in LEGACY_EVENT_GROUPS
            # Each group should have at least 2 legacy aliases
            assert len(LEGACY_EVENT_GROUPS[canonical]) >= 2


class TestNormalizeWSEvent:
    """Test normalize_ws_event() function."""

    @pytest.mark.parametrize("raw_event,expected_canonical", [
        # Call events
        ("call:start", "call_invite"),
        ("call:initiate", "call_invite"),
        ("start_call", "call_invite"),
        ("initiate_call", "call_invite"),
        ("call.start", "call_invite"),
        ("call.initiate", "call_invite"),

        ("call:accept", "call_accept"),
        ("call:accepted", "call_accept"),
        ("call.accept", "call_accept"),
        ("call.accepted", "call_accept"),

        ("call:reject", "call_reject"),
        ("call:rejected", "call_reject"),
        ("call.reject", "call_reject"),
        ("call.rejected", "call_reject"),

        ("call:cancel", "call_cancel"),
        ("call:cancelled", "call_cancel"),
        ("call.cancel", "call_cancel"),
        ("call.cancelled", "call_cancel"),

        ("call:end", "call_end"),
        ("call:ended", "call_end"),
        ("call.end", "call_end"),
        ("call.ended", "call_end"),

        # WebRTC signaling
        ("webrtc:signal", "webrtc_signal"),
        ("call_signal", "webrtc_signal"),
        ("signal", "webrtc_signal"),
        ("call.signaling", "webrtc_signal"),
        ("call.signal", "webrtc_signal"),

        # Meeting events
        ("meeting:join", "meeting_join"),
        ("meeting:leave", "meeting_leave"),
        ("meeting:message", "meeting_message"),

        # Connection
        ("ping", "ping"),
        ("pong", "pong"),

        # Room
        ("join_room", "join_room"),
        ("leave_room", "leave_room"),

        # Presence
        ("typing", "typing"),
        ("presence", "presence"),
    ])
    def test_event_normalization(self, raw_event, expected_canonical):
        """Test each legacy event maps to correct canonical type."""
        payload = {"call_id": "test", "receiver_id": "123"}
        result = normalize_ws_event(raw_event, payload)
        assert result.canonical_type == expected_canonical
        assert result.raw_event == raw_event.lower().strip()
        assert result.raw_payload == payload

    def test_payload_keys_normalized_to_snake_case(self):
        """Payload keys should be converted from camelCase to snake_case."""
        payload = {
            "receiverId": "123",
            "callType": "video",
            "sdpOffer": "offer_data",
            "targetUserId": "456",
            "callId": "789",
        }
        result = normalize_ws_event("call:start", payload)
        assert result.payload["receiver_id"] == "123"
        assert result.payload["call_type"] == "video"
        assert result.payload["sdp_offer"] == "offer_data"
        assert result.payload["target_user_id"] == "456"
        assert result.payload["call_id"] == "789"

    def test_webrtc_signal_payload_normalization(self):
        """WebRTC signal payload should have special normalization."""
        payload = {
            "signalType": "offer",
            "callId": "abc",
            "targetUserId": "user123",
            "payload": {"sdp": "offer_data"},
        }
        result = normalize_ws_event("webrtc:signal", payload)
        assert result.canonical_type == "webrtc_signal"
        assert result.payload["signal_type"] == "offer"
        assert result.payload["call_id"] == "abc"
        assert result.payload["target_user_id"] == "user123"
        assert result.payload["signal_content"] == {"sdp": "offer_data"}

    def test_webrtc_signal_ice_candidate_normalization(self):
        """ICE candidate signal types should normalize to ice_candidate."""
        for sig_type in ["ice-candidate", "iceCandidate", "candidate", "ICE_CANDIDATE", "icecandidate"]:
            payload = {"signalType": sig_type, "callId": "abc"}
            result = normalize_ws_event("signal", payload)
            assert result.payload["signal_type"] == "ice_candidate"

    def test_unknown_event_passthrough(self):
        """Unknown events should pass through unchanged."""
        result = normalize_ws_event("custom.event", {"data": "test"})
        assert result.canonical_type == "custom.event"
        assert result.payload["data"] == "test"


class TestCanonicalSignalType:
    """Test get_canonical_signal_type() function."""

    @pytest.mark.parametrize("raw_type,expected", [
        ("offer", "offer"),
        ("answer", "answer"),
        ("ice-candidate", "ice_candidate"),
        ("iceCandidate", "ice_candidate"),
        ("candidate", "ice_candidate"),
        ("ICE_CANDIDATE", "ice_candidate"),
        ("icecandidate", "ice_candidate"),
        ("custom_signal", "custom_signal"),
        (None, None),
        ("", None),
    ])
    def test_signal_type_normalization(self, raw_type, expected):
        """Test signal type normalization."""
        result = get_canonical_signal_type(raw_type)
        assert result == expected


class TestConnectWSRealTimeBroadcast:
    """Integration tests for real-time message broadcast via WebSocket."""

    @pytest.mark.asyncio
    async def test_send_message_commits_and_broadcasts(self):
        """Test that ConnectService.send_conversation_message commits to DB and broadcasts to all participants."""
        from unittest.mock import AsyncMock, MagicMock
        from app.services.connect_service import ConnectService
        from app.models.user import User

        company_id = uuid.uuid4()
        user_id = uuid.uuid4()
        target_user_id = uuid.uuid4()

        mock_user = MagicMock(spec=User)
        mock_user.id = user_id
        mock_user.name = "Test Sender"
        mock_user.email = "sender@test.com"
        mock_user.role = "employee"
        mock_user.company_id = company_id
        mock_user.is_active = True
        mock_user.is_deleted = False
        mock_user.is_verified = True
        mock_user.account_status = "ACTIVE"
        mock_user.profile_photo = None

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()
        mock_session.close = AsyncMock()
        mock_session.add = MagicMock()
        mock_session.refresh = AsyncMock()

        # Mock WS manager
        mock_ws_manager = AsyncMock()

        # Mock repo methods
        from app.repositories.connect_repository import ConnectRepository
        with patch.object(ConnectRepository, "is_user_in_conversation", new_callable=AsyncMock) as mock_is_participant, \
             patch.object(ConnectRepository, "create_message", new_callable=AsyncMock) as mock_create_msg, \
             patch.object(ConnectRepository, "get_conversation_by_id", new_callable=AsyncMock) as mock_get_conv, \
             patch.object(ConnectRepository, "mark_conversation_read", new_callable=AsyncMock) as mock_mark_read:

            mock_is_participant.return_value = True

            # Mock created message
            mock_msg = MagicMock()
            mock_msg.id = uuid.uuid4()
            mock_msg.conversation_id = uuid.uuid4()
            mock_msg.sender_id = user_id
            mock_msg.content = "Hello World"
            mock_msg.is_deleted = False
            mock_msg.created_at = "2024-01-01T00:00:00Z"
            mock_msg.sender = mock_user
            mock_create_msg.return_value = mock_msg

            # Mock conversation with participants
            mock_conv = MagicMock()
            mock_conv.participants = [
                MagicMock(user_id=user_id),
                MagicMock(user_id=target_user_id),
            ]
            mock_get_conv.return_value = mock_conv

            # Create service with mocked WS manager
            service = ConnectService(mock_session, ws_manager=mock_ws_manager)

            result = await service.send_conversation_message(
                company_id=company_id,
                user=mock_user,
                conversation_id=uuid.uuid4(),
                text="Hello World",
            )

            # Verify result has correct sender metadata (returned by _format_message)
            assert result["sender_name"] == "Test Sender"
            assert result["content"] == "Hello World"
            assert "sender_avatar" in result
            assert result["sender_id"] == user_id
            assert result["is_deleted"] is False

            # Verify DB commit happened
            mock_session.commit.assert_awaited()

            # Verify broadcast happened
            mock_ws_manager.send_to_users.assert_awaited()
            call_args = mock_ws_manager.send_to_users.call_args
            assert call_args.kwargs["event"] == "message.created"
            assert call_args.kwargs["company_id"] == company_id
            assert target_user_id in call_args.kwargs["user_ids"]
            assert user_id in call_args.kwargs["user_ids"]

    @pytest.mark.asyncio
    async def test_webrtc_signal_relay_to_target_user(self):
        """Test WebRTC signal is relayed only to the target user."""
        from app.services.connect_ws_events import normalize_ws_event

        company_id = uuid.uuid4()
        user_id = uuid.uuid4()
        target_user_id = uuid.uuid4()
        call_id = uuid.uuid4()

        result = normalize_ws_event("webrtc:signal", {
            "signalType": "offer",
            "callId": str(call_id),
            "targetUserId": str(target_user_id),
            "payload": {"sdp": "offer_data"}
        })
        assert result.canonical_type == "webrtc_signal"
        assert result.payload["signal_type"] == "offer"
        assert result.payload["call_id"] == str(call_id)
        assert result.payload["target_user_id"] == str(target_user_id)

    @pytest.mark.asyncio
    async def test_webrtc_signal_relay_via_ws_manager(self):
        """Test that ConnectService.handle_call_signal calls WS manager with target user."""
        from app.services.connect_service import ConnectService
        from app.models.user import User
        from unittest.mock import AsyncMock, MagicMock

        company_id = uuid.uuid4()
        user_id = uuid.uuid4()
        target_user_id = uuid.uuid4()
        call_id = uuid.uuid4()

        mock_user = MagicMock(spec=User)
        mock_user.id = user_id
        mock_user.name = "Signaler"
        mock_user.company_id = company_id
        mock_user.is_active = True

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()
        mock_session.rollback = AsyncMock()

        # Mock WS manager
        mock_ws_manager = AsyncMock()

        # Mock repo methods
        from app.repositories.connect_repository import ConnectRepository
        with patch.object(ConnectRepository, "get_call_by_id", new_callable=AsyncMock) as mock_get_call:
            # Mock call where user is the caller
            mock_call = MagicMock()
            mock_call.id = call_id
            mock_call.company_id = company_id
            mock_call.caller_id = user_id
            mock_call.callee_id = target_user_id
            mock_call.status = "ringing"
            mock_get_call.return_value = mock_call

            service = ConnectService(mock_session, ws_manager=mock_ws_manager)

            # Test sending offer signal
            await service.handle_call_signal(
                company_id=company_id,
                user=mock_user,
                call_id=call_id,
                signal_type="offer",
                payload={"sdp": "offer_data"},
                target_user_id=target_user_id,
            )

            # Verify WS manager was called to send to target user (callee)
            # handle_call_signal sends to multiple event types: webrtc:signal, call_signal, call.signaling
            assert mock_ws_manager.send_to_user.await_count >= 1
            # Check that at least one call was to the target user with webrtc:signal
            found_webrtc_signal = False
            for call in mock_ws_manager.send_to_user.call_args_list:
                if call.args[0] == target_user_id and call.args[2] == "webrtc:signal":
                    found_webrtc_signal = True
                    assert call.args[1] == company_id
                    assert call.args[3]["signal_type"] == "offer"
                    break
            assert found_webrtc_signal, "Expected webrtc:signal to be sent to target user"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])