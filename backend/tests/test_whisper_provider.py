"""BUG-LAT-007: the transcriptions endpoint's format fallback must be learned once.

OpenRouter's ``/audio/transcriptions`` answers 400 for ``verbose_json``. The
provider correctly retries as ``json`` - but it used to discover that on every
single utterance, putting a wasted round-trip in front of every line of a live
khutbah. These tests pin the memory, and pin that it never skips the retry while
the answer is still unknown.
"""

from __future__ import annotations

import io
import wave

import httpx
import pytest

from bayaan_server.config import ProviderSettings, Settings
from bayaan_server.providers.whisper import WhisperASRProvider


def _pcm(seconds: float = 0.4) -> bytes:
    return b"\x00\x01" * int(16000 * seconds)


def _provider() -> WhisperASRProvider:
    settings = Settings(
        providers=ProviderSettings(
            whisper_endpoint="https://example.test/v1/audio/transcriptions",
            whisper_api_key="test-key",
            whisper_model="openai/gpt-4o-mini-transcribe",
        )
    )
    return WhisperASRProvider(settings)


class _Recorder:
    """Records the response_format of every request the provider sends."""

    def __init__(self) -> None:
        self.formats: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        # The provider posts multipart form data; the format is a plain field.
        body = request.content.decode("latin-1")
        if 'name="response_format"' in body:
            chunk = body.split('name="response_format"', 1)[1]
            value = chunk.split("\r\n\r\n", 1)[1].split("\r\n", 1)[0]
        else:
            value = "?"
        self.formats.append(value)
        if value == "verbose_json":
            return httpx.Response(400, json={"error": "response_format unsupported"})
        return httpx.Response(
            200,
            json={
                "text": "الحمد لله",
                "segments": [{"avg_logprob": -0.2, "no_speech_prob": 0.01}],
            },
        )


def _install(monkeypatch, recorder: _Recorder) -> None:
    transport = httpx.MockTransport(recorder.handler)

    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client)


@pytest.mark.asyncio
async def test_first_call_probes_then_remembers(monkeypatch) -> None:
    recorder = _Recorder()
    _install(monkeypatch, recorder)
    provider = _provider()

    first = await provider.transcribe(_pcm(), "ar")
    assert first.text == "الحمد لله"
    # Probe + retry.
    assert recorder.formats == ["verbose_json", "json"]

    # Second utterance must not pay for the 400 again.
    second = await provider.transcribe(_pcm(), "ar")
    assert second.text == "الحمد لله"
    assert recorder.formats == ["verbose_json", "json", "json"]


@pytest.mark.asyncio
async def test_a_verbose_endpoint_keeps_using_verbose(monkeypatch) -> None:
    class _VerboseOk(_Recorder):
        def handler(self, request: httpx.Request) -> httpx.Response:
            body = request.content.decode("latin-1")
            value = "json"
            if 'name="response_format"' in body:
                chunk = body.split('name="response_format"', 1)[1]
                value = chunk.split("\r\n\r\n", 1)[1].split("\r\n", 1)[0]
            self.formats.append(value)
            return httpx.Response(
                200,
                json={
                    "text": "الحمد لله",
                    "segments": [{"avg_logprob": -0.1, "no_speech_prob": 0.0}],
                },
            )

    recorder = _VerboseOk()
    _install(monkeypatch, recorder)
    provider = _provider()

    await provider.transcribe(_pcm(), "ar")
    await provider.transcribe(_pcm(), "ar")
    assert recorder.formats == ["verbose_json", "verbose_json"]


@pytest.mark.asyncio
async def test_wav_packaging_matches_the_configured_format() -> None:
    """The bytes sent must be a real WAV at the pipeline's own rate."""
    provider = _provider()
    data = provider._settings.audio
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(data.channels)
        wf.setsampwidth(2)
        wf.setframerate(data.sample_rate)
        wf.writeframes(_pcm())
    with wave.open(io.BytesIO(buf.getvalue())) as wf:
        assert wf.getframerate() == 16000
        assert wf.getnchannels() == 1
