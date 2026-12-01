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

import pytest
from twilio.rest import Client

import message_handler

AGENT = "projects/example-project/locations/us-central1/apps/example-app"
REPLY = {"outputs": [{"text": "Hello!", "turnIndex": 1}, {"turnCompleted": True}]}


class _FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return REPLY


class _FakeHttpSession:
    def __init__(self):
        self.calls = []

    def post(self, url, headers, json):
        self.calls.append((url, json))
        return _FakeResponse()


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
