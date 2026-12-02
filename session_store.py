# Copyright 2025 Google LLC

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

#     https://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Tracks the active CES session of each (agent, sender) messaging conversation.

A conversation keeps its CES session until the agent ends it (end_session) or it
has been idle for SESSION_IDLE_TIMEOUT_SECONDS. CES drops session context after
60 minutes of inactivity and does not persist turns sent after that, so the idle
timeout must stay below 60 minutes.
"""

import asyncio
import hashlib
import logging
import os
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from google.cloud import firestore

logger = logging.getLogger(__name__)

# CES keeps session context cached for 60 minutes after the last turn.
CES_SESSION_CACHE_TTL = timedelta(minutes=60)
DEFAULT_IDLE_TIMEOUT_SECONDS = 3300
# Records are kept a little longer than the idle timeout; a Firestore TTL policy
# on the `expire_at` field deletes them afterwards (see README).
RECORD_RETENTION_AFTER_IDLE = timedelta(hours=1)


def conversation_key(agent_id: str, from_number: str) -> str:
    """Non-reversible document ID for a conversation (no raw phone number stored)."""
    return hashlib.sha256(f"{agent_id}|{from_number}".encode()).hexdigest()


def new_session_id() -> str:
    """Returns a new, random CES session ID."""
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class SessionLease:
    """The session to use for a message."""

    session_id: str
    is_new: bool


def decide(record: dict | None, now: datetime, idle_timeout: timedelta) -> SessionLease:
    """Reuses the stored session if it is still fresh, otherwise starts a new one."""
    if record and now - record["last_activity"] < idle_timeout:
        return SessionLease(record["session_id"], is_new=False)
    return SessionLease(new_session_id(), is_new=True)


class SessionStore(ABC):
    """Abstract base class for messaging session stores."""

    def __init__(self, idle_timeout: timedelta):
        self.idle_timeout = idle_timeout

    def _record(self, session_id: str, agent_id: str, now: datetime) -> dict:
        return {
            "session_id": session_id,
            "agent_id": agent_id,
            "last_activity": now,
            "expire_at": now + self.idle_timeout + RECORD_RETENTION_AFTER_IDLE,
        }

    @abstractmethod
    async def acquire(self, key: str, agent_id: str) -> SessionLease:
        """Returns the conversation's active session, starting a new one if needed."""

    @abstractmethod
    async def replace(self, key: str, agent_id: str, dead_session_id: str) -> str:
        """
        Replaces `dead_session_id` with a new session (compare-and-set) and returns
        the live session ID. If another request already replaced it, the session
        stored by that request is returned instead.
        """

    @abstractmethod
    async def release(self, key: str, session_id: str) -> None:
        """Forgets the conversation if it still points to `session_id`."""

    async def warm_up(self) -> None:
        """Opens backend connections ahead of the first message (optional)."""


# --- Firestore Implementation ---


class FirestoreSessionStore(SessionStore):
    """Stores one document per conversation in a Firestore collection."""

    def __init__(self, collection_id: str, idle_timeout: timedelta):
        if not collection_id:
            raise ValueError("Firestore collection_id cannot be empty.")
        super().__init__(idle_timeout)
        self.db = firestore.AsyncClient()
        self.collection = self.db.collection(collection_id)

    async def warm_up(self) -> None:
        # A single read of a non-existent document opens the gRPC channel and
        # fetches credentials, so the first message does not pay for it.
        await self.collection.document("_warmup").get()

    async def acquire(self, key: str, agent_id: str) -> SessionLease:
        doc_ref = self.collection.document(key)

        @firestore.async_transactional
        async def txn(transaction):
            snapshot = await doc_ref.get(transaction=transaction)
            now = _now()
            record = snapshot.to_dict() if snapshot.exists else None
            lease = decide(record, now, self.idle_timeout)
            transaction.set(doc_ref, self._record(lease.session_id, agent_id, now))
            return lease

        return await txn(self.db.transaction())

    async def replace(self, key: str, agent_id: str, dead_session_id: str) -> str:
        doc_ref = self.collection.document(key)

        @firestore.async_transactional
        async def txn(transaction):
            snapshot = await doc_ref.get(transaction=transaction)
            record = snapshot.to_dict() if snapshot.exists else None
            if record and record["session_id"] != dead_session_id:
                return record["session_id"]
            session_id = new_session_id()
            transaction.set(doc_ref, self._record(session_id, agent_id, _now()))
            return session_id

        return await txn(self.db.transaction())

    async def release(self, key: str, session_id: str) -> None:
        doc_ref = self.collection.document(key)

        @firestore.async_transactional
        async def txn(transaction):
            snapshot = await doc_ref.get(transaction=transaction)
            if snapshot.exists and snapshot.get("session_id") == session_id:
                transaction.delete(doc_ref)

        await txn(self.db.transaction())


# --- In-Memory Implementation ---


class InMemorySessionStore(SessionStore):
    """
    Local-development store with the same semantics as the Firestore store.
    NOT correct across Cloud Run instances, workers or restarts.
    """

    def __init__(self, idle_timeout: timedelta):
        super().__init__(idle_timeout)
        self._records: dict[str, dict] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, key: str, agent_id: str) -> SessionLease:
        async with self._lock:
            now = _now()
            lease = decide(self._records.get(key), now, self.idle_timeout)
            self._records[key] = self._record(lease.session_id, agent_id, now)
            return lease

    async def replace(self, key: str, agent_id: str, dead_session_id: str) -> str:
        async with self._lock:
            record = self._records.get(key)
            if record and record["session_id"] != dead_session_id:
                return record["session_id"]
            session_id = new_session_id()
            self._records[key] = self._record(session_id, agent_id, _now())
            return session_id

    async def release(self, key: str, session_id: str) -> None:
        async with self._lock:
            if self._records.get(key, {}).get("session_id") == session_id:
                del self._records[key]


# --- Factory ---


def get_idle_timeout() -> timedelta:
    """Reads SESSION_IDLE_TIMEOUT_SECONDS, capped to the CES session cache TTL."""
    value = timedelta(
        seconds=int(
            os.getenv("SESSION_IDLE_TIMEOUT_SECONDS", DEFAULT_IDLE_TIMEOUT_SECONDS)
        )
    )
    if value > CES_SESSION_CACHE_TTL:
        logger.warning(
            "SESSION_IDLE_TIMEOUT_SECONDS exceeds the 60-minute CES session cache; "
            "capping it to 3600 seconds."
        )
        return CES_SESSION_CACHE_TTL
    return value


_store_instance: SessionStore | None = None


def get_session_store() -> SessionStore:
    """
    Returns the configured session store (cached). Uses Firestore when
    SESSIONS_COLLECTION_ID is set, otherwise an in-memory store.
    """
    global _store_instance
    if _store_instance:
        return _store_instance

    collection_id = os.getenv("SESSIONS_COLLECTION_ID")
    idle_timeout = get_idle_timeout()
    if collection_id:
        logger.info(
            f"Using Firestore collection '{collection_id}' for messaging sessions "
            f"(idle timeout: {idle_timeout})."
        )
        _store_instance = FirestoreSessionStore(collection_id, idle_timeout)
    else:
        logger.warning(
            "SESSIONS_COLLECTION_ID is not set: using an in-memory session store. "
            "Do not use this in production (state is not shared across instances)."
        )
        _store_instance = InMemorySessionStore(idle_timeout)
    return _store_instance
