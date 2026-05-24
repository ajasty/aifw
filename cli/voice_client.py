"""Voice‑enabled chat client.

This module provides a *drop‑in* replacement for ``cli/chat_once.py`` that
captures spoken input via the existing ``voice.listen`` pipeline and sends
the resulting transcript to a conversation using the same backend protocol.

Features
~~~~~~~~
* Mirrors the command‑line interface of ``chat_once`` – it accepts the same
  ``--host``, ``--port``, ``--config`` and conversation selector arguments.
* Adds a ``--model`` option (required) and optional ``--device`` for the
  microphone, matching the flags used by ``voice.listen``.
* Recognized text is sent with ``chat.send``.  If the transcript begins with
  the word ``bang`` (case‑insensitive) it is replaced by an exclamation mark
  so that spoken "bang join rpi" becomes ``!join rpi`` – exactly the syntax
  expected by the text UI.

Implementation notes
--------------------
The original ``voice.listen`` module is a self‑contained script that prints
final transcription results to stdout.  Rather than launch a subprocess we
reuse its core audio‑capture and recognizer logic but inject a callback that
is invoked whenever a *final* result is produced.  The callback parses the
JSON result, extracts the ``text`` field, applies the ``bang`` rewrite, and
issues a ``chat.send`` request via ``ExecutorJSONConnection``.

Only the final result stream is needed for voice commands; partial results
are ignored to avoid spurious messages.
"""

from __future__ import annotations

import argparse
import json
import logging
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import sounddevice as sd
import webrtcvad
from vosk import KaldiRecognizer, Model

# Local imports – these are the same utilities used by the text client.
from lib.conversation_locator import resolve_conversation
from backend.config import load_workspace_backend_config
from lib.workspace_transport.headless import ExecutorJSONConnection
from voice.common import (
    SAMPLE_RATE_IN,
    SAMPLE_RATE_OUT,
    CHANNELS,
    BLOCK_SIZE,
    write_raw_wav,
)

logging.getLogger().setLevel(logging.INFO)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command‑line arguments.

    The arguments are a superset of those accepted by
    ``cli/chat_once.py`` – we reuse the same ``--host``/``--port``/``--config``
    handling and add the voice‑specific flags.
    """
    parser = argparse.ArgumentParser(
        description="Capture voice input and send it as a chat command",
    )
    # Conversation selector (same as chat_once)
    parser.add_argument(
        "conversation",
        nargs="?",
        help="Conversation title or full workspace path",
    )
    parser.add_argument(
        "--conversation-id",
        type=int,
        default=None,
        help="Target a conversation by numeric ID",
    )
    # Backend connection options
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML config path")
    parser.add_argument(
        "--host",
        default=None,
        help="Backend host (default taken from workspace config)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Backend port (default taken from workspace config)",
    )
    # Voice options – mirrors ``voice.listen``
    parser.add_argument("--model", required=True, help="Path to Vosk model directory")
    parser.add_argument(
        "--device",
        type=int,
        default=0,
        help="ALSA device index for microphone input",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Write a debug WAV file of the raw captured audio",
    )
    return parser.parse_args(argv if argv is not None else sys.argv[1:])


def _apply_bang(text: str) -> str:
    """Replace a leading ``bang`` token with ``!``.

    The conversion is case‑insensitive and only applies when ``bang`` is the
    first word in the transcript.
    """
    stripped = text.strip()
    if stripped.lower().startswith("bang"):
        # Preserve any following whitespace or characters after the word.
        remainder = stripped[4:].lstrip()
        return f"!{remainder}" if remainder else "!"
    return stripped


def _audio_capture(
    audio_queue: queue.Queue,
    stop_event: threading.Event,
    device: int,
    debug: bool,
) -> None:
    """Capture audio, apply VAD, and push down‑sampled frames onto *audio_queue*.

    The implementation mirrors the logic from ``voice.listen`` but is kept
    minimal – we only need to provide 16 kHz mono PCM to the recognizer.
    """
    vad = webrtcvad.Vad(3)  # aggressive mode
    MIN_CONSECUTIVE_SPEECH = 2
    MAX_CONSECUTIVE_SILENCE = 4
    speech_counter = 0
    silence_counter = 0
    speech_active = False
    captured_frames: list[np.ndarray] = []

    def callback(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        nonlocal speech_counter, silence_counter, speech_active
        if status:
            logging.error("Audio status %s", status)
        # Convert to int16 PCM if needed.
        if indata.dtype.kind in {"f", "d"}:
            samp = (indata * 32767).astype(np.int16)
        else:
            samp = indata
        raw_bytes = samp.tobytes()
        is_speech = webrtcvad.is_speech(raw_bytes, SAMPLE_RATE_IN)
        if is_speech:
            speech_counter += 1
            silence_counter = 0
            if not speech_active and speech_counter >= MIN_CONSECUTIVE_SPEECH:
                speech_active = True
            if speech_active:
                # Down‑sample from 48 kHz to 16 kHz by simple decimation.
                down = samp[::3].tobytes()
                try:
                    audio_queue.put_nowait(down)
                except queue.Full:
                    logging.warning("audio queue full – dropping frame")
                if debug:
                    captured_frames.append(samp.copy())
        else:
            if speech_active:
                silence_counter += 1
                if silence_counter >= MAX_CONSECUTIVE_SILENCE:
                    speech_active = False
                    speech_counter = 0
                    silence_counter = 0
            else:
                speech_counter = 0
                silence_counter = 0

    try:
        with sd.InputStream(
            device=device,
            samplerate=SAMPLE_RATE_IN,
            channels=CHANNELS,
            dtype="int16",
            blocksize=128,
            callback=callback,
        ):
            while not stop_event.is_set():
                time.sleep(0.1)
    finally:
        # Write debug WAV if requested.
        if debug and captured_frames:
            raw = np.concatenate(captured_frames)
            write_raw_wav(Path("/tmp/voice_client_debug.wav"), raw, SAMPLE_RATE_IN)
            logging.info("debug WAV written to /tmp/voice_client_debug.wav")


def _recognizer_worker(
    model_path: str,
    audio_queue: queue.Queue,
    stop_event: threading.Event,
    connection: ExecutorJSONConnection,
    conversation_id: int,
) -> None:
    """Consume down‑sampled audio frames, run Vosk, and send final results.

    When ``KaldiRecognizer.AcceptWaveform`` yields ``True`` we extract the
    ``text`` field, apply the ``bang`` rule, and dispatch a ``chat.send``
    request.  Errors are logged but do not terminate the thread – the loop
    continues until ``stop_event`` is set and the queue drains.
    """
    recognizer = KaldiRecognizer(Model(model_path), SAMPLE_RATE_OUT)  # type: ignore[arg-type]
    while not stop_event.is_set() or not audio_queue.empty():
        # Batch a few frames to reduce call overhead.
        buffer = bytearray()
        for _ in range(10):
            try:
                part = audio_queue.get(timeout=0.1)
            except queue.Empty:
                break
            buffer.extend(part)
        if not buffer:
            continue
        if recognizer.AcceptWaveform(bytes(buffer)):
            result_json = recognizer.Result()
            try:
                result = json.loads(result_json)
                text = result.get("text", "").strip()
                if text:
                    cmd = _apply_bang(text)
                    logging.info("Sending voice command: %s", cmd)
                    connection.request(
                        "chat.send",
                        {"conversation_id": conversation_id, "text": cmd},
                        timeout=30.0,
                    )
            except Exception as exc:  # pragma: no cover – defensive
                logging.error("failed to process recognizer result: %s", exc)
        else:
            # Partial results are ignored – they are noisy for command‑style input.
            pass


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    # Resolve backend configuration.
    loaded_config = (
        load_workspace_backend_config(args.config) if args.config is not None else load_workspace_backend_config()
    )
    host = args.host or loaded_config.server.host or "127.0.0.1"
    port = args.port or loaded_config.server.port or 8765

    if args.conversation_id is None and not (args.conversation or "").strip():
        print("Provide a conversation name/path or --conversation-id", file=sys.stderr)
        return 1

    connection = ExecutorJSONConnection(host=str(host), port=int(port))
    connection.connect()
    try:
        workspace = connection.request("workspace.load")
        resolved = resolve_conversation(
            workspace,
            conversation_id=args.conversation_id,
            conversation_ref=args.conversation,
        )
        conv_id = resolved.conversation_id
    except Exception as exc:
        print(f"Error locating conversation: {exc}", file=sys.stderr)
        return 1

    # Set up audio pipeline.
    audio_q: queue.Queue = queue.Queue(maxsize=1000)
    stop_evt = threading.Event()
    cap_thread = threading.Thread(
        target=_audio_capture,
        args=(audio_q, stop_evt, args.device, args.debug),
        daemon=True,
    )
    rec_thread = threading.Thread(
        target=_recognizer_worker,
        args=(args.model, audio_q, stop_evt, connection, conv_id),
        daemon=True,
    )
    cap_thread.start()
    rec_thread.start()

    try:
        # Run until interrupted.
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        logging.info("Interrupted – shutting down voice client")
        stop_evt.set()
        cap_thread.join(timeout=2)
        rec_thread.join(timeout=2)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

