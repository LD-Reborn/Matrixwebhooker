"""Speech I/O for Matrix calls: STT and TTS against an OpenAI-compatible gateway.

The gateway (``VOICE_BASE_URL``, e.g. ``https://bifrost.example.com``) serves
both directions:

* ``POST /v1/audio/transcriptions``  — whisper (multipart upload)
* ``POST /v1/audio/speech``          — qwen3-tts (returns 16-bit PCM wav)

When the gateway wants a key (Bifrost virtual keys do), put it in
``VOICE_API_KEY`` — it goes out as ``Authorization: Bearer`` (which Bifrost
accepts next to its ``x-bf-vk`` header). The old scheme of embedding the
credential in the URL path (``…/token/<token>``) is what a token-prefixed
reverse proxy used before; both keep working, they only differ in where the
gateway reads its auth from.

One quirk of such a reverse proxy: it picks the backend from the model name
found in the *JSON body or query string*, and a multipart upload hides it —
so the model is always repeated in the query string.

TTS takes natural-language style control (``VOICE_TTS_INSTRUCTION``, default
"Professionell, deutsch.") plus an ISO ``language`` code; fixed phrases are
cached on disk (``VOICE_CACHE_DIR``) so a call starts talking immediately.

Everything in and out of this module is 16-bit signed mono PCM plus a sample
rate; the wav container is only used on the wire.
"""

from __future__ import annotations

import array
import hashlib
import math
import os
import struct
import sys
import time
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path


class SpeechError(RuntimeError):
    """Raised when the gateway rejects a request or answers unintelligibly."""


@dataclass
class SpeechConfig:
    base_url: str                       # gateway root, no trailing /v1
    stt_model: str = "whisper-large-v3-turbo"
    tts_model: str = "qwen3-tts-customvoice"
    tts_voice: str = ""                 # empty -> the gateway's default voice
    tts_instruction: str = "Professionell, deutsch."   # qwen3-tts style control
    language: str = ""                  # e.g. "de"; empty -> whisper auto-detect
    api_key: str = ""                   # VOICE_API_KEY: sent as Authorization: Bearer
    tts_stream_batch: int = 16          # code frames per flush; 0 -> one-shot
    tts_sample_rate: int = 24000        # rate of the headerless pcm stream

    @classmethod
    def from_env(cls) -> "SpeechConfig | None":
        base = os.environ.get("VOICE_BASE_URL", "").strip().rstrip("/")
        if not base:
            return None
        return cls(
            base_url=base,
            stt_model=os.environ.get("VOICE_STT_MODEL", cls.stt_model).strip(),
            tts_model=os.environ.get("VOICE_TTS_MODEL", cls.tts_model).strip(),
            tts_voice=os.environ.get("VOICE_TTS_VOICE", "").strip(),
            tts_instruction=os.environ.get(
                "VOICE_TTS_INSTRUCTION", cls.tts_instruction).strip(),
            language=os.environ.get("VOICE_LANGUAGE", "").strip(),
            api_key=os.environ.get("VOICE_API_KEY", "").strip(),
            tts_stream_batch=int(os.environ.get("VOICE_TTS_STREAM_BATCH", "16") or 0),
            tts_sample_rate=int(os.environ.get("VOICE_TTS_RATE", "24000") or 24000),
        )


# ---------------------------------------------------------------------------
# pcm <-> wav helpers
# ---------------------------------------------------------------------------


