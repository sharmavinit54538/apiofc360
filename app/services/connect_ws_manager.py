"""WebSocket Connection Manager for OFC360 Connect with Redis Pub/Sub multi-worker fanout."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
import json
import logging
import random
from typing import Any, Iterable
import uuid

from fastapi import WebSocket

logger = logging.getLogger(__name__)

CONNECT_WS_PUBSUB_CHANNEL = "ofc360:connect:ws:events"
WS_RECONNECT_BASE_SECONDS = 0.5
WS_RECONNECT_MAX_SECONDS = 30.0


def compute_reconnect_backoff_seconds(
    attempt: int,
    base: float = WS_RECONNECT_BASE_SECONDS,
    cap: float = WS_RECONNECT_MAX_SECONDS,
) -> float:
    """Compute bounded exponential backoff delay with full jitter."""
    exp_delay = min(cap, base * (2 ** max(0, min(attempt, 10))))
    return random.uniform(0.0, exp_delay)


def _normalize_uuid(val: Any) -> uuid.UUID | None:
    """Normalize input into a valid uuid.UUID or return None."""
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val).strip())
    except (ValueError, AttributeError):
        return None


class ConnectWSManager:
    """Manages active WebSocket connections by user, tenant, and room with Redis Pub/Sub fanout."""

    def __init__(self) -> None:
        # Map: user_id (uuid.UUID) -> set of active WebSockets
        self.active_user_connections: dict[uuid.UUID, set[WebSocket]] = {}
        # Map: user_id (uuid.UUID) -> company_id (uuid.UUID)
        self.user_tenants: dict[uuid.UUID, uuid.UUID] = {}
        # Map: room_id -> set of user_ids
        self.room_members: dict[str, set[uuid.UUID]] = {}
        # Map: WebSocket -> user_id
        self.socket_user_map: dict[WebSocket, uuid.UUID] = {}
        self._lock = asyncio.Lock()
        self._instance_id = uuid.uuid4().hex
        self._redis_listener_task: asyncio.Task[None] | None = None
        self._pubsub: Any = None

    def is_online(self, user_id: uuid.UUID | str) -> bool:
        """Check if a specific user has at least one active WebSocket connection."""
        uid = _normalize_uuid(user_id)
        if not uid:
            return False
        sockets = self.active_user_connections.get(uid)
        return bool(sockets and len(sockets) > 0)

    def get_active_socket_count(self, user_id: uuid.UUID | str) -> int:
        """Return the number of active WebSocket connections for a user."""
        uid = _normalize_uuid(user_id)
        if not uid:
            return 0
        return len(self.active_user_connections.get(uid, set()))

    async def connect(
        self,
        websocket: WebSocket,
        user_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
    ) -> None:
        """Register an accepted WebSocket connection."""
        uid = _normalize_uuid(user_id)
        cid = _normalize_uuid(company_id)
        if not uid or not cid:
            logger.warning(
                "Rejecting WebSocket connection registration due to invalid UUIDs: user=%s company=%s",
                user_id,
                company_id,
            )
            return

        async with self._lock:
            if uid not in self.active_user_connections:
                self.active_user_connections[uid] = set()
            self.active_user_connections[uid].add(websocket)
            self.user_tenants[uid] = cid
            self.socket_user_map[websocket] = uid

        logger.info(
            "WEBSOCKET_CONNECTED | user_id=%s company_id=%s user_sockets=%d total_sockets=%d",
            uid,
            cid,
            len(self.active_user_connections.get(uid, set())),
            len(self.socket_user_map),
        )

    async def disconnect(self, websocket: WebSocket) -> None:
        """Unregister a disconnected WebSocket and maintain other active sockets for the user."""
        uid: uuid.UUID | None = None
        remaining_count = 0
        async with self._lock:
            uid = self.socket_user_map.pop(websocket, None)
            if uid and uid in self.active_user_connections:
                self.active_user_connections[uid].discard(websocket)
                remaining_count = len(self.active_user_connections[uid])
                if remaining_count == 0:
                    del self.active_user_connections[uid]
                    self.user_tenants.pop(uid, None)
                    empty_rooms: list[str] = []
                    for room_id, members in self.room_members.items():
                        members.discard(uid)
                        if not members:
                            empty_rooms.append(room_id)
                    for room_id in empty_rooms:
                        del self.room_members[room_id]

        if uid:
            logger.info(
                "WEBSOCKET_DISCONNECTED | user_id=%s remaining_user_sockets=%d total_sockets=%d",
                uid,
                remaining_count,
                len(self.socket_user_map),
            )

    async def join_room(self, user_id: uuid.UUID | str, room_id: str) -> None:
        """Add user to a room (e.g. channel:123 or meeting:456)."""
        uid = _normalize_uuid(user_id)
        if not uid or not room_id:
            return
        async with self._lock:
            if room_id not in self.room_members:
                self.room_members[room_id] = set()
            self.room_members[room_id].add(uid)

    async def leave_room(self, user_id: uuid.UUID | str, room_id: str) -> None:
        """Remove user from a room."""
        uid = _normalize_uuid(user_id)
        if not uid or not room_id:
            return
        async with self._lock:
            if room_id in self.room_members:
                self.room_members[room_id].discard(uid)
                if not self.room_members[room_id]:
                    del self.room_members[room_id]

    @staticmethod
    def _build_serialized_payload(event: str, data: Any) -> str:
        """Build dual-compatible JSON frame for root-level fields and nested `data`."""
        iso_timestamp = datetime.utcnow().isoformat()
        payload: dict[str, Any] = {
            "type": event,
            "event": event,
            "timestamp": iso_timestamp,
        }

        if isinstance(data, dict):
            for k, v in data.items():
                if k not in payload:
                    payload[k] = v
            payload["data"] = data
        else:
            payload["data"] = data

        return json.dumps(payload, default=str)

    async def _deliver_local_to_user(
        self,
        user_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
    ) -> int:
        """Deliver event to all locally connected WebSockets for a single user."""
        uid = _normalize_uuid(user_id)
        cid = _normalize_uuid(company_id)
        if not uid or not cid:
            return 0

        target_company = self.user_tenants.get(uid)
        if target_company and target_company != cid:
            logger.warning(
                "Prevented cross-tenant WebSocket message: sender_tenant=%s target_tenant=%s target_user=%s",
                cid,
                target_company,
                uid,
            )
            return 0

        sockets = list(self.active_user_connections.get(uid, set()))
        if not sockets:
            return 0

        raw_msg = self._build_serialized_payload(event, data)

        dead_sockets: list[WebSocket] = []
        success_count = 0

        for ws in sockets:
            try:
                await ws.send_text(raw_msg)
                success_count += 1
            except Exception as e:
                logger.debug("Failed sending to websocket for user %s: %s", uid, e)
                dead_sockets.append(ws)

        if dead_sockets:
            for ws in dead_sockets:
                await self.disconnect(ws)

        if success_count > 0 and event.startswith("call:"):
            logger.info("CALL_DELIVERED | user_id=%s event=%s delivered_sockets=%d", uid, event, success_count)

        return success_count

    async def _deliver_local_to_users(
        self,
        user_ids: Iterable[uuid.UUID | str],
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> int:
        cid = _normalize_uuid(company_id)
        ex_uid = _normalize_uuid(exclude_user_id) if exclude_user_id else None
        if not cid:
            return 0

        seen: set[uuid.UUID] = set()
        tasks = []
        for raw_uid in user_ids:
            uid = _normalize_uuid(raw_uid)
            if not uid or uid in seen or (ex_uid and uid == ex_uid):
                continue
            seen.add(uid)
            tasks.append(self._deliver_local_to_user(uid, cid, event, data))

        if not tasks:
            return 0
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return sum(r for r in results if isinstance(r, int))

    async def _deliver_local_to_room(
        self,
        room_id: str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> int:
        members = self.room_members.get(room_id, set())
        if not members:
            return 0
        return await self._deliver_local_to_users(
            list(members),
            company_id,
            event,
            data,
            exclude_user_id=exclude_user_id,
        )

    async def _deliver_local_to_tenant(
        self,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> int:
        cid = _normalize_uuid(company_id)
        ex_uid = _normalize_uuid(exclude_user_id) if exclude_user_id else None
        if not cid:
            return 0

        target_users = [
            uid
            for uid, target_cid in list(self.user_tenants.items())
            if target_cid == cid and (ex_uid is None or uid != ex_uid)
        ]
        return await self._deliver_local_to_users(target_users, cid, event, data)

    async def _deliver_local_to_channel_recipients(
        self,
        channel_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        is_private: bool = False,
        member_user_ids: Iterable[uuid.UUID | str] | None = None,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> int:
        cid = _normalize_uuid(company_id)
        chan_uid = _normalize_uuid(channel_id)
        if not cid or not chan_uid:
            return 0

        room_id = f"channel:{chan_uid}"
        if is_private:
            recipients: set[uuid.UUID] = set(self.room_members.get(room_id, set()))
            for uid in member_user_ids or ():
                norm_uid = _normalize_uuid(uid)
                if norm_uid:
                    recipients.add(norm_uid)
            return await self._deliver_local_to_users(
                recipients,
                cid,
                event,
                data,
                exclude_user_id=exclude_user_id,
            )

        # Public channel: deliver once per connected user in the tenant (including sidebar listeners)
        return await self._deliver_local_to_tenant(
            cid,
            event,
            data,
            exclude_user_id=exclude_user_id,
        )

    async def _publish_pubsub(
        self,
        target: str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        *,
        user_id: uuid.UUID | str | None = None,
        user_ids: Iterable[uuid.UUID | str] | None = None,
        room_id: str | None = None,
        channel_id: uuid.UUID | str | None = None,
        is_private: bool = False,
        member_user_ids: Iterable[uuid.UUID | str] | None = None,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> bool:
        """Publish event across worker instances via Redis Pub/Sub when Redis is connected."""
        try:
            from app.core.redis_client import redis_client
        except Exception:
            return False

        if not redis_client.is_connected or redis_client._redis is None:
            return False

        envelope: dict[str, Any] = {
            "origin": self._instance_id,
            "target": target,
            "company_id": str(company_id),
            "event": event,
            "data": data,
        }
        if user_id is not None:
            envelope["user_id"] = str(user_id)
        if user_ids is not None:
            envelope["user_ids"] = [str(u) for u in user_ids]
        if room_id is not None:
            envelope["room_id"] = room_id
        if channel_id is not None:
            envelope["channel_id"] = str(channel_id)
        if is_private:
            envelope["is_private"] = True
        if member_user_ids is not None:
            envelope["member_user_ids"] = [str(u) for u in member_user_ids]
        if exclude_user_id is not None:
            envelope["exclude_user_id"] = str(exclude_user_id)

        try:
            await redis_client._redis.publish(
                CONNECT_WS_PUBSUB_CHANNEL,
                json.dumps(envelope, default=str),
            )
            return True
        except Exception as exc:
            logger.warning("Redis WS Pub/Sub publish failed (local delivery kept): %s", exc)
            return False

    async def handle_pubsub_message(self, raw_payload: str | bytes) -> None:
        """Process a Pub/Sub envelope received from another backend worker."""
        try:
            text = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            envelope = json.loads(text)
        except Exception:
            logger.debug("Ignoring malformed WS Pub/Sub message")
            return

        if not isinstance(envelope, dict):
            return
        if envelope.get("origin") == self._instance_id:
            return

        target = envelope.get("target")
        company_id = envelope.get("company_id")
        event = envelope.get("event")
        data = envelope.get("data")
        exclude_user_id = envelope.get("exclude_user_id")
        if not target or not company_id or not event:
            return

        if target == "user":
            await self._deliver_local_to_user(envelope.get("user_id"), company_id, event, data)
        elif target == "users":
            await self._deliver_local_to_users(
                envelope.get("user_ids") or [],
                company_id,
                event,
                data,
                exclude_user_id=exclude_user_id,
            )
        elif target == "room":
            room_id = envelope.get("room_id")
            if room_id:
                await self._deliver_local_to_room(
                    room_id,
                    company_id,
                    event,
                    data,
                    exclude_user_id=exclude_user_id,
                )
        elif target == "tenant":
            await self._deliver_local_to_tenant(
                company_id,
                event,
                data,
                exclude_user_id=exclude_user_id,
            )
        elif target == "channel_recipients":
            await self._deliver_local_to_channel_recipients(
                envelope.get("channel_id"),
                company_id,
                event,
                data,
                is_private=bool(envelope.get("is_private", False)),
                member_user_ids=envelope.get("member_user_ids") or [],
                exclude_user_id=exclude_user_id,
            )

    async def _redis_pubsub_loop(self) -> None:
        """Background listener subscribing to Redis WS Pub/Sub channel with bounded backoff + jitter."""
        from app.core.redis_client import redis_client

        attempt = 0
        while True:
            if not redis_client.is_connected or redis_client._redis is None:
                delay = compute_reconnect_backoff_seconds(attempt)
                attempt += 1
                await asyncio.sleep(delay)
                continue

            pubsub = None
            try:
                pubsub = redis_client._redis.pubsub()
                self._pubsub = pubsub
                await pubsub.subscribe(CONNECT_WS_PUBSUB_CHANNEL)
                logger.info("ConnectWSManager Redis Pub/Sub listener subscribed to %s", CONNECT_WS_PUBSUB_CHANNEL)
                attempt = 0

                while True:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg and msg.get("type") == "message":
                        await self.handle_pubsub_message(msg.get("data"))
                    else:
                        await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                logger.info("ConnectWSManager Redis Pub/Sub listener stopped.")
                raise
            except Exception as exc:
                delay = compute_reconnect_backoff_seconds(attempt)
                attempt += 1
                logger.warning(
                    "ConnectWSManager Redis Pub/Sub loop interrupted (%s); reconnecting in %.2fs (attempt=%d)",
                    exc,
                    delay,
                    attempt,
                )
                await asyncio.sleep(delay)
            finally:
                self._pubsub = None
                if pubsub is not None:
                    with contextlib.suppress(Exception):
                        await pubsub.unsubscribe(CONNECT_WS_PUBSUB_CHANNEL)
                    with contextlib.suppress(Exception):
                        await pubsub.close()

    async def start_redis_listener(self) -> None:
        """Start background Redis Pub/Sub subscriber if Redis is connected and loop is not running."""
        if self._redis_listener_task and not self._redis_listener_task.done():
            return
        try:
            from app.core.redis_client import redis_client
        except Exception:
            return
        if not redis_client.is_connected or redis_client._redis is None:
            logger.info("ConnectWSManager running in single-worker in-memory mode (Redis not connected).")
            return
        self._redis_listener_task = asyncio.create_task(self._redis_pubsub_loop(), name="connect-ws-redis-pubsub")

    async def stop_redis_listener(self) -> None:
        """Stop background Redis Pub/Sub subscriber cleanly."""
        task = self._redis_listener_task
        self._redis_listener_task = None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def send_to_user(
        self,
        user_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
    ) -> int:
        """Send a real-time event to all active sockets of a user across local & remote workers."""
        uid = _normalize_uuid(user_id)
        cid = _normalize_uuid(company_id)
        if not uid or not cid:
            logger.warning("send_to_user aborted: invalid user_id=%s or company_id=%s", user_id, company_id)
            return 0

        success_count = await self._deliver_local_to_user(uid, cid, event, data)
        published = await self._publish_pubsub("user", cid, event, data, user_id=uid)

        if success_count == 0 and not published and event.startswith("call:"):
            logger.info("CALL_INCOMING_DELIVERY_FAILED | user_offline | user_id=%s event=%s", uid, event)

        return success_count

    async def send_to_users(
        self,
        user_ids: Iterable[uuid.UUID | str],
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> int:
        """Send a real-time event once per unique user across local & remote workers."""
        cid = _normalize_uuid(company_id)
        if not cid:
            return 0
        normalized_ids = [uid for uid in (_normalize_uuid(u) for u in user_ids) if uid is not None]
        if not normalized_ids:
            return 0

        count = await self._deliver_local_to_users(
            normalized_ids,
            cid,
            event,
            data,
            exclude_user_id=exclude_user_id,
        )
        await self._publish_pubsub(
            "users",
            cid,
            event,
            data,
            user_ids=normalized_ids,
            exclude_user_id=exclude_user_id,
        )
        return count

    async def send_to_room(
        self,
        room_id: str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> None:
        """Broadcast an event to all users subscribed to a room across local & remote workers."""
        cid = _normalize_uuid(company_id)
        if not cid or not room_id:
            return

        await self._deliver_local_to_room(room_id, cid, event, data, exclude_user_id=exclude_user_id)
        await self._publish_pubsub(
            "room",
            cid,
            event,
            data,
            room_id=room_id,
            exclude_user_id=exclude_user_id,
        )

    async def send_to_channel_recipients(
        self,
        channel_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        is_private: bool = False,
        member_user_ids: Iterable[uuid.UUID | str] | None = None,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> None:
        """Deliver channel events to authorized channel recipients & sidebar listeners across workers."""
        cid = _normalize_uuid(company_id)
        chan_uid = _normalize_uuid(channel_id)
        if not cid or not chan_uid:
            return

        norm_members = [uid for uid in (_normalize_uuid(u) for u in (member_user_ids or ())) if uid is not None]
        await self._deliver_local_to_channel_recipients(
            chan_uid,
            cid,
            event,
            data,
            is_private=is_private,
            member_user_ids=norm_members,
            exclude_user_id=exclude_user_id,
        )
        await self._publish_pubsub(
            "channel_recipients",
            cid,
            event,
            data,
            channel_id=chan_uid,
            is_private=is_private,
            member_user_ids=norm_members,
            exclude_user_id=exclude_user_id,
        )

    async def broadcast_to_tenant(
        self,
        company_id: uuid.UUID | str,
        event: str,
        data: Any,
        exclude_user_id: uuid.UUID | str | None = None,
    ) -> None:
        """Broadcast an event to all connected users in a company across local & remote workers."""
        cid = _normalize_uuid(company_id)
        if not cid:
            return

        await self._deliver_local_to_tenant(cid, event, data, exclude_user_id=exclude_user_id)
        await self._publish_pubsub(
            "tenant",
            cid,
            event,
            data,
            exclude_user_id=exclude_user_id,
        )


# Singleton instance provider
_ws_manager = ConnectWSManager()


def get_connect_ws_manager() -> ConnectWSManager:
    """Dependency provider for ConnectWSManager."""
    return _ws_manager
