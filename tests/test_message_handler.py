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

import asyncio
import json
import logging
from datetime import timedelta

import pytest
from twilio.rest import Client

import message_handler
from message_handler import SessionAlreadyEndedError
from session_store import InMemorySessionStore, conversation_key

AGENT = "projects/example-project/locations/us-central1/apps/example-app"
DEPLOYMENT = f"{AGENT}/deployments/example-deployment"
FROM = "+15550100001"
TO = "+15550100002"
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


class _FakeResponse:
    def __init__(self, payload=REPLY, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self.payload


class _FakeHttpSession:
    """Replaces the shared aiohttp.ClientSession; records posted requests."""

    def __init__(self, payload=REPLY):
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post(self, url, headers, json):
        self.calls.append((url, json))
        return _FakeResponse(self.payload)


class _FakeRequest:
    def __init__(self, form):
        self._form = form
        self.headers = {"X-Twilio-Signature": "sig"}
        self.url = "https://adapter.example/incoming-message"

    async def form(self):
        return self._form


class _FakeTwilioClient:
    def __init__(self):
        self.sent = []
        self.messages = self

    def create(self, **kwargs):
        self.sent.append(kwargs)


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


# --- HTTP session, warm-up, deployment_id, outputs ---


@pytest.mark.asyncio
async def test_http_session_is_reused_until_closed():
    await message_handler.close_http_session()
    first = message_handler.get_http_session()
    assert message_handler.get_http_session() is first
    await message_handler.close_http_session()
    assert first.closed
    second = message_handler.get_http_session()
    assert second is not first and not second.closed
    await message_handler.close_http_session()


@pytest.mark.asyncio
async def test_forward_reuses_shared_http_session(monkeypatch):
    fake_session = _FakeHttpSession()
    monkeypatch.setattr(message_handler, "get_http_session", lambda: fake_session)

    for text in ("First", "Second"):
        response = await message_handler._forward_message_to_va(
            session_id="s1",
            agent_id=AGENT,
            message_body=text,
            auth_token="token",
            environment="prod",
        )
        assert response == REPLY

    assert [body for _, body in fake_session.calls] == [
        {"inputs": [{"text": "First"}]},
        {"inputs": [{"text": "Second"}]},
    ]


def test_warm_up_twilio_client_loads_messages_api():
    client = Client("AC" + "0" * 32, "token")
    message_handler.warm_up_twilio_client(client)
    assert client.api.v2010.account.messages is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("deployment_id", [DEPLOYMENT, None])
async def test_forward_sends_deployment_config(monkeypatch, deployment_id):
    fake_session = _FakeHttpSession(REPLY)
    monkeypatch.setattr(message_handler, "get_http_session", lambda: fake_session)

    response = await message_handler._forward_message_to_va(
        session_id="s1",
        agent_id=AGENT,
        message_body="Hi",
        auth_token="token",
        environment="prod",
        deployment_id=deployment_id,
    )

    assert response == REPLY
    ((_, body),) = fake_session.calls
    assert body["inputs"] == [{"text": "Hi"}]
    if deployment_id:
        assert body["config"] == {
            "session": f"{AGENT}/sessions/s1",
            "deployment": DEPLOYMENT,
        }
    else:
        assert "config" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outputs, expected_reply",
    [
        (
            [{"turnCompleted": False}, {"text": "First text"}, {"text": "Second"}],
            "First text",
        ),
        ([{"turnCompleted": True}], None),
    ],
)
async def test_process_incoming_message_picks_first_text_and_passes_deployment(
    monkeypatch, store, outputs, expected_reply
):
    fake_session = _FakeHttpSession({"outputs": outputs})
    monkeypatch.setattr(message_handler, "get_http_session", lambda: fake_session)
    monkeypatch.setattr(
        message_handler, "validate_twilio_signature", lambda *args: True
    )

    async def fake_agent_lookup(to_number):
        return {"agent_id": AGENT, "deployment_id": DEPLOYMENT}

    async def fake_token():
        return "token"

    monkeypatch.setattr(
        message_handler, "get_agent_for_phone_number_async", fake_agent_lookup
    )
    monkeypatch.setattr(message_handler, "get_virtual_agent_token_async", fake_token)

    client = _FakeTwilioClient()
    request = _FakeRequest({"From": FROM, "To": TO, "Body": "Hello"})
    await message_handler.process_incoming_message(request, None, client)
    for _ in range(20):
        await asyncio.sleep(0.01)

    ((_, body),) = fake_session.calls
    assert body["config"]["deployment"] == DEPLOYMENT
    if expected_reply:
        assert client.sent == [{"to": FROM, "from_": TO, "body": expected_reply}]
    else:
        assert client.sent == []


# --- PII masking and content logging ---


async def _run_incoming_message(monkeypatch, store, body):
    async def fake_agent_lookup(to_number):
        return {"agent_id": AGENT}

    async def fake_token():
        return "token"

    fake_session = _FakeHttpSession(
        {"outputs": [{"text": "Hello back!", "turnIndex": 1}, {"turnCompleted": True}]}
    )
    monkeypatch.setattr(message_handler, "get_http_session", lambda: fake_session)
    monkeypatch.setattr(
        message_handler, "validate_twilio_signature", lambda *args: True
    )
    monkeypatch.setattr(
        message_handler, "get_agent_for_phone_number_async", fake_agent_lookup
    )
    monkeypatch.setattr(message_handler, "get_virtual_agent_token_async", fake_token)
    client = _FakeTwilioClient()
    request = _FakeRequest(
        {"From": "whatsapp:+15550100078", "To": "whatsapp:+15550100099", "Body": body}
    )
    await message_handler.process_incoming_message(request, None, client)
    for _ in range(50):
        if client.sent:
            break
        await asyncio.sleep(0.01)
    return client


@pytest.mark.asyncio
async def test_logs_contain_no_customer_data(monkeypatch, store, caplog):
    monkeypatch.delenv("LOG_CONVERSATION_CONTENT", raising=False)
    caplog.set_level(logging.DEBUG)
    body = "My secret account ID is ACC-98765"
    client = await _run_incoming_message(monkeypatch, store, body)

    assert client.sent and client.sent[0]["body"] == "Hello back!"
    assert body not in caplog.text
    assert "Hello back!" not in caplog.text
    assert "550100078" not in caplog.text
    assert "whatsapp:+15*******78" in caplog.text


@pytest.mark.asyncio
async def test_logs_contain_content_when_enabled(monkeypatch, store, caplog):
    monkeypatch.setenv("LOG_CONVERSATION_CONTENT", "true")
    caplog.set_level(logging.DEBUG)
    body = "My secret account ID is ACC-98765"
    await _run_incoming_message(monkeypatch, store, body)

    assert body in caplog.text
    assert "Hello back!" in caplog.text
    # Phone numbers stay masked even when content logging is enabled.
    assert "550100078" not in caplog.text
