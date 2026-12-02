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
Handles incoming Twilio messages by validating the request, processing the
message, and sending a reply.
"""

import asyncio
import json
import logging

import aiohttp
from fastapi import HTTPException, Request, status
from fastapi.responses import HTMLResponse
from twilio.request_validator import RequestValidator
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse

from log_utils import (
    describe_ces_error,
    describe_va_response,
    log_content,
    mask_phone,
)
from phone_number_mapping import get_agent_for_phone_number_async
from secrets_utils import get_virtual_agent_token_async
from session_store import conversation_key, get_session_store, new_session_id
from twilio_utils import validate_twilio_signature

logger = logging.getLogger(__name__)

# --- Virtual Agent REST API ---
VA_HOSTNAME_MAP = {
    "dev": "autopush-ces.sandbox.googleapis.com",
    "prod": "ces.googleapis.com",
}

# Shared HTTP session: keeps connections to CES alive across messages, avoiding
# a new TCP + TLS handshake per message. Bound to the event loop it was created
# in (one per gunicorn worker).
_http_session: aiohttp.ClientSession | None = None
_http_session_loop: asyncio.AbstractEventLoop | None = None


def get_http_session() -> aiohttp.ClientSession:
    """Returns the shared HTTP session, creating it if needed."""
    global _http_session, _http_session_loop
    loop = asyncio.get_running_loop()
    if _http_session is None or _http_session.closed or _http_session_loop is not loop:
        _http_session = aiohttp.ClientSession()
        _http_session_loop = loop
    return _http_session


async def close_http_session() -> None:
    """Closes the shared HTTP session (on application shutdown)."""
    global _http_session, _http_session_loop
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()
    _http_session, _http_session_loop = None, None


def warm_up_twilio_client(client: Client) -> None:
    """Loads the Twilio Messages API modules, which the client imports lazily.

    Otherwise the first reply sent by each worker pays for the import (~0.5-1s).
    """
    client.messages  # noqa: B018 (attribute access triggers the import)


class SessionAlreadyEndedError(Exception):
    """CES rejected the request because the session has already ended."""


def _is_session_already_ended(status_code: int, error_text: str) -> bool:
    """True if a CES error response carries the SESSION_ALREADY_ENDED reason."""
    if status_code != 400:
        return False
    try:
        details = json.loads(error_text).get("error", {}).get("details", [])
    except (ValueError, AttributeError):
        return False
    return any(
        isinstance(d, dict) and d.get("reason") == "SESSION_ALREADY_ENDED"
        for d in details
    )


def _has_end_session(va_response: dict | None) -> bool:
    """True if the agent ended the session in this turn (e.g. end_session tool)."""
    return any(
        "endSession" in output for output in (va_response or {}).get("outputs", [])
    )


async def _forward_message_to_va(
    session_id: str,
    agent_id: str,
    message_body: str,
    auth_token: str,
    environment: str,
    deployment_id: str | None = None,
) -> dict | None:
    """
    Forwards a user's message to the virtual agent via REST API and returns
    the response. If provided, `deployment_id` selects the app deployment
    (and thus app version and channel profile) that serves the session.

    Raises SessionAlreadyEndedError if CES reports that the session has ended.
    """
    hostname = VA_HOSTNAME_MAP.get(environment, VA_HOSTNAME_MAP["prod"])
    url = f"https://{hostname}/v1beta/{agent_id}/sessions/{session_id}:runSession"
    headers = {
        "Authorization": f"Bearer {auth_token}",
        "Content-Type": "application/json",
    }
    body: dict = {"inputs": [{"text": message_body}]}
    if deployment_id:
        # Same session config as the voice path (see main.get_config_message).
        body["config"] = {
            "session": f"{agent_id}/sessions/{session_id}",
            "deployment": deployment_id,
        }

    logger.info(f"Forwarding message for session {session_id} to VA at {url}")
    log_content(logger, "User message for session %s: %r", session_id, message_body)
    try:
        http_session = get_http_session()
        async with http_session.post(url, headers=headers, json=body) as response:
            if response.status == 200:
                response_json = await response.json()
                logger.info(
                    f"Successfully forwarded message for session {session_id}. "
                    f"VA response: {describe_va_response(response_json)}"
                )
                log_content(
                    logger,
                    "VA response for session %s: %s",
                    session_id,
                    response_json,
                )
                return response_json
            else:
                error_text = await response.text()
                if _is_session_already_ended(response.status, error_text):
                    logger.info(f"Session {session_id} has already ended in CES.")
                    raise SessionAlreadyEndedError(session_id)
                logger.error(
                    f"Error forwarding message for session {session_id}. "
                    f"Status: {response.status}, "
                    f"Error: {describe_ces_error(error_text)}"
                )
                log_content(
                    logger,
                    "VA error body for session %s: %s",
                    session_id,
                    error_text,
                )
                return None
    except SessionAlreadyEndedError:
        raise
    except Exception as e:
        logger.error(
            f"Exception while forwarding message for session {session_id}: {e}",
            exc_info=True,
        )
        return None


async def _run_with_session(
    agent_id: str, from_number: str, **forward_kwargs
) -> tuple[str, dict | None]:
    """
    Sends the message on the conversation's active session and maintains the
    session lifecycle (see session_store). Returns (session_id, va_response).

    - A new session is started when there is none or the conversation was idle.
    - If CES reports the session as ended, it is replaced and the message retried.
    - If the agent ends the session, the conversation is released so the next
      message starts a new session.
    - If the session store is unavailable, a one-off session is used so the user
      still gets a reply.
    """
    store = get_session_store()
    key = conversation_key(agent_id, from_number)
    masked_from = mask_phone(from_number)
    try:
        lease = await store.acquire(key, agent_id)
        session_id = lease.session_id
        logger.info(
            f"Using {'new' if lease.is_new else 'existing'} session {session_id} "
            f"for message from {masked_from}."
        )
    except Exception as e:
        store, session_id = None, new_session_id()
        logger.error(
            f"Session store unavailable ({e}); using one-off session {session_id} "
            f"for message from {masked_from}.",
            exc_info=True,
        )

    try:
        va_response = await _forward_message_to_va(
            session_id=session_id, agent_id=agent_id, **forward_kwargs
        )
    except SessionAlreadyEndedError:
        try:
            session_id = (
                await store.replace(key, agent_id, session_id)
                if store
                else new_session_id()
            )
        except Exception as e:
            session_id = new_session_id()
            logger.error(
                f"Failed to replace ended session in the store ({e}); using one-off "
                f"session {session_id}.",
                exc_info=True,
            )
        logger.info(f"Retrying message from {masked_from} on new session {session_id}.")
        try:
            va_response = await _forward_message_to_va(
                session_id=session_id, agent_id=agent_id, **forward_kwargs
            )
        except SessionAlreadyEndedError:
            logger.error(f"New session {session_id} was reported as ended; giving up.")
            return session_id, None

    if store and _has_end_session(va_response):
        logger.info(
            f"Agent ended session {session_id}; the next message from {masked_from} "
            f"will start a new session."
        )
        try:
            await store.release(key, session_id)
        except Exception as e:
            # Not fatal: the next message recovers via SESSION_ALREADY_ENDED.
            logger.warning(f"Failed to release session {session_id}: {e}")

    return session_id, va_response


async def process_incoming_message(
    request: Request,
    validator: RequestValidator,
    client: Client,
) -> HTMLResponse:
    """
    Validates the request, forwards it to the virtual agent, and sends the agent's
    response back to the user via SMS.
    """
    # Make sure this is really Twilio
    twilio_signature = request.headers.get("X-Twilio-Signature") or ""
    form_params = await request.form()
    if not validate_twilio_signature(
        str(request.url), form_params, twilio_signature, validator
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid signature"
        )

    # Extract message details from the incoming request
    from_number = form_params.get("From")
    to_number = form_params.get("To")  # This is your Twilio number
    message_body = form_params.get("Body")
    if not from_number or not to_number:
        logger.error("'From' or 'To' not found in Twilio request.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'From' or 'To' parameter is missing.",
        )

    if not message_body:
        logger.error("'Body' not found in Twilio request.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'Body' parameter is missing.",
        )

    logger.info(
        f"Message received from {mask_phone(from_number)} to {to_number} "
        f"({len(message_body)} chars). Forwarding to agent."
    )

    # Asynchronously forward the message to the virtual agent and send a reply.
    # We do this in a background task so we can immediately return a 200 OK to Twilio.
    try:
        agent_config = await get_agent_for_phone_number_async(to_number)
        if not agent_config:
            # If no agent is found, we can't forward the message. Log an error.
            # We still return a 200 to Twilio to acknowledge receipt of the message.
            logger.error(
                f"No agent configuration found for phone number {to_number}. "
                f"Cannot forward message."
            )
        else:
            agent_id = agent_config["agent_id"]
            environment = agent_config.get("environment", "prod")
            deployment_id = agent_config.get("deployment_id")
            auth_token = await get_virtual_agent_token_async()

            async def forward_and_reply():
                """Forwards message to VA and sends reply back to user."""
                session_id, va_response = await _run_with_session(
                    agent_id=agent_id,
                    from_number=from_number,
                    message_body=message_body,
                    auth_token=auth_token,
                    environment=environment,
                    deployment_id=deployment_id,
                )

                if va_response and "outputs" in va_response and va_response["outputs"]:
                    reply_text = next(
                        (
                            output["text"]
                            for output in va_response["outputs"]
                            if output.get("text")
                        ),
                        None,
                    )
                    if reply_text:
                        logger.info(
                            f"Sending reply from VA to {mask_phone(from_number)} "
                            f"for session {session_id} ({len(reply_text)} chars)."
                        )
                        log_content(
                            logger,
                            "Reply text for session %s: %r",
                            session_id,
                            reply_text,
                        )
                        try:
                            loop = asyncio.get_running_loop()
                            await loop.run_in_executor(
                                None,
                                lambda: client.messages.create(
                                    to=from_number, from_=to_number, body=reply_text
                                ),
                            )
                            logger.info(
                                f"Successfully sent reply to {mask_phone(from_number)}"
                            )
                        except Exception as e:
                            logger.error(
                                f"Failed to send Twilio SMS to "
                                f"{mask_phone(from_number)}: {e}",
                                exc_info=True,
                            )
                    else:
                        logger.warning(
                            f"No text found in VA response for session {session_id}: "
                            f"{describe_va_response(va_response)}"
                        )
                else:
                    logger.warning(
                        f"No valid response from VA for session {session_id}"
                    )

            asyncio.create_task(forward_and_reply())
    except Exception as e:
        logger.error(
            f"Failed to create task to forward message from "
            f"{mask_phone(from_number)}: {e}",
            exc_info=True,
        )

    # Respond to Twilio immediately to acknowledge receipt of the message.
    response = MessagingResponse()
    return HTMLResponse(content=str(response), media_type="application/xml")
