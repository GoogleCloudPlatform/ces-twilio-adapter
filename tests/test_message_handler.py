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

import pytest
from twilio.rest import Client

import message_handler

AGENT = "projects/example-project/locations/us-central1/apps/example-app"
DEPLOYMENT = f"{AGENT}/deployments/example-deployment"
FROM = "+15550100001"
TO = "+15550100002"
REPLY = {"outputs": [{"text": "Hello!", "turnIndex": 1}, {"turnCompleted": True}]}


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
    monkeypatch, outputs, expected_reply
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