def pcm_to_wav(pcm: bytes, rate: int, channels: int = 1) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(data: bytes) -> tuple[bytes, int]:
    """-> (16-bit mono pcm, sample rate). Stereo is downmixed."""
    try:
        with wave.open(BytesIO(data), "rb") as wf:
            rate, width, channels = wf.getframerate(), wf.getsampwidth(), wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, struct.error) as exc:
        raise SpeechError(f"gateway returned audio we cannot read: {exc}") from exc
    if width != 2:
        raise SpeechError(f"expected 16-bit pcm, got {width * 8}-bit")
    if channels > 1:
        samples = array.array("h", raw)
        mono = array.array("h", (0,) * (len(samples) // channels))
        for i in range(0, len(samples), channels):
            mono[i // channels] = sum(samples[i:i + channels]) // channels
        raw = mono.tobytes()
    return raw, rate


def resample(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear-interpolation resample of 16-bit mono pcm (good enough for speech)."""
    if src_rate == dst_rate or not pcm:
        return pcm
    src = array.array("h", pcm)
    n_out = int(len(src) * dst_rate / src_rate)
    out = array.array("h", (0,) * n_out)
    step = src_rate / dst_rate
    for i in range(n_out):
        pos = i * step
        j = int(pos)
        if j + 1 < len(src):
            frac = pos - j
            out[i] = int(src[j] * (1 - frac) + src[j + 1] * frac)
        else:
            out[i] = src[min(j, len(src) - 1)]
    return out.tobytes()


class StreamResampler:
    """Stateful linear resample across stream chunks.

    ``resample()`` restarts at position 0 for every call, which would click at
    every network-chunk seam and shift the pitch over time; this keeps the
    interpolation position (and the one sample straddling the seam) between
    feeds.  16-bit mono in, 16-bit mono out.
    """

    def __init__(self, src_rate: int, dst_rate: int):
        self.step = src_rate / dst_rate
        self._pos = 0.0                   # global read position, samples @ src
        self._base = 0                    # global index of _pend[0]
        self._pend: array.array = array.array("h")
        self._byte = b""                  # half sample straddling a chunk edge

    def feed(self, pcm: bytes) -> bytes:
        if self._byte:                    # network chunks may split int16 samples
            pcm = self._byte + pcm
            self._byte = b""
        if len(pcm) % 2:
            self._byte, pcm = pcm[-1:], pcm[:-1]
        if self.step == 1.0 or not pcm:
            return pcm
        s = self._pend + array.array("h", pcm)
        out = array.array("h")
        while True:
            j = int(self._pos - self._base)
            if j + 1 >= len(s):
                break                     # need the next chunk's first sample
            f = (self._pos - self._base) - j
            out.append(int(s[j] * (1 - f) + s[j + 1] * f))
            self._pos += self.step
        # keep the straddling sample, drop everything fully consumed
        j = max(int(self._pos - self._base) - 1, 0)
        self._base += j
        self._pend = s[j:]
        return out.tobytes()


def tone(seconds: float, freq: float = 440.0, rate: int = 48000, amp: int = 6000) -> bytes:
    """A short sine tone — used as the 'I am listening / one moment' cue."""
    n = int(seconds * rate)
    return array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / rate))
                              for i in range(n))).tobytes()


# ---------------------------------------------------------------------------
# the gateway client
# ---------------------------------------------------------------------------


class Speech:
    def __init__(self, cfg: SpeechConfig, on_log=None, timeout: float = 30.0,
                 cache_dir=None, tts_timeout: float = 90.0):
        self.cfg = cfg
        self.timeout = timeout
        #: qwen3-tts needs roughly three times the length of what it speaks, so
        #: a long answer easily runs past the ordinary 30 s budget
        self.tts_timeout = tts_timeout
        self.on_log = on_log or (lambda msg: print(f"[speech] {msg}", file=sys.stderr))
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._cache: dict[str, bytes] = {}

    def _url(self, path: str, params: dict[str, str] | None = None) -> str:
        url = f"{self.cfg.base_url}/v1/{path}"
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode(params)
        return url

    def _headers(self) -> dict[str, str]:
        """Auth header for gateways that want a key (empty when none is set)."""
        if self.cfg.api_key:
            return {"Authorization": f"Bearer {self.cfg.api_key}"}
        return {}

    def transcribe(self, pcm: bytes, rate: int, language: str | None = None) -> str:
        """whisper: 16-bit mono pcm -> text ('' when nothing was understood)."""
        import requests      # local import: the HTTP server works without it

        lang = language if language is not None else self.cfg.language
        form: dict[str, str] = {"model": self.cfg.stt_model}
        if lang:
            form["language"] = lang
        params = {"model": self.cfg.stt_model}   # the proxy only sees it here
        t0 = time.monotonic()
        try:
            resp = requests.post(
                self._url("audio/transcriptions", params),
                headers=self._headers(),
                files={"file": ("speech.wav", pcm_to_wav(pcm, rate), "audio/wav")},
                data=form, timeout=self.timeout)
        except requests.RequestException as exc:
            raise SpeechError(f"stt request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise SpeechError(f"stt http {resp.status_code}: {resp.text[:200]}")
        try:
            text = (resp.json().get("text") or "").strip()
        except ValueError as exc:
            raise SpeechError(f"stt answer is not json: {resp.text[:200]}") from exc
        self.on_log(f"stt: {len(pcm) / 2 / rate:.1f}s of audio -> {len(text)} chars "
                    f"in {time.monotonic() - t0:.1f}s")
        return text

    def synthesize(self, text: str, voice: str | None = None,
                   language: str | None = None) -> tuple[bytes, int]:
        """qwen3-tts: text -> (16-bit mono pcm, sample rate).

        ``instructions`` is how qwen3-tts takes natural-language style control
        ("Professionell, deutsch."); ``language`` is an ISO code and keeps the
        voice from drifting into an accent.  Both are forwarded by the gateway
        (verified: a bogus ``language`` comes back as 400, so the body does
        reach the model).
        """
        import requests

        payload = {"model": self.cfg.tts_model, "input": text,
                   "response_format": "wav"}
        v = voice if voice is not None else self.cfg.tts_voice
        if v:
            payload["voice"] = v
        if self.cfg.tts_instruction:
            payload["instructions"] = self.cfg.tts_instruction
        lang = language if language is not None else self.cfg.language
        if lang:
            payload["language"] = lang
        t0 = time.monotonic()
        try:
            resp = requests.post(self._url("audio/speech"), json=payload,
                                 headers=self._headers(),
                                 timeout=self.tts_timeout, stream=True)
        except requests.RequestException as exc:
            raise SpeechError(f"tts request failed: {exc}") from exc
        if resp.status_code >= 400 and "language" in payload:
            # a code the tts backend does not know: speak anyway, uncontrolled
            resp.close()
            payload.pop("language")
            try:
                resp = requests.post(self._url("audio/speech"), json=payload,
                                     headers=self._headers(),
                                     timeout=self.tts_timeout, stream=True)
            except requests.RequestException as exc:
                raise SpeechError(f"tts request failed: {exc}") from exc
        if resp.status_code >= 400:
            detail = resp.text[:200]
            resp.close()
            raise SpeechError(f"tts http {resp.status_code}: {detail}")
        # read as it arrives: the gateway generates the whole clip before it
        # sends a single byte, so "first byte" is where the time actually goes
        chunks: list[bytes] = []
        first: float | None = None
        try:
            for chunk in resp.iter_content(65536):
                if first is None:
                    first = time.monotonic() - t0
                chunks.append(chunk)
        except requests.RequestException as exc:
            raise SpeechError(f"tts download failed: {exc}") from exc
        finally:
            resp.close()
        raw = b"".join(chunks)
        pcm, rate = wav_to_pcm(raw)
        wall = time.monotonic() - t0
        self.on_log(f"tts: {len(text)} chars -> {len(pcm) / 2 / rate:.1f}s of audio "
                    f"in {wall:.1f}s (first byte {first or wall:.1f}s, "
                    f"{len(raw) / 1024:.0f} KB)")
        return pcm, rate

    def synthesize_stream(self, text: str, voice: str | None = None,
                          language: str | None = None):
        """qwen3-tts: text -> iterator of (pcm16-le mono bytes, sample_rate).

        Uses the server's OpenAI-style live streaming (``stream_format`` +
        ``stream_batch_size``): the backend flushes pcm as soon as a batch of
        code frames is synthesized, so the first tuple arrives after ~1 s
        instead of after the whole clip.  The headerless ``pcm`` response
        format avoids the wav header entirely; its rate comes from
        ``VOICE_TTS_RATE`` (24000), not from a header.

        The caller MUST exhaust the iterator or ``close()`` it; closing drops
        the HTTP connection, which also stops the synthesis server-side.
        With ``tts_stream_batch = 0`` this degrades to one one-shot tuple
        (same behavior as synthesize()).
        """
        if self.cfg.tts_stream_batch <= 0:
            pcm, rate = self.synthesize(text, voice=voice, language=language)
            yield pcm, rate
            return

        import requests

        payload = {"model": self.cfg.tts_model, "input": text,
                   "response_format": "pcm",
                   "stream": True, "stream_format": "audio",
                   "stream_batch_size": self.cfg.tts_stream_batch}
        v = voice if voice is not None else self.cfg.tts_voice
        if v:
            payload["voice"] = v
        if self.cfg.tts_instruction:
            payload["instructions"] = self.cfg.tts_instruction
        lang = language if language is not None else self.cfg.language
        if lang:
            payload["language"] = lang
        t0 = time.monotonic()
        try:
            resp = requests.post(self._url("audio/speech"), json=payload,
                                 headers=self._headers(),
                                 timeout=self.tts_timeout, stream=True)
        except requests.RequestException as exc:
            raise SpeechError(f"tts request failed: {exc}") from exc
        if resp.status_code >= 400 and "language" in payload:
            # a code the tts backend does not know: speak anyway, uncontrolled
            resp.close()
            payload.pop("language")
            try:
                resp = requests.post(self._url("audio/speech"), json=payload,
                                     headers=self._headers(),
                                     timeout=self.tts_timeout, stream=True)
            except requests.RequestException as exc:
                raise SpeechError(f"tts request failed: {exc}") from exc
        if resp.status_code >= 400:
            detail = resp.text[:200]
            resp.close()
            raise SpeechError(f"tts http {resp.status_code}: {detail}")
        rate = self.cfg.tts_sample_rate
        first: float | None = None
        total = 0
        try:
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                if first is None:
                    first = time.monotonic() - t0
                total += len(chunk)
                yield chunk, rate
        except requests.RequestException as exc:
            raise SpeechError(f"tts stream failed: {exc}") from exc
        finally:
            resp.close()
            self.on_log(f"tts stream: {len(text)} chars -> {total / 2 / rate:.1f}s "
                        f"of audio, first chunk {first or 0:.1f}s, "
                        f"{total / 1024:.0f} KB in {time.monotonic() - t0:.1f}s)")

    def cached(self, text: str, rate: int = 48000,
               language: str | None = None) -> bytes:
        """Synthesize a fixed phrase once, then read it from disk.

        The greeting and the "one moment" cue must not wait for the network:
        a four-second synthesis is exactly what makes the bot greet its caller
        *after* the caller has already asked their question.
        """
        key = hashlib.sha1("|".join((
            self.cfg.tts_model, self.cfg.tts_voice, self.cfg.tts_instruction,
            (language if language is not None else self.cfg.language), text,
        )).encode()).hexdigest()
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        path = self.cache_dir / f"{key}.raw" if self.cache_dir else None
        if path is not None and path.exists():
            try:
                data = path.read_bytes()
                self._cache[key] = data
                return data
            except OSError:
                pass
        pcm, src_rate = self.synthesize(text, language=language)
        pcm = resample(pcm, src_rate, rate)
        self._cache[key] = pcm
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(pcm)
                tmp.replace(path)
            except OSError as exc:
                self.on_log(f"voice cache not writable: {exc}")
        return pcm
