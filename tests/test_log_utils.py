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
import logging

import pytest

from log_utils import (
    describe_ces_error,
    describe_va_response,
    log_content,
    log_conversation_content,
    mask_phone,
)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("+15550100078", "+15*******78"),
        ("whatsapp:+15550100078", "whatsapp:+15*******78"),
        ("+3412", "*****"),
        ("anonymous", "ano****us"),
        ("client:bob", "client:***"),
        ("", "<none>"),
        (None, "<none>"),
    ],
)
def test_mask_phone(raw, expected):
    assert mask_phone(raw) == expected


def test_describe_va_response_has_no_content():
    response = {
        "outputs": [
            {"text": "Your account number is 123456", "turnIndex": 1},
            {"turnCompleted": True, "endSession": {}},
        ]
    }
    summary = describe_va_response(response)
    assert summary == "outputs=2, text_outputs=1, text_chars=29, end_session=True"
    assert describe_va_response(None) == "<empty>"


def test_describe_ces_error():
    body = json.dumps(
        {
            "error": {
                "status": "INVALID_ARGUMENT",
                "message": "Bad input: my secret text",
                "details": [{"reason": "SOME_REASON"}],
            }
        }
    )
    assert describe_ces_error(body) == (
        "status=INVALID_ARGUMENT, reasons=['SOME_REASON']"
    )
    assert describe_ces_error("my secret text") == "<unparsed error body, 14 chars>"


@pytest.mark.parametrize(
    "value, enabled", [(None, False), ("false", False), ("true", True), ("1", True)]
)
def test_log_conversation_content_flag(monkeypatch, value, enabled):
    if value is None:
        monkeypatch.delenv("LOG_CONVERSATION_CONTENT", raising=False)
    else:
        monkeypatch.setenv("LOG_CONVERSATION_CONTENT", value)
    assert log_conversation_content() is enabled


def test_log_content_is_gated(monkeypatch, caplog):
    logger = logging.getLogger("test_log_content")
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("LOG_CONVERSATION_CONTENT", "false")
    log_content(logger, "secret: %s", "hello")
    assert "hello" not in caplog.text
    monkeypatch.setenv("LOG_CONVERSATION_CONTENT", "true")
    log_content(logger, "secret: %s", "hello")
    assert "secret: hello" in caplog.text
