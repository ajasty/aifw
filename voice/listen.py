#!/usr/bin/env python3
"""voice/listen.py
====================

Thin wrapper around the original :mod:`voice.voice` logic that only handles
audio capture and Vosk transcription.  The module is intentionally tiny so
that it can run in headless containers or CI pipelines without pulling
in a TTS engine.

Command line options (all mirroring the previous CLI):

```--listen```
    Enable the full pipeline – record, transcribe and optionally write a
    debug WAV.
``--device```
    ALSA input index.
``--duration``
    Recording length.
``--debug``
    Dump the raw 48 kHz data to ``/tmp/debug_collect.wav``.
``--model``
    Path to a Vosk model directory.

The script prints the Vosk JSON result to stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import wave
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import scipy.signal
from vosk import KaldiRecognizer, Model

from .common import (
    SAMPLE_RATE_IN,
    SAMPLE_RATE_OUT,
    CHANNELS,
    BLOCK_SIZE,
    write_raw_wav,
)

parser = argparse.ArgumentParser(description="Record a single audio block and run Vosk transcription")
parser.add_argument("--listen", action="store_true", help="Run through the full pipeline – record, transcribe, debug WAV")
parser.add_argument("--device", type=int, default=0, help="Index of the ALSA input device to use.")
parser.add_argument("--duration", type=float, default=5.0, help="Recording duration in seconds")
parser.add_argument("--debug", action="store_true", help="Write a raw 48 kHz WAV file for debugging")
parser.add_argument("--model", required=True, help="Path to the Vosk model directory")
args = parser.parse_args()

SAMPLE_RATE_IN = SAMPLE_RATE_IN
SAMPLE_RATE_OUT = SAMPLE_RATE_OUT
CHANNELS = CHANNELS
BLOCK_SIZE = BLOCK_SIZE

# ---------------------------------------------------------------------------
### Buffer helper
# ---------------------------------------------------------------------------
class BufferWriter:
    def __init__(self, total_frames: int):
        self.buf = np.empty(total_frames, dtype=np.int16)
        self.pos = 0
        self.total_frames = total_frames

    def callback(self, indata, frames, time_info, status):  # pragma: no cover - exercised via recording
        end = self.pos + frames
        if end > self.total_frames:
            end = self.total_frames
        self.buf[self.pos:end] = indata[: end - self.pos, 0]
        self.pos = end
        if args.debug:
            r = np.sqrt(np.mean(self.buf[self.pos - frames : end].astype(np.float32) ** 2))
            sys.stdout.write(f"\rRMS={r:6.1f}  , {self.pos}/{self.total_frames} frames")
            sys.stdout.flush()

# ---------------------------------------------------------------------------
total_frames = int(args.duration * SAMPLE_RATE_IN)
writer = BufferWriter(total_frames)

print(f"Recording {args.duration}s from device {args.device} at {SAMPLE_RATE_IN}Hz…")

try:
    with sd.InputStream(device=args.device, samplerate=SAMPLE_RATE_IN, channels=CHANNELS, dtype="int16",
                        callback=writer.callback, blocksize=BLOCK_SIZE):
        sd.sleep(int(args.duration * 1000))
except Exception as exc:  # pragma: no cover - exercised at runtime
    print(f"\n❌  Recording failed: {exc}", file=sys.stderr)
    sys.exit(1)

print("\nRecording finished.")

if args.debug:
    debug_path = "/tmp/debug_collect.wav"
    write_raw_wav(debug_path, writer.buf, SAMPLE_RATE_IN)
    print(f"Debug WAV written to {debug_path} (48 kHz)")

# Down‑sample for Vosk
downsampled = scipy.signal.resample_poly(writer.buf, up=1, down=3)
audio_bytes = downsampled.astype(np.int16).tobytes()

# Vosk recognition
model_path = Path(args.model).expanduser()
if not model_path.is_dir():
    print(f"❌  Vosk model not found: {model_path}", file=sys.stderr)
    sys.exit(1)

recognizer = KaldiRecognizer(Model(str(model_path)), SAMPLE_RATE_OUT)
recognizer.AcceptWaveform(audio_bytes)
result = recognizer.FinalResult()
print("Vosk result:", result)

