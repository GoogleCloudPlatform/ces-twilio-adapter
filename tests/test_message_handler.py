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

import json
from datetime import timedelta

import pytest

import message_handler
from message_handler import SessionAlreadyEndedError
from session_store import InMemorySessionStore, conversation_key

AGENT = "projects/example-project/locations/us-central1/apps/example-app"
FROM = "+15550100001"
FORWARD_KWARGS = {
    "message_body": "Hello",
    "auth_token": "token",
    "environment": "prod",
}

SESSION_ALREADY_ENDED_BODY = {
    "error": {
        "code": 400,
        "message": "Session has already ended. Please create a new session.",
        "status": "FAILED_PRECONDITION",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "SESSION_ALREADY_ENDED",
                "domain": "ces.googleapis.com",
                "metadata": {"session_id": "00000000-0000-0000-0000-000000000001"},
            }
        ],
    }
}
REPLY = {"outputs": [{"text": "Hello!", "turnIndex": 1}, {"turnCompleted": True}]}
GOODBYE = {
    "outputs": [
        {
            "text": "Thank you! Have a great day.",
            "turnIndex": 1,
        },
        {
            "turnCompleted": True,
            "turnIndex": 1,
            "endSession": {
                "metadata": {
                    "reason": "User confirmed no further assistance is needed.",
                    "session_escalated": False,
                }
            },
        },
    ]
}
ENDED = object()  # Marker: the fake CES raises SessionAlreadyEndedError.


class FakeCes:
    """Replaces _forward_message_to_va; returns scripted results in order."""

    def __init__(self, *results):
        self.results = list(results)
        self.session_ids: list[str] = []

    async def __call__(self, session_id, agent_id, **kwargs):
        assert agent_id == AGENT
        assert kwargs == FORWARD_KWARGS
        self.session_ids.append(session_id)
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if result is ENDED:
            raise SessionAlreadyEndedError(session_id)
        return result


@pytest.fixture
def store(monkeypatch):
    store = InMemorySessionStore(timedelta(minutes=55))
    monkeypatch.setattr(message_handler, "get_session_store", lambda: store)
    return store


@pytest.fixture
def ces(monkeypatch):
    def install(*results):
        fake = FakeCes(*results)
        monkeypatch.setattr(message_handler, "_forward_message_to_va", fake)
        return fake

    return install


async def run():
    return await message_handler._run_with_session(
        agent_id=AGENT, from_number=FROM, **FORWARD_KWARGS
    )


def stored_session(store):
    record = store._records.get(conversation_key(AGENT, FROM))
    return record and record["session_id"]


# --- helpers ---


def test_is_session_already_ended():
    body = json.dumps(SESSION_ALREADY_ENDED_BODY)
    assert message_handler._is_session_already_ended(400, body)
    assert not message_handler._is_session_already_ended(500, body)
    assert not message_handler._is_session_already_ended(400, "not json")
    assert not message_handler._is_session_already_ended(
        400, json.dumps({"error": {"details": [{"reason": "OTHER"}]}})
    )


def test_has_end_session():
    assert message_handler._has_end_session(GOODBYE)
    assert not message_handler._has_end_session(REPLY)
    assert not message_handler._has_end_session(None)


# --- session lifecycle ---


@pytest.mark.asyncio
async def test_same_conversation_reuses_session(store, ces):
    fake = ces(REPLY)
    first_id, first = await run()
    second_id, _ = await run()
    assert first == REPLY
    assert first_id == second_id == stored_session(store)
    assert fake.session_ids == [first_id, first_id]


@pytest.mark.asyncio
async def test_idle_conversation_starts_new_session(store, ces):
    ces(REPLY)
    first_id, _ = await run()
    store._records[conversation_key(AGENT, FROM)]["last_activity"] -= timedelta(
        minutes=56
    )
    second_id, _ = await run()
    assert first_id != second_id == stored_session(store)


@pytest.mark.asyncio
async def test_agent_goodbye_releases_session(store, ces):
    fake = ces(GOODBYE, REPLY)
    goodbye_id, response = await run()
    assert response == GOODBYE
    assert stored_session(store) is None
    next_id, _ = await run()
    # The next message goes straight to a new session: no rejected call.
    assert fake.session_ids == [goodbye_id, next_id]
    assert next_id != goodbye_id


@pytest.mark.asyncio
async def test_session_already_ended_is_replaced_and_retried(store, ces):
    """Recovers when the stored session was already ended by the agent."""
    fake = ces(ENDED, REPLY)
    session_id, response = await run()
    dead_id, live_id = fake.session_ids
    assert response == REPLY
    assert session_id == live_id != dead_id
    assert stored_session(store) == live_id


@pytest.mark.asyncio
async def test_gives_up_if_replacement_is_also_ended(store, ces):
    fake = ces(ENDED)
    _, response = await run()
    assert response is None
    assert len(fake.session_ids) == 2


@pytest.mark.asyncio
async def test_other_errors_are_not_retried(store, ces):
    fake = ces(None)  # _forward_message_to_va returns None on other errors
    session_id, response = await run()
    assert response is None
    assert fake.session_ids == [session_id]
    assert stored_session(store) == session_id


@pytest.mark.asyncio
async def test_store_unavailable_uses_one_off_session(monkeypatch, ces):
    class BrokenStore:
        async def acquire(self, key, agent_id):
            raise RuntimeError("firestore down")

    monkeypatch.setattr(message_handler, "get_session_store", lambda: BrokenStore())
    fake = ces(GOODBYE)
    session_id, response = await run()
    # A reply is still produced; release() is skipped because there is no store.
    assert response == GOODBYE
    assert fake.session_ids == [session_id]


@pytest.mark.asyncio
async def test_store_unavailable_and_session_ended(monkeypatch, ces):
    class BrokenStore:
        async def acquire(self, key, agent_id):
            raise RuntimeError("firestore down")

    monkeypatch.setattr(message_handler, "get_session_store", lambda: BrokenStore())
    fake = ces(ENDED, REPLY)
    session_id, response = await run()
    assert response == REPLY
    assert len(set(fake.session_ids)) == 2 and session_id == fake.session_ids[-1]
