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
Logging configuration and helpers that keep customer data out of the logs.

- LOG_LEVEL (default INFO) sets the root log level.
- LOG_CONVERSATION_CONTENT (default false) enables logging of conversation
  content (customer messages, agent replies, raw agent payloads, DTMF digits)
  at DEBUG level. For development / troubleshooting only: never enable it in
  production.

Customer phone numbers are always partially masked (see mask_phone).
"""

import json
import logging
import os

_TRUE_VALUES = ("1", "true", "yes", "on")
_MASK_CHAR = "*"
# Characters kept in clear at the start ('+' and country code) and at the end.
_KEEP_PREFIX = 3
_KEEP_SUFFIX = 2


def configure_logging() -> None:
    """Configures the root logger from the LOG_LEVEL environment variable."""
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelName(level_name)
    invalid = not isinstance(level, int)
    logging.basicConfig(level=logging.INFO if invalid else level)
    logger = logging.getLogger(__name__)
    if invalid:
        logger.warning(f"Invalid LOG_LEVEL '{level_name}'; using INFO.")
    if log_conversation_content():
        logger.warning(
            "LOG_CONVERSATION_CONTENT is enabled: conversation content will be "
            "logged at DEBUG level. Do not use this in production."
        )


def log_conversation_content() -> bool:
    """True if conversation content may be logged (LOG_CONVERSATION_CONTENT)."""
    return os.getenv("LOG_CONVERSATION_CONTENT", "false").strip().lower() in (
        _TRUE_VALUES
    )


def log_content(logger: logging.Logger, msg: str, *args) -> None:
    """Logs `msg % args` at DEBUG level, only if LOG_CONVERSATION_CONTENT is on."""
    if log_conversation_content():
        logger.debug(msg, *args)


def mask_phone(value: str | None) -> str:
    """Partially masks a phone number / Twilio address for logging.

    Keeps the address scheme, the country prefix and the last 2 characters,
    e.g. 'whatsapp:+33612345678' -> 'whatsapp:+33*******78'. Short values are
    fully masked.
    """
    if not value:
        return "<none>"
    scheme, sep, number = value.strip().rpartition(":")
    prefix = f"{scheme}{sep}"
    if len(number) <= _KEEP_PREFIX + _KEEP_SUFFIX:
        return prefix + _MASK_CHAR * len(number)
    hidden = len(number) - _KEEP_PREFIX - _KEEP_SUFFIX
    return prefix + number[:_KEEP_PREFIX] + _MASK_CHAR * hidden + number[-_KEEP_SUFFIX:]


def describe_va_response(va_response: dict | None) -> str:
    """Content-free summary of a CES runSession response."""
    if not va_response:
        return "<empty>"
    outputs = va_response.get("outputs") or []
    texts = [o["text"] for o in outputs if isinstance(o, dict) and o.get("text")]
    end_session = any(isinstance(o, dict) and "endSession" in o for o in outputs)
    return (
        f"outputs={len(outputs)}, text_outputs={len(texts)}, "
        f"text_chars={sum(len(t) for t in texts)}, end_session={end_session}"
    )


def describe_ces_error(error_text: str | None) -> str:
    """Content-free summary of a CES error body (status and reasons only)."""
    try:
        error = json.loads(error_text or "").get("error", {})
        reasons = [
            d.get("reason")
            for d in error.get("details", [])
            if isinstance(d, dict) and d.get("reason")
        ]
        return f"status={error.get('status')}, reasons={reasons}"
    except (ValueError, AttributeError):
        return f"<unparsed error body, {len(error_text or '')} chars>"
