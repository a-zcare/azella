"""Azella Voice: speech-to-text and text-to-speech with local or cloud backends.

Local: whisper.cpp (``whisper-cli``) for STT, Piper or espeak-ng for TTS.
Cloud: any gateway provider that implements ``transcribe``/``speak``
(OpenAI-compatible ``/audio`` endpoints such as OpenAI or Groq; Gemini for STT).
All backends are optional. Audio size and duration are bounded and requests
are processed through a small queue so weak CPUs are not overloaded.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from azella_modules.ai_gateway.gateway import split_ref


class VoiceError(Exception):
    pass


@dataclass
class VoiceConfig:
    stt: str = 'auto'                 # auto | whisper_cpp | provider:model (e.g. "openai:whisper-1")
    tts: str = 'none'                 # none | piper | espeak | provider:model (e.g. "openai:gpt-4o-mini-tts")
    language: str | None = None       # ISO code; None lets the engine detect it
    voice: str = 'alloy'              # cloud voice name, piper model path, or espeak voice
    max_bytes: int = 10 * 1024 * 1024
    max_seconds: int = 300
    concurrency: int = 1
    whisper_binary: str = 'whisper-cli'
    whisper_model: str = ''           # path to ggml model, e.g. ggml-base.bin (small CPUs: tiny/base)
    whisper_threads: int = 2

    @classmethod
    def from_env(cls) -> VoiceConfig:
        env = os.environ
        return cls(stt=env.get('AZELLA_STT', 'auto'), tts=env.get('AZELLA_TTS', 'none'),
                   language=env.get('AZELLA_VOICE_LANGUAGE') or None, voice=env.get('AZELLA_TTS_VOICE', 'alloy'),
                   max_bytes=int(env.get('AZELLA_VOICE_MAX_BYTES', 10 * 1024 * 1024)),
                   max_seconds=int(env.get('AZELLA_VOICE_MAX_SECONDS', 300)),
                   concurrency=int(env.get('AZELLA_VOICE_CONCURRENCY', 1)),
                   whisper_binary=env.get('AZELLA_WHISPER_BINARY', 'whisper-cli'),
                   whisper_model=env.get('AZELLA_WHISPER_MODEL', ''),
                   whisper_threads=int(env.get('AZELLA_WHISPER_THREADS', 2)))


def _run(cmd: list[str], data: bytes | None = None, timeout: int = 600) -> bytes:
    try:
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise VoiceError(f'{cmd[0]} is not installed') from exc
    except subprocess.TimeoutExpired as exc:
        raise VoiceError(f'{Path(cmd[0]).name} timed out') from exc
    if result.returncode != 0:
        raise VoiceError(f'{Path(cmd[0]).name} failed: ' + result.stderr.decode(errors='replace')[-300:])
    return result.stdout


def audio_seconds(path: Path) -> float | None:
    if not shutil.which('ffprobe'):
        return None
    out = _run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', str(path)], timeout=30)
    try:
        return float(out.decode().strip())
    except ValueError:
        return None


class VoiceService:
    def __init__(self, config: VoiceConfig | None = None, gateway=None):
        self.config = config or VoiceConfig.from_env()
        self.gateway = gateway
        self._sem = asyncio.Semaphore(max(1, self.config.concurrency))

    def capabilities(self) -> dict:
        c = self.config
        return {
            'stt': self._stt_backend() or 'unavailable',
            'tts': self._tts_backend() or 'unavailable',
            'ffmpeg': bool(shutil.which('ffmpeg')),
            'max_bytes': c.max_bytes, 'max_seconds': c.max_seconds,
        }

    def _stt_backend(self) -> str | None:
        c = self.config
        if c.stt == 'whisper_cpp' or (c.stt == 'auto' and c.whisper_model):
            ok = shutil.which(c.whisper_binary) and c.whisper_model and Path(c.whisper_model).exists() and shutil.which('ffmpeg')
            return 'whisper_cpp' if ok else None
        if ':' in c.stt and self.gateway:
            name, _ = split_ref(c.stt)
            return c.stt if name in self.gateway.providers else None
        return None

    def _tts_backend(self) -> str | None:
        c = self.config
        if c.tts == 'piper':
            return 'piper' if shutil.which('piper') and Path(c.voice).exists() else None
        if c.tts == 'espeak':
            return 'espeak' if shutil.which('espeak-ng') else None
        if ':' in c.tts and self.gateway:
            name, _ = split_ref(c.tts)
            return c.tts if name in self.gateway.providers else None
        return None

    def _check(self, audio: bytes) -> None:
        if not audio:
            raise VoiceError('Empty audio')
        if len(audio) > self.config.max_bytes:
            raise VoiceError(f'Audio is larger than {self.config.max_bytes // (1024 * 1024)} MB')

    async def transcribe(self, audio: bytes, mime: str = 'audio/ogg', language: str | None = None) -> dict:
        self._check(audio)
        backend = self._stt_backend()
        if not backend:
            raise VoiceError('Speech recognition is not configured (set AZELLA_STT or install whisper.cpp)')
        language = language or self.config.language
        async with self._sem:
            if backend == 'whisper_cpp':
                text = await asyncio.to_thread(self._whisper, audio, language)
            else:
                name, model = split_ref(backend)
                text = await self.gateway.providers[name].transcribe(model, audio, mime, language)
        return {'text': text.strip(), 'backend': backend, 'language': language}

    def _whisper(self, audio: bytes, language: str | None) -> str:
        c = self.config
        with tempfile.TemporaryDirectory(prefix='azella-voice-') as tmp:
            src, wav = Path(tmp, 'input'), Path(tmp, 'audio.wav')
            src.write_bytes(audio)
            seconds = audio_seconds(src)
            if seconds is not None and seconds > c.max_seconds:
                raise VoiceError(f'Audio is longer than {c.max_seconds} seconds')
            _run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-y', '-i', str(src), '-t', str(c.max_seconds),
                  '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', str(wav)], timeout=120)
            cmd = [c.whisper_binary, '-m', c.whisper_model, '-f', str(wav), '-t', str(c.whisper_threads), '-nt', '-np']
            cmd += ['-l', language or 'auto']
            return _run(cmd, timeout=max(120, c.max_seconds * 4)).decode(errors='replace')

    async def speak(self, text: str, voice: str | None = None) -> tuple[bytes, str]:
        text = (text or '').strip()[:4000]
        if not text:
            raise VoiceError('Nothing to say')
        backend = self._tts_backend()
        if not backend:
            raise VoiceError('Text-to-speech is not configured (set AZELLA_TTS)')
        voice = voice or self.config.voice
        async with self._sem:
            if backend == 'piper':
                return await asyncio.to_thread(self._piper, text, voice), 'audio/wav'
            if backend == 'espeak':
                lang = ['-v', voice] if voice and voice != 'alloy' else []
                return await asyncio.to_thread(_run, ['espeak-ng', *lang, '--stdout', text], None, 120), 'audio/wav'
            name, model = split_ref(backend)
            return await self.gateway.providers[name].speak(model, text, voice, 'mp3'), 'audio/mpeg'

    def _piper(self, text: str, model: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix='azella-tts-') as tmp:
            out = Path(tmp, 'speech.wav')
            _run(['piper', '--model', model, '--output_file', str(out)], text.encode(), timeout=300)
            return out.read_bytes()
