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

import aiohttp
import pytest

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
    """Replaces aiohttp.ClientSession; records posted JSON bodies."""

    bodies: list[dict] = []
    payload = REPLY

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, headers, json):
        self.bodies.append(json)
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
@pytest.mark.parametrize("deployment_id", [DEPLOYMENT, None])
async def test_forward_sends_deployment_config(monkeypatch, deployment_id):
    _FakeHttpSession.bodies = []
    _FakeHttpSession.payload = REPLY
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeHttpSession)

    response = await message_handler._forward_message_to_va(
        session_id="s1",
        agent_id=AGENT,
        message_body="Hi",
        auth_token="token",
        environment="prod",
        deployment_id=deployment_id,
    )

    assert response == REPLY
    (body,) = _FakeHttpSession.bodies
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
    _FakeHttpSession.bodies = []
    _FakeHttpSession.payload = {"outputs": outputs}
    monkeypatch.setattr(aiohttp, "ClientSession", _FakeHttpSession)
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
    monkeypatch.setattr(
        message_handler, "get_token_from_secret_manager_async", fake_token
    )

    client = _FakeTwilioClient()
    request = _FakeRequest({"From": FROM, "To": TO, "Body": "Hello"})
    await message_handler.process_incoming_message(request, None, client)
    for _ in range(20):
        await asyncio.sleep(0.01)

    (body,) = _FakeHttpSession.bodies
    assert body["config"]["deployment"] == DEPLOYMENT
    if expected_reply:
        assert client.sent == [{"to": FROM, "from_": TO, "body": expected_reply}]
    else:
        assert client.sent == []
