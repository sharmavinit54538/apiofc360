"""Canonical WebSocket Event Normalizer for OFC360 Connect.

Maps all legacy event aliases to a clean canonical event schema.
"""

from __future__ import annotations

from typing import Any
from dataclasses import dataclass
import uuid


@dataclass
class NormalizedWSEvent:
    """Normalized WebSocket event with canonical type and payload."""
    canonical_type: str
    payload: dict[str, Any]
    raw_event: str
    raw_payload: dict[str, Any]


# Canonical event type mappings
# All legacy aliases map to these canonical types
CANONICAL_EVENTS = {
    # Connection management
    "ping": "ping",
    "pong": "pong",
    
    # Room management
    "join_room": "join_room",
    "leave_room": "leave_room",
    
    # Presence & typing
    "typing": "typing",
    "presence": "presence",
    
    # Messaging
    "message.created": "message_created",
    "message.updated": "message_updated",
    "message.deleted": "message_deleted",
    "message.read": "message_read",
    "message.reaction": "message_reaction",
    "message.pin": "message_pin",
    
    # Thread
    "thread.reply": "thread_reply",
    
    # Calls & WebRTC (canonical types)
    "call:start": "call_invite",
    "call:initiate": "call_invite",
    "start_call": "call_invite",
    "initiate_call": "call_invite",
    "call.start": "call_invite",
    "call.initiate": "call_invite",
    
    "call:accept": "call_accept",
    "call:accepted": "call_accept",
    "call.accept": "call_accept",
    "call.accepted": "call_accept",
    
    "call:reject": "call_reject",
    "call:rejected": "call_reject",
    "call.reject": "call_reject",
    "call.rejected": "call_reject",
    
    "call:cancel": "call_cancel",
    "call:cancelled": "call_cancel",
    "call.cancel": "call_cancel",
    "call.cancelled": "call_cancel",
    
    "call:end": "call_end",
    "call:ended": "call_end",
    "call.end": "call_end",
    "call.ended": "call_end",
    
    # WebRTC Signaling
    "webrtc:signal": "webrtc_signal",
    "call_signal": "webrtc_signal",
    "signal": "webrtc_signal",
    "call.signaling": "webrtc_signal",
    "call.signal": "webrtc_signal",
    
    # Meeting events
    "meeting:join": "meeting_join",
    "meeting:leave": "meeting_leave",
    "meeting:message": "meeting_message",
}

# Canonical signal types for WebRTC
CANONICAL_SIGNAL_TYPES = {
    "offer": "offer",
    "answer": "answer",
    "ice-candidate": "ice_candidate",
    "candidate": "ice_candidate",
    "ice_candidate": "ice_candidate",
    "iceCandidate": "ice_candidate",
    "icecandidate": "ice_candidate",
}


def normalize_ws_event(event: str, payload: dict[str, Any]) -> NormalizedWSEvent:
    """
    Normalize a WebSocket event to its canonical form.
    
    Args:
        event: Raw event string from client
        payload: Raw payload dict from client
        
    Returns:
        NormalizedWSEvent with canonical_type, normalized payload, and original values
    """
    raw_event = str(event).strip().lower()
    canonical_type = CANONICAL_EVENTS.get(raw_event, raw_event)
    
    # Normalize payload keys to snake_case
    normalized_payload = {}
    for key, value in payload.items():
        # Convert camelCase to snake_case
        snake_key = _camel_to_snake(key)
        normalized_payload[snake_key] = value
    
    # Special handling for WebRTC signals
    if canonical_type == "webrtc_signal":
        normalized_payload = _normalize_webrtc_signal(normalized_payload)
    
    return NormalizedWSEvent(
        canonical_type=canonical_type,
        payload=normalized_payload,
        raw_event=raw_event,
        raw_payload=payload,
    )


def _normalize_webrtc_signal(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize WebRTC signal payload to canonical form."""
    # Handle signal type
    sig_type = payload.get("signal_type") or payload.get("type") or ""
    if sig_type:
        payload["signal_type"] = CANONICAL_SIGNAL_TYPES.get(str(sig_type).lower(), str(sig_type).lower())
    
    # Handle target user ID
    if "target_user_id" not in payload and "targetuserid" in payload:
        payload["target_user_id"] = payload.pop("targetuserid")
    elif "recipient_id" not in payload and "recipientid" in payload:
        payload["recipient_id"] = payload.pop("recipientid")
    
    # Handle call ID
    if "call_id" not in payload and "callid" in payload:
        payload["call_id"] = payload.pop("callid")
    
    # Normalize signal content
    if "signal_content" not in payload:
        if "payload" in payload and isinstance(payload["payload"], dict):
            payload["signal_content"] = payload["payload"]
        elif "signal" in payload and isinstance(payload["signal"], dict):
            payload["signal_content"] = payload["signal"]
    
    return payload


def _camel_to_snake(name: str) -> str:
    """Convert camelCase/PascalCase to snake_case."""
    import re
    s1 = re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1).lower()


def get_canonical_signal_type(raw_type: str | None) -> str | None:
    """Get canonical signal type from raw type string."""
    if not raw_type:
        return None
    return CANONICAL_SIGNAL_TYPES.get(str(raw_type).lower(), str(raw_type).lower())


# Legacy event groups for backward compatibility documentation
LEGACY_EVENT_GROUPS = {
    "call_invite": [
        "call:start", "call:initiate", "start_call", "initiate_call", 
        "call.start", "call.initiate"
    ],
    "call_accept": [
        "call:accept", "call:accepted", "call.accept", "call.accepted"
    ],
    "call_reject": [
        "call:reject", "call:rejected", "call.reject", "call.rejected"
    ],
    "call_cancel": [
        "call:cancel", "call:cancelled", "call.cancel", "call.cancelled"
    ],
    "call_end": [
        "call:end", "call:ended", "call.end", "call.ended"
    ],
    "webrtc_signal": [
        "webrtc:signal", "call_signal", "signal", "call.signaling", "call.signal"
    ],
}