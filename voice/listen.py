#!/usr/bin/env python3
"""Continuous Vosk transcription.

This module provides a single threaded: one audio‑capture thread
and one recognizer worker thread.  The recognizer feeds its output to
stdout; this is intended to be invoked as ``python -m voice.listen``.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import sounddevice as sd
import queue
import threading
import os
from vosk import KaldiRecognizer, Model
import onnxruntime as ort
from vosk import KaldiRecognizer, Model
import onnxruntime as ort

from .common import (
    SAMPLE_RATE_IN,
    SAMPLE_RATE_OUT,
    CHANNELS,
    BLOCK_SIZE,
    write_raw_wav,
)
# Optional VAD – we try to import webrtcvad, but fall back to a very
# simple RMS‑based detector if it is not available.
try:
    import webrtcvad
    VAD_ENABLED = True
except ImportError:  # pragma: no cover – fallback to RMS VAD
    VAD_ENABLED = False
    webrtcvad = None

logging.getLogger().setLevel(logging.INFO)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Continuous Vosk transcription from mic")
    parser.add_argument("--listen", action="store_true", help="activate pipeline")
    parser.add_argument("--device", type=int, default=0, help="ALSA device index")
    parser.add_argument("--duration", type=int, default=0, help="seconds to record (0=forever)")
    parser.add_argument("--model", required=True, help="Vosk model path")
    parser.add_argument("--debug", action="store_true", help="write 48k debug WAV")
    return parser.parse_args()


def main() -> None:
    opts = parse_args()
    if not opts.listen:
        print("Usage: python -m voice.listen --listen")
        sys.exit(1)

    # Load model – kept in ``model`` for use inside ``recognizer_worker``.
    model = Model(opts.model)  # type: ignore[arg-type]
    # The recognizer can process ~10 ms of audio each call.  To
    # avoid dropped data we keep the queue large, but we still enforce a
    # hard maximum so that the queue does not grow forever if the
    # consumer stalls.  ``MAX_QUEUE_SIZE`` is the threshold beyond
    # which we drop incoming samples.
    audio_queue: queue.Queue = queue.Queue(maxsize=1000)
    MAX_QUEUE_SIZE = 800
    stop_event = threading.Event()

    # Audio thread
    # Only instantiate webrtcvad if it was successfully imported.
    vad = webrtcvad.Vad(3) if VAD_ENABLED else None  # Aggressive detection
    def audio_capture() -> None:
        """Capture audio from the microphone, apply VAD, and enqueue speech.

        The original implementation enqueued *any* frame that VAD marked as
        speech.  In practice, ``webrtcvad.is_speech`` can return ``True`` for
        very short noise bursts, causing the recognizer to receive a lot of
        isolated silence frames.  Those fragments often get turned into the
        word "the" by Vosk because the neural net tries to fill the gap.

        To mitigate this we:
        * Require *N* consecutive speech frames before starting to enqueue.
        * After speech has started, keep enqueuing until we see *M*
          consecutive non‑speech frames (a hang‑over period).
        * Discard any isolated speech frames that do not meet the criteria.
        * Keep the previous fallback RMS VAD logic for environments where
          ``webrtcvad`` is unavailable.
        """

        # Tune these numbers based on the expected frame size (128 samples ≈ 2.7 ms).
        MIN_CONSECUTIVE_SPEECH = 2   # ~5 ms of confirmed speech before we trust it
        MAX_CONSECUTIVE_SILENCE = 4  # ~10 ms of silence tolerated after speech

        speech_counter = 0
        silence_counter = 0
        speech_active = False

        def callback(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
            nonlocal speech_counter, silence_counter, speech_active
            if status:
                logging.error("Audio status %s", status)
            # ``indata`` contains 48 kHz samples from the hardware.
            if indata.dtype.kind in {"f", "d"}:
                samp = (indata * 32767).astype(np.int16)
            else:
                samp = indata
            raw_bytes = samp.tobytes()

            # Voice‑activity detection – decide if this short chunk contains speech.
            if VAD_ENABLED:
                is_speech = webrtcvad.is_speech(raw_bytes, SAMPLE_RATE_IN)
            else:
                audio = np.frombuffer(raw_bytes, dtype=np.int16)
                rms = np.sqrt(np.mean(audio.astype(np.float32) ** 2))
                is_speech = rms > 300

            # State machine handling
            if is_speech:
                speech_counter += 1
                silence_counter = 0
                if not speech_active and speech_counter >= MIN_CONSECUTIVE_SPEECH:
                    # Speech just became active – reset counters and start enqueuing.
                    speech_active = True
                # If we are already in speech mode, enqueue the frame.
                if speech_active:
                    downsampled_bytes = samp[::3].tobytes()
                    if audio_queue.qsize() >= MAX_QUEUE_SIZE:
                        logging.warning("queue exceeded %d – dropping incoming audio", MAX_QUEUE_SIZE)
                    else:
                        try:
                            audio_queue.put(downsampled_bytes, timeout=0.05)
                        except queue.Full:
                            logging.warning("queue full – dropping audio")
            else:
                # Non‑speech frame
                if speech_active:
                    silence_counter += 1
                    # If we have enough consecutive silence, consider speech ended.
                    if silence_counter >= MAX_CONSECUTIVE_SILENCE:
                        speech_active = False
                        speech_counter = 0
                        silence_counter = 0
                else:
                    # Not yet in speech – just keep resetting counters.
                    speech_counter = 0
                    silence_counter = 0

        try:
            # Use a smaller blocksize to reduce latency and avoid
            # backlog in the recognizer worker.  ``BLOCK_SIZE`` was
            # originally set to 512 samples; 256 samples gives
            # ~5 ms per callback on a 48 kHz stream and keeps the
            # queue from filling up on high‑rate input.
            with sd.InputStream(device=opts.device,
                                samplerate=SAMPLE_RATE_IN,
                                channels=CHANNELS,
                                dtype="int16",
                                blocksize=128,
                                callback=callback):
                while not stop_event.is_set():
                    time.sleep(0.1)
        except Exception as exc:  # pragma: no cover – device error
            logging.error("audio capture error: %s", exc)
            stop_event.set()

    # Recognizer thread – consumes 48 kHz buffers, down‑samples to 16 kHz,
    # and feeds them to a local Vosk recognizer instance.
    def recognizer_worker() -> None:
        """Consume audio chunks and batch 10 of them before feeding
        Vosk.  Using ten 42‑sample blocks (≈ 40 ms of audio) reduces
        the overhead of the recognizer call while keeping the buffer
        size manageable.
        """
        local_rec = KaldiRecognizer(model, SAMPLE_RATE_OUT)
        while not stop_event.is_set() or not audio_queue.empty():
            buffer: bytearray = bytearray()
            # Collect up to 10 chunks or until the queue becomes empty.
            for _ in range(10):
                try:
                    part = audio_queue.get(timeout=0.1)
                except queue.Empty:
                    break
                buffer.extend(part)
            if not buffer:
                continue
            # ``AcceptWaveform`` expects a bytes-like object.  ``buffer`` is a
            # bytearray, but passing it directly results in a ``TypeError``
            # because the underlying ctypes call requires a cdata pointer.
            # Converting to ``bytes`` gives us the correct type.
            if local_rec.AcceptWaveform(bytes(buffer)):
                print("Final:", local_rec.Result())
            else:
                logging.debug("Partial: %s", local_rec.PartialResult())

    cap = threading.Thread(target=audio_capture, daemon=True)
    rec = threading.Thread(target=recognizer_worker, daemon=True)
    cap.start(); rec.start()

    try:
        if opts.duration <= 0:
            while not stop_event.is_set():
                time.sleep(0.1)
        else:
            time.sleep(opts.duration)
    except KeyboardInterrupt:
        logging.info("Interrupted")
    finally:
        stop_event.set()
        cap.join(); rec.join()

    # Debug WAV
    if opts.debug:
        frames: list[np.ndarray] = []
        while not audio_queue.empty():
            frames.append(audio_queue.get_nowait())
        if frames:
            raw_bytes = b"".join(f.tobytes() for f in frames)
            raw_array = np.frombuffer(raw_bytes, dtype=np.int16)
            write_raw_wav(Path("/tmp/listen_output.wav"), raw_array, SAMPLE_RATE_IN)
            logging.info("Wrote debug WAV to /tmp/listen_output.wav")


if __name__ == "__main__":
    main()

