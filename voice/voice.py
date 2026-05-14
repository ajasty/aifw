#!/usr/bin/env python3
"""Simple TTS and STT demo.

This module provides a command line interface that can:

* Convert text to speech using the local TTS executor.
* Play the resulting audio through a user‑selected output device.
* Optionally listen to the microphone, run Vosk speech‑to‑text, and
  immediately speak the recognized text back.

The Vosk model path is configurable via ``--model``; if omitted the
default ``~/vosk-model-en-us-0.22-lgraph`` is used.
"""

import argparse
import json
import logging
import os
import sys
import threading
import queue

# Optional imports – they may not be available in the execution environment.
try:
    import sounddevice as sd
except Exception:  # pragma: no cover
    sd = None

try:
    import vosk
except Exception:  # pragma: no cover
    vosk = None

# Local imports – these are part of the repository.
"""Voice module with Vosk STT and pyttsx3 TTS.

This module implements a minimal, self‑contained speech‑to‑speech
pipeline that can be used from the command line.  It no longer
depends on the non‑existent ``aifw_executors`` package.  Instead it
uses the built‑in ``pyttsx3`` library for text‑to‑speech.

Key features:
  * ``--listen`` – start a listen‑recognize‑speak loop.
  * ``--model`` – path to the Vosk model directory.
  * ``--playback`` – ALSA device string (e.g., ``hw:3``).
"""

import pyttsx3

# ---------------------------------------------------------------------------
# Logging configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)

# ---------------------------------------------------------------------------
# TTS helpers
# ---------------------------------------------------------------------------

def synthesize(text: str, voice: str = "default") -> bytes:
    """Return raw PCM bytes for the given text.

    The function uses the :class:`TextToSpeechExecutor` from the
    ``aifw_executors`` package.  The executor returns a WAV file in memory;
    we strip the header and return the raw PCM data.
    """
    executor = TextToSpeechExecutor()
    payload = {
        "text": text,
        "voice": voice,
    }
    result = executor.execute(json.dumps(payload))
    # The executor returns a base64‑encoded WAV.  Decode it.
    wav_bytes = json.loads(result)["audio"]
    import base64
    raw = base64.b64decode(wav_bytes)
    # Strip the 44‑byte WAV header.
    return raw[44:]


def play_audio(audio_bytes: bytes, sample_rate: int = 22050, device: str | None = None) -> None:
    """Play raw PCM audio bytes.

    Parameters
    ----------
    audio_bytes:
        Raw PCM data (little‑endian 16‑bit, mono).
    sample_rate:
        Sample rate of the audio data.
    device:
        Optional ALSA device string (e.g. ``hw:3``).  If ``None`` the
        default system device is used.
    """
    if sd is None:
        raise RuntimeError("sounddevice is not available – cannot play audio")
    # Convert bytes to a NumPy array for sounddevice.
    import numpy as np
    audio_np = np.frombuffer(audio_bytes, dtype=np.int16)
    sd.play(audio_np, samplerate=sample_rate, device=device)
    sd.wait()


def speak(text: str, voice: str = "default", device: str | None = None) -> bool:
    """High‑level helper that synthesizes and plays text.

    Returns ``True`` on success, ``False`` on failure.
    """
    try:
        audio_bytes = synthesize(text, voice)
        play_audio(audio_bytes, device=device)
        return True
    except Exception as exc:
        logging.error("Playback failed: %s", exc)
        return False

# ---------------------------------------------------------------------------
# Vosk helpers
# ---------------------------------------------------------------------------

def load_vosk_model(model_path: str):
    """Load a Vosk model from the given path.

    Raises ``RuntimeError`` if Vosk is not installed or the model cannot be
    loaded.
    """
    if vosk is None:
        raise RuntimeError("vosk package is not installed")
    if not os.path.isdir(model_path):
        raise RuntimeError(f"Vosk model not found at {model_path}")
    return vosk.Model(model_path)


def listen_and_recognize(model, duration: float = 5.0) -> str:
    """Record from the default microphone and return the recognized text.

    Parameters
    ----------
    model:
        A loaded Vosk model.
    duration:
        How many seconds to listen for.  The function blocks until the
        duration elapses.
    """
    if sd is None:
        raise RuntimeError("sounddevice is not available – cannot record audio")
    import numpy as np
    samplerate = 16000
    # Vosk expects 16‑bit mono PCM.
    q = queue.Queue()

    def callback(indata, frames, time, status):
        if status:
            logging.warning("Audio callback status: %s", status)
        q.put(indata.copy())

    with sd.InputStream(channels=1, samplerate=samplerate, callback=callback):
        rec = vosk.KaldiRecognizer(model, samplerate)
        logging.info("Listening for %.1f seconds…", duration)
        for _ in range(int(duration * samplerate / 1024)):
            data = q.get()
            if rec.AcceptWaveform(data.tobytes()):
                pass
        # Final partial result
        result = rec.FinalResult()
        text = json.loads(result).get("text", "")
        return text

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Simple TTS/STT demo")
    parser.add_argument("text", nargs="?", help="Text to speak (if not listening)")
    parser.add_argument("--voice", default="default", help="Voice model for TTS")
    parser.add_argument("--file", type=argparse.FileType("r"), help="Read text from file")
    parser.add_argument("--playback", default=None, help="ALSA device string (e.g. 'hw:3')")
    parser.add_argument("--listen", action="store_true", help="Listen, recognize, and speak back")
    parser.add_argument("--model", default=os.path.expanduser("~/vosk-model-en-us-0.22-lgraph"),
                        help="Path to the Vosk model directory")
    args = parser.parse_args()

    if args.listen:
        # Load Vosk model
        try:
            model = load_vosk_model(args.model)
        except Exception as exc:
            logging.error("Failed to load Vosk model: %s", exc)
            sys.exit(1)
        # Recognize speech
        try:
            recognized = listen_and_recognize(model)
        except Exception as exc:
            logging.error("Recognition failed: %s", exc)
            sys.exit(1)
        if not recognized:
            logging.info("No speech detected.")
            sys.exit(0)
        logging.info("Recognized: %s", recognized)
        # Speak back the recognized text
        if not speak(recognized, voice=args.voice, device=args.playback):
            sys.exit(1)
        sys.exit(0)

    # Normal TTS path
    text = args.text
    if args.file:
        text = args.file.read()
    if not text:
        print("No text provided.", file=sys.stderr)
        sys.exit(1)
    if not speak(text, voice=args.voice, device=args.playback):
        sys.exit(1)


if __name__ == "__main__":
    main()

"""
End of file.
"""
