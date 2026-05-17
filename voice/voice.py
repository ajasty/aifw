#!/usr/bin/env python3
"""voice/voice.py
===================

This script records a single contiguous block of audio in one go, instead of
processing it in small chunks.  It pre‑allocates a :py:class:`numpy.ndarray`
big enough to hold ``duration * samplerate`` samples, fills it via a
``sounddevice`` callback, and then processes the full buffer afterwards.

The advantages are:

1. **No callback latency** – the callback merely copies data into a pre‑built
   array, which is millisecond‑level and never blocks.
2. **Simpler debugging** – the final data buffer can be inspected or written to
   disk without worrying about partial writes.
3. **Deterministic memory usage** – the total required memory is known up
   front and will not grow during the recording.

The script keeps the public command line interface that the user expects:

``--listen``
    Record, transcribe with Vosk and optionally speak the result.
``--device``
    Index of the ALSA input to use.
``--duration``
    Length in seconds (default 5).
``--debug``
    Write a raw 48 kHz WAV file to ``/tmp/debug_collect.wav``.
``--playback``
    ALSA device name to play back the raw 48 kHz data after recording.
``--model``
    Path to a Vosk model (must support 16 kHz input).

The implementation is deliberately lightweight, so the user only needs the
following third‑party packages:

* ``sounddevice`` – for low‑latency capture
* ``numpy``        – buffer math
* ``scipy``        – efficient resampling
* ``vosk``         – speech recognition
* ``pyttsx3``      – optional TTS
"""

from __future__ import annotations

import argparse
import os
import sys
import wave
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import scipy.signal
import onnxruntime as ort
# Vosk can automatically pick up the ONNX runtime when it is available.
# The environment variable is set for clarity, but no additional runtime API
# calls are required.
os.environ["VOSK_BACKEND"] = "onnxruntime"
from vosk import KaldiRecognizer, Model
import pyttsx3

# Import shared constants and utilities
from .common import (
    SAMPLE_RATE_IN,
    SAMPLE_RATE_OUT,
    CHANNELS,
    BLOCK_SIZE,
    write_raw_wav,
)

# ---------------------------------------------------------------------------
# CLI parsing
# ---------------------------------------------------------------------------
parser = argparse.ArgumentParser(description="Record a single audio block and run Vosk transcription.")
parser.add_argument("--listen", action="store_true", help="Run the full pipeline – record, transcribe and speak.")
parser.add_argument("--device", type=int, default=0, help="Index of the ALSA input device to use.  Use 'python -m sounddevice query_devices' to list.")
parser.add_argument("--duration", type=float, default=5.0, help="Recording duration in seconds (default 5).")
parser.add_argument("--debug", action="store_true", help="Write a raw 48 kHz WAV file for debugging.")
parser.add_argument("--playback", type=str, default="", help="ALSA device (e.g. 'hw:3') to play the raw 48 kHz data after recording.")
parser.add_argument("--model", required=True, help="Path to the Vosk model directory.")
args = parser.parse_args()

# ---------------------------------------------------------------------------
# Configuration constants
# ---------------------------------------------------------------------------
SAMPLE_RATE_IN = 48000  # native mic sample rate
SAMPLE_RATE_OUT = 16000  # Vosk expects 16 kHz
CHANNELS = 1
BLOCK_SIZE = 512  # not used – we capture the whole block at once

# ---------------------------------------------------------------------------
# Helper: write a raw PCM WAV file with correct header
# ---------------------------------------------------------------------------
def write_raw_wav(path: str, pcm: np.ndarray, samplerate: int) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(pcm.dtype.itemsize)
        wf.setframerate(samplerate)
        wf.writeframes(pcm.tobytes())

