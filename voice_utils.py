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
Helpers for the voice (Twilio Media Streams <-> CES BidiRunSession) bridge.
"""

import logging
import os

logger = logging.getLogger(__name__)

# --- Noise suppression on the caller audio (CES InputAudioConfig) ---
NOISE_SUPPRESSION_LEVEL_ENV = "NOISE_SUPPRESSION_LEVEL"
DEFAULT_NOISE_SUPPRESSION_LEVEL = "moderate"
NOISE_SUPPRESSION_LEVELS = ("low", "moderate", "high", "very_high")
# Values that disable noise suppression (the field is omitted from the config).
_NOISE_SUPPRESSION_DISABLED = ("", "off", "none", "disabled", "false")


def get_noise_suppression_level() -> str | None:
    """Returns the CES noise suppression level from the environment.

    Reads `NOISE_SUPPRESSION_LEVEL` (defaults to "moderate"). Returns None when
    noise suppression is disabled ("off") or the value is invalid, in which case
    the field is omitted and CES applies its default behavior.
    """
    raw = os.getenv(NOISE_SUPPRESSION_LEVEL_ENV)
    if raw is None:
        return DEFAULT_NOISE_SUPPRESSION_LEVEL
    level = raw.strip().lower()
    if level in _NOISE_SUPPRESSION_DISABLED:
        return None
    if level not in NOISE_SUPPRESSION_LEVELS:
        logger.warning(
            f"Invalid {NOISE_SUPPRESSION_LEVEL_ENV}={raw!r}; expected one of "
            f"{', '.join(NOISE_SUPPRESSION_LEVELS)} or 'off'. "
            f"Noise suppression is disabled."
        )
        return None
    return level


def build_audio_configs(
    audio_encoding: str,
    sample_rate_hertz: int,
    noise_suppression_level: str | None,
) -> dict:
    """Builds the CES input/output audio configs for a Twilio voice session."""
    input_audio_config = {
        "audioEncoding": audio_encoding,
        "sampleRateHertz": sample_rate_hertz,
    }
    if noise_suppression_level:
        input_audio_config["noiseSuppressionLevel"] = noise_suppression_level
    return {
        "inputAudioConfig": input_audio_config,
        "outputAudioConfig": {
            "audioEncoding": audio_encoding,
            "sampleRateHertz": sample_rate_hertz,
        },
    }


def is_barge_in(interruption_signal: dict | None) -> bool:
    """Returns whether a CES InterruptionSignal was caused by a user barge-in."""
    return bool((interruption_signal or {}).get("bargeIn", False))


def build_clear_message(stream_sid: str) -> dict:
    """Builds the Twilio Media Streams `clear` message.

    It makes Twilio discard all outbound audio buffered for the stream, so
    the caller immediately stops hearing the agent.
    """
    return {"event": "clear", "streamSid": stream_sid}
