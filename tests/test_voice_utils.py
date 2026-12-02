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

from voice_utils import (
    DEFAULT_NOISE_SUPPRESSION_LEVEL,
    NOISE_SUPPRESSION_LEVEL_ENV,
    build_audio_configs,
    build_clear_message,
    get_noise_suppression_level,
    is_barge_in,
)


def test_noise_suppression_level_default(monkeypatch):
    monkeypatch.delenv(NOISE_SUPPRESSION_LEVEL_ENV, raising=False)
    assert (
        get_noise_suppression_level() == DEFAULT_NOISE_SUPPRESSION_LEVEL == "moderate"
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        ("low", "low"),
        ("moderate", "moderate"),
        (" HIGH ", "high"),
        ("very_high", "very_high"),
        ("off", None),
        ("", None),
        ("none", None),
    ],
)
def test_noise_suppression_level_from_env(monkeypatch, value, expected):
    monkeypatch.setenv(NOISE_SUPPRESSION_LEVEL_ENV, value)
    assert get_noise_suppression_level() == expected


def test_invalid_noise_suppression_level_is_disabled(monkeypatch, caplog):
    monkeypatch.setenv(NOISE_SUPPRESSION_LEVEL_ENV, "extreme")
    assert get_noise_suppression_level() is None
    assert "Invalid NOISE_SUPPRESSION_LEVEL" in caplog.text


def test_build_audio_configs_with_noise_suppression():
    assert build_audio_configs("LINEAR16", 16000, "high") == {
        "inputAudioConfig": {
            "audioEncoding": "LINEAR16",
            "sampleRateHertz": 16000,
            "noiseSuppressionLevel": "high",
        },
        "outputAudioConfig": {
            "audioEncoding": "LINEAR16",
            "sampleRateHertz": 16000,
        },
    }


def test_build_audio_configs_without_noise_suppression():
    configs = build_audio_configs("LINEAR16", 16000, None)
    assert "noiseSuppressionLevel" not in configs["inputAudioConfig"]
    assert configs["inputAudioConfig"] == {
        "audioEncoding": "LINEAR16",
        "sampleRateHertz": 16000,
    }


@pytest.mark.parametrize(
    "signal, expected",
    [
        ({"bargeIn": True}, True),
        ({"bargeIn": False}, False),
        ({}, False),
        (None, False),
    ],
)
def test_is_barge_in(signal, expected):
    assert is_barge_in(signal) is expected


def test_build_clear_message():
    assert build_clear_message("MZ123") == {"event": "clear", "streamSid": "MZ123"}
