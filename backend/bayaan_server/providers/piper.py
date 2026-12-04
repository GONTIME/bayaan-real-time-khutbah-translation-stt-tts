"""Piper / Sherpa-ONNX local TTS provider (BAYAAN_MASTER_SPEC.md §194, §186).

Runs open Piper-format voices fully offline on CPU through a local ``piper``
(or sherpa-onnx) CLI.

Production path uses a persistent warm worker process per voice:

    piper --model <voice.onnx> --config <voice.onnx.json> --json-input --quiet

writing one JSON line ``{"text": ..., "output_file": <temp.wav>}`` per
synthesis request and awaiting the completion line on stdout (with ``--quiet``
and ``stderr=DEVNULL`` to prevent Windows 4 KB stderr pipe deadlocks). This
eliminates the ~4.5 s per-utterance ONNX model cold-load cost on Windows (~380 ms
warm vs ~4,470 ms cold).

When an explicit ``runner`` callable is injected (hermetic unit tests), the
historical ``--output_raw`` invocation contract is preserved verbatim.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import wave
from pathlib import Path

from bayaan_server.config import Settings
from bayaan_server.providers.errors import ProviderUnavailableError

from .interfaces import TtsResult

PIPER_PROVIDER_NAME = "piper"

# Piper emits raw 16-bit signed little-endian PCM. The voice's onnx.json
# declares the real sample rate; this is the fallback when the config is absent.
DEFAULT_SAMPLE_RATE = 22050

# Target-language -> config field holding that language's voice name.
_LANG_VOICE_FIELDS = {
    "ar": "piper_voice_ar",
    "it": "piper_voice_it",
    "en": "piper_voice_en",
}

#: D-3 (Phase 0): the languages this adapter can actually speak.
SUPPORTED_LANGUAGES: frozenset[str] = frozenset(_LANG_VOICE_FIELDS)

# §87 §185: never let the failover budget cut off a cold piper model load.
MIN_TIMEOUT_MS = 30_000


async def _run_piper(exec_path: str, args: list[str], stdin: str) -> bytes:
    """One-shot piper CLI invocation returning raw stdout PCM bytes."""
    proc = await asyncio.create_subprocess_exec(
        exec_path,
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    timeout_s = MIN_TIMEOUT_MS / 1000.0
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode("utf-8")), timeout=timeout_s
        )
    except asyncio.TimeoutError as exc:
        proc.kill()
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass
        raise ProviderUnavailableError("tts", exc) from exc
    except asyncio.CancelledError:
        # BUG-TTS-009: a cancelled synthesis (session end, shutdown) must not
        # leave a piper process running until it finishes on its own.
        proc.kill()
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001 - already reaped
            pass
        raise
    if proc.returncode != 0:
        tail = (err or b"").decode("utf-8", "replace")[:200]
        raise ProviderUnavailableError(
            "tts", RuntimeError(f"piper exit {proc.returncode}: {tail}")
        )
    return out


def _read_wav_pcm(wav_path: Path) -> tuple[bytes, int]:
    """Read raw 16-bit PCM frames and sample rate from a Piper output WAV file."""
    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        pcm = wf.readframes(wf.getnframes())
    return pcm, sample_rate


class _PiperWorker:
    """Persistent warm Piper subprocess for one voice model.

    Uses ``--json-input --quiet`` with ``stderr=DEVNULL`` and temp WAV output
    files so each synthesis completes deterministically on ``stdout.readline()``
    without Windows stderr pipe deadlocks or ``--output_raw`` EOF ambiguity.
    """

    def __init__(
        self,
        exec_path: str,
        model: Path,
        config: Path | None,
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self._exec_path = exec_path
        self._model = model
        self._config = config
        self._extra_args = extra_args
        self._proc: asyncio.subprocess.Process | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None

    def _ensure_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            # Event loop changed (e.g. separate asyncio.run() calls in tests).
            self._proc = None
            self._loop = loop
            self._lock = asyncio.Lock()
        return self._lock

    async def _ensure_process(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        args = ["--model", str(self._model)]
        if self._config is not None:
            args += ["--config", str(self._config)]
        if self._extra_args:
            args += list(self._extra_args)
        args += ["--json-input", "--quiet"]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._exec_path,
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ProviderUnavailableError("tts", exc) from exc
        self._loop = asyncio.get_running_loop()
        return self._proc

    async def _kill_process(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass

    async def synthesize(self, text: str, timeout_s: float) -> tuple[bytes, int]:
        lock = self._ensure_lock()
        async with lock:
            # Create a unique temp WAV path; Piper writes to it and prints the
            # path to stdout when synthesis finishes.
            fd, tmp_name = tempfile.mkstemp(prefix="bayaan_piper_", suffix=".wav")
            os.close(fd)
            wav_path = Path(tmp_name)
            try:
                proc = await self._ensure_process()
                assert proc.stdin is not None and proc.stdout is not None
                req_line = (
                    json.dumps(
                        {"text": text, "output_file": str(wav_path)},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                try:
                    proc.stdin.write(req_line.encode("utf-8"))
                    await asyncio.wait_for(proc.stdin.drain(), timeout=timeout_s)
                    ack = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=timeout_s
                    )
                except asyncio.TimeoutError as exc:
                    await self._kill_process()
                    raise ProviderUnavailableError("tts", exc) from exc
                except asyncio.CancelledError:
                    await self._kill_process()
                    raise
                except OSError as exc:
                    await self._kill_process()
                    raise ProviderUnavailableError("tts", exc) from exc

                if not ack:
                    rc = proc.returncode
                    await self._kill_process()
                    raise ProviderUnavailableError(
                        "tts",
                        RuntimeError(f"piper worker exited unexpectedly (rc={rc})"),
                    )

                if not wav_path.is_file() or wav_path.stat().st_size == 0:
                    raise ProviderUnavailableError(
                        "tts", RuntimeError("piper produced no audio")
                    )
                try:
                    pcm, sample_rate = await asyncio.to_thread(_read_wav_pcm, wav_path)
                except Exception as exc:  # noqa: BLE001
                    raise ProviderUnavailableError("tts", exc) from exc
                return pcm, sample_rate
            finally:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def aclose(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass


class PiperTTSProvider:
    """§194: synthesize speech with Piper-format voices via the local CLI."""

    min_timeout_ms = MIN_TIMEOUT_MS

    def __init__(self, settings: Settings, *, runner=None) -> None:
        self._settings = settings
        # Injectable async runner for hermetic tests:
        # runner(exec_path, args, stdin) -> bytes. When None, uses persistent
        # warm --json-input --quiet workers for ~12x faster local synthesis.
        self._custom_runner = runner
        self._runner = runner or _run_piper
        self._workers: dict[str, _PiperWorker] = {}

    async def aclose(self) -> None:
        """Terminate all persistent warm Piper workers on shutdown."""
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            await worker.aclose()

    # -- voice resolution (also used by the §184 preflight probe) ----------
    def voice_for(self, language: str) -> str:
        """The configured voice name for a target language ('' if none)."""
        field = _LANG_VOICE_FIELDS.get(language)
        if field is None:
            return ""
        return getattr(self._settings.providers, field)

    def resolve_paths(self, voice: str) -> tuple[Path, Path | None]:
        """Resolve (model.onnx, model.onnx.json) for a voice, honouring the
        configured voice dir or falling back to the working directory."""
        cfg = self._settings.providers
        base = Path(cfg.piper_voice_dir) if cfg.piper_voice_dir else Path(".")
        model = base / f"{voice}.onnx"
        config = base / f"{voice}.onnx.json"
        return model, (config if config.is_file() else None)

    def _sample_rate_for(self, model: Path, config: Path | None) -> int:
        if config is not None:
            try:
                data = json.loads(config.read_text(encoding="utf-8"))
                rate = int(data.get("audio", {}).get("sample_rate", 0))
                if rate > 0:
                    return rate
            except Exception:  # noqa: BLE001 - bad/missing config -> fall back
                pass
        return DEFAULT_SAMPLE_RATE

    def _inference_args_for(self, language: str) -> tuple[str, ...]:
        """Resolve Piper inference tuning flags (reduces metallic artifacts on Italian)."""
        cfg = self._settings.providers
        args: list[str] = []
        noise_scale = (
            cfg.piper_noise_scale
            if cfg.piper_noise_scale is not None
            else (cfg.piper_it_noise_scale if language == "it" else None)
        )
        noise_w = (
            cfg.piper_noise_w
            if cfg.piper_noise_w is not None
            else (cfg.piper_it_noise_w if language == "it" else None)
        )
        if noise_scale is not None:
            args += ["--noise_scale", f"{noise_scale:.3f}"]
        if noise_w is not None:
            args += ["--noise_w", f"{noise_w:.3f}"]
        if cfg.piper_length_scale is not None:
            args += ["--length_scale", f"{cfg.piper_length_scale:.3f}"]
        return tuple(args)

    def _worker_for(
        self,
        exec_path: str,
        model: Path,
        config: Path | None,
        extra_args: tuple[str, ...] = (),
    ) -> _PiperWorker:
        key = f"{exec_path}|{model}|{config or ''}|{' '.join(extra_args)}"
        worker = self._workers.get(key)
        if worker is None:
            worker = _PiperWorker(exec_path, model, config, extra_args=extra_args)
            self._workers[key] = worker
        return worker

    async def synthesize(self, text: str, target_language: str) -> TtsResult:
        providers = self._settings.providers
        exec_path = providers.piper_exec
        voice = self.voice_for(target_language)
        if not voice:
            raise ProviderUnavailableError(
                "tts",
                RuntimeError(f"no piper voice configured for language '{target_language}'"),
            )
        model, config = self.resolve_paths(voice)
        if not model.is_file():
            raise ProviderUnavailableError(
                "tts", RuntimeError(f"piper voice model not found: {model}")
            )

        if self._custom_runner is not None:
            # Hermetic test runner path: preserve exact --output_raw contract.
            args = ["--model", str(model)]
            if config is not None:
                args += ["--config", str(config)]
            args.append("--output_raw")
            out = await self._custom_runner(exec_path, args, text)
            sample_rate = self._sample_rate_for(model, config)
        else:
            extra_args = self._inference_args_for(target_language)
            worker = self._worker_for(exec_path, model, config, extra_args=extra_args)
            out, wav_rate = await worker.synthesize(text, timeout_s=MIN_TIMEOUT_MS / 1000.0)
            sample_rate = wav_rate or self._sample_rate_for(model, config)

        if not out:
            raise ProviderUnavailableError("tts", RuntimeError("piper produced no audio"))
        duration_ms = int(len(out) / 2 / sample_rate * 1000)
        return TtsResult(
            audio=out,
            audio_format="pcm_s16le",
            voice=voice,
            sample_rate=sample_rate,
            duration_ms=duration_ms,
        )
