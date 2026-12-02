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

from datetime import datetime, timedelta, timezone

import pytest

import session_store
from session_store import (
    InMemorySessionStore,
    conversation_key,
    decide,
    get_idle_timeout,
)

TIMEOUT = timedelta(minutes=55)
NOW = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
AGENT = "projects/example-project/locations/us-central1/apps/example-app"


# --- decide() ---


def test_decide_without_record_starts_new_session():
    lease = decide(None, NOW, TIMEOUT)
    assert lease.is_new


def test_decide_reuses_fresh_session():
    record = {"session_id": "s1", "last_activity": NOW - timedelta(minutes=54)}
    lease = decide(record, NOW, TIMEOUT)
    assert (lease.session_id, lease.is_new) == ("s1", False)


def test_decide_starts_new_session_at_idle_timeout():
    record = {"session_id": "s1", "last_activity": NOW - TIMEOUT}
    lease = decide(record, NOW, TIMEOUT)
    assert lease.is_new and lease.session_id != "s1"


# --- helpers ---


def test_conversation_key_is_stable_and_specific():
    key = conversation_key(AGENT, "+15550100001")
    assert key == conversation_key(AGENT, "+15550100001")
    assert key != conversation_key(AGENT, "+15550100002")
    assert key != conversation_key(AGENT + "x", "+15550100001")
    assert "+1555" not in key


def test_idle_timeout_default(monkeypatch):
    monkeypatch.delenv("SESSION_IDLE_TIMEOUT_SECONDS", raising=False)
    assert get_idle_timeout() == timedelta(seconds=3300)


def test_idle_timeout_is_capped_to_ces_cache(monkeypatch):
    monkeypatch.setenv("SESSION_IDLE_TIMEOUT_SECONDS", "7200")
    assert get_idle_timeout() == timedelta(minutes=60)


# --- InMemorySessionStore ---


@pytest.fixture
def clock(monkeypatch):
    current = {"now": NOW}
    monkeypatch.setattr(session_store, "_now", lambda: current["now"])
    return current


@pytest.mark.asyncio
async def test_acquire_reuses_session_within_timeout(clock):
    store = InMemorySessionStore(TIMEOUT)
    first = await store.acquire("k", AGENT)
    clock["now"] = NOW + timedelta(minutes=30)
    second = await store.acquire("k", AGENT)
    assert first.is_new and not second.is_new
    assert first.session_id == second.session_id


@pytest.mark.asyncio
async def test_acquire_refreshes_activity_and_expiry(clock):
    store = InMemorySessionStore(TIMEOUT)
    await store.acquire("k", AGENT)
    clock["now"] = NOW + timedelta(minutes=30)
    await store.acquire("k", AGENT)
    record = store._records["k"]
    assert record["last_activity"] == clock["now"]
    assert record["expire_at"] == clock["now"] + TIMEOUT + timedelta(hours=1)
    assert record["agent_id"] == AGENT


@pytest.mark.asyncio
async def test_acquire_starts_new_session_after_idle(clock):
    store = InMemorySessionStore(TIMEOUT)
    first = await store.acquire("k", AGENT)
    clock["now"] = NOW + timedelta(minutes=56)
    second = await store.acquire("k", AGENT)
    assert second.is_new and second.session_id != first.session_id


@pytest.mark.asyncio
async def test_replace_is_compare_and_set(clock):
    store = InMemorySessionStore(TIMEOUT)
    original = (await store.acquire("k", AGENT)).session_id
    replaced = await store.replace("k", AGENT, original)
    assert replaced != original
    # A second request still holding the old (dead) ID gets the replacement.
    assert await store.replace("k", AGENT, original) == replaced


@pytest.mark.asyncio
async def test_release_only_when_session_matches(clock):
    store = InMemorySessionStore(TIMEOUT)
    session_id = (await store.acquire("k", AGENT)).session_id
    await store.release("k", "some-other-session")
    assert "k" in store._records
    await store.release("k", session_id)
    assert "k" not in store._records
    assert (await store.acquire("k", AGENT)).is_new