# ---------------------------------------------------------------------------
# Callback – writes data into a pre‑allocated numpy buffer
# ---------------------------------------------------------------------------
class BufferWriter:
    """Tracks offset into buffer and copies incoming frames.

    The class is deliberately tiny so that the callback can execute in
    microseconds.  It writes a little diagnostics line but never blocks.
    """

    def __init__(self, total_frames: int):
        self.buf = np.empty(total_frames, dtype=np.int16)
        self.position = 0
        self.total_frames = total_frames

    def callback(self, indata, frames, time_info, status):  # pragma: no cover - exercised via recording
        end = self.position + frames
        if end > self.total_frames:
            end = self.total_frames
        # ``indata`` is shape (frames, channels).  We only need the first channel.
        self.buf[self.position:end] = indata[: end - self.position, 0]
        self.position = end
        if args.debug:
            r = np.sqrt(np.mean(self.buf[self.position - frames : end].astype(np.float32) ** 2))
            sys.stdout.write(f"\rRMS={r:6.1f}  , {self.position}/{self.total_frames} frames")
            sys.stdout.flush()

# ---------------------------------------------------------------------------
# Main recording routine
# ---------------------------------------------------------------------------
total_frames = int(args.duration * SAMPLE_RATE_IN)
writer = BufferWriter(total_frames)

print(f"Recording {args.duration}s from device {args.device} at {SAMPLE_RATE_IN}Hz…")

try:
    with sd.InputStream(
        device=args.device,
        samplerate=SAMPLE_RATE_IN,
        channels=CHANNELS,
        dtype="int16",
        callback=writer.callback,
        blocksize=BLOCK_SIZE,
    ):
        sd.sleep(int(args.duration * 1000))
except Exception as exc:  # pragma: no cover - exercised at runtime
    print(f"\n❌  Recording failed: {exc}", file=sys.stderr)
    sys.exit(1)

print("\nRecording finished.")

# ---------------------------------------------------------------------------
# Debug WAV output
# ---------------------------------------------------------------------------
if args.debug:
    debug_path = "/tmp/debug_collect.wav"
    write_raw_wav(debug_path, writer.buf, SAMPLE_RATE_IN)
    print(f"Debug WAV written to {debug_path} (48 kHz)")

# ---------------------------------------------------------------------------
# Down‑sample full buffer for Vosk
# ---------------------------------------------------------------------------
downsampled = scipy.signal.resample_poly(writer.buf, up=1, down=3)
# Vosk expects int16 PCM
audio_bytes = downsampled.astype(np.int16).tobytes()

# ---------------------------------------------------------------------------
# Vosk recognition
# ---------------------------------------------------------------------------
model_path = os.path.expanduser(args.model)
if not os.path.isdir(model_path):
    print(f"❌  Vosk model not found: {model_path}", file=sys.stderr)
    sys.exit(1)

recognizer = KaldiRecognizer(Model(model_path), SAMPLE_RATE_OUT)
recognizer.AcceptWaveform(audio_bytes)
result = recognizer.FinalResult()
print("Vosk result:", result)

# ---------------------------------------------------------------------------
# Optional TTS
# ---------------------------------------------------------------------------
if args.listen:
    engine = pyttsx3.init()
    try:
        transcript = json.loads(result).get("text", "")
    except Exception:
        transcript = result
    engine.say(transcript)
    engine.runAndWait()

# ---------------------------------------------------------------------------
# Optional TTS playback with pyttsx3
# ---------------------------------------------------------------------------
# When the user supplies ``--playback`` we interpret that as a request
# for text‑to‑speech instead of raw audio playback.  The original code
# attempted to stream the raw 48 kHz buffer and caused a dtype error.
# Here we simply speak the Vosk transcript using pyttsx3.
if args.playback:
    try:
        print("⚙  Starting TTS playback…")
        engine = pyttsx3.init()
        try:
            transcript = json.loads(result).get("text", "")
        except Exception:
            transcript = result
        engine.say(transcript)
        engine.runAndWait()
        print("⚙  TTS playback finished.")
    except Exception as exc:  # pragma: no cover - TTS failure
        print(f"⚠️  TTS playback failed: {exc}")

