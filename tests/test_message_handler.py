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
import logging

import aiohttp
import pytest

import message_handler

AGENT = "projects/example-project/locations/us-central1/apps/example-app"
FROM = "whatsapp:+15550100078"
TO = "whatsapp:+15550100099"
REPLY = {"outputs": [{"text": "Hello back!", "turnIndex": 1}, {"turnCompleted": True}]}


class _FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return REPLY


class _FakeHttpSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, headers, json):
        return _FakeResponse()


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


async def _run_incoming_message(monkeypatch, body):
    async def fake_agent_lookup(to_number):
        return {"agent_id": AGENT}

    async def fake_token():
        return "token"

    monkeypatch.setattr(aiohttp, "ClientSession", _FakeHttpSession)
    monkeypatch.setattr(
        message_handler, "validate_twilio_signature", lambda *args: True
    )
    monkeypatch.setattr(
        message_handler, "get_agent_for_phone_number_async", fake_agent_lookup
    )
    monkeypatch.setattr(
        message_handler, "get_token_from_secret_manager_async", fake_token
    )
    client = _FakeTwilioClient()
    request = _FakeRequest({"From": FROM, "To": TO, "Body": body})
    await message_handler.process_incoming_message(request, None, client)
    for _ in range(50):
        if client.sent:
            break
        await asyncio.sleep(0.01)
    return client


@pytest.mark.asyncio
async def test_logs_contain_no_customer_data(monkeypatch, caplog):
    monkeypatch.delenv("LOG_CONVERSATION_CONTENT", raising=False)
    caplog.set_level(logging.DEBUG)
    body = "My secret account ID is ACC-98765"
    client = await _run_incoming_message(monkeypatch, body)

    assert client.sent and client.sent[0]["body"] == "Hello back!"
    assert body not in caplog.text
    assert "Hello back!" not in caplog.text
    assert "550100078" not in caplog.text
    assert "whatsapp:+15*******78" in caplog.text


@pytest.mark.asyncio
async def test_logs_contain_content_when_enabled(monkeypatch, caplog):
    monkeypatch.setenv("LOG_CONVERSATION_CONTENT", "true")
    caplog.set_level(logging.DEBUG)
    body = "My secret account ID is ACC-98765"
    await _run_incoming_message(monkeypatch, body)

    assert body in caplog.text
    assert "Hello back!" in caplog.text
    # Phone numbers stay masked even when content logging is enabled.
    assert "550100078" not in caplog.text
