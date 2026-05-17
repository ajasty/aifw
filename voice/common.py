"""Common constants and helper functions used by both the listen and TTS modules.

This file does **not** contain any stateful logic that would prevent the two
scripts from executing independently.  It merely provides a single source of
truth for shared configuration such as sample rates, channel counts, and
utility functions for writing a raw PCM WAV file.

Both :mod:`listen` and :mod:`tts` import this module to avoid code duplication
and to keep the CLI parsing logic scoped to each executable.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------------------
# Configuration constants
# ---------------------------------------------------------------------------
SAMPLE_RATE_IN = 48_000          # mic capture rate (48 kHz)
SAMPLE_RATE_OUT = 16_000        # Vosk expects 16 kHz audio
CHANNELS = 1
BLOCK_SIZE = 512                 # not used in the single‑buffer version

# ---------------------------------------------------------------------------
def write_raw_wav(path: str | Path, pcm: np.ndarray, samplerate: int) -> None:
    """Write a raw PCM WAV file.

    Parameters
    ----------
    path:
        Destination file path.
    pcm:
        A 1‑D ``numpy.ndarray`` of ``int16`` samples.
    samplerate:
        Sample rate in Hz.
    """

    with wave.open(path, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(pcm.dtype.itemsize)
        wf.setframerate(samplerate)
        wf.writeframes(pcm.tobytes())

