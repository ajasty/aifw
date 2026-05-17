#!/usr/bin/env python3
"""voice/tts.py
================

This module focuses solely on text‑to‑speech.  It expects a JSON string
result from Vosk (the same format printed by :mod:`listen`) and plays the
"text" field via :mod:`pyttsx3`.  The command line arguments allow the
user to specify a different voice, rate or volume if desired.

Example usage::

    python -m voice.tts --json <json_file> --rate 180

The script will read *json_file*, extract the ``text`` field and speak it
out loud.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pyttsx3

parser = argparse.ArgumentParser(description="Speak the transcript from a Vosk JSON file")
parser.add_argument("--json", required=True, help="Path to the JSON file containing Vosk result")
parser.add_argument("--rate", type=int, default=None, help="Optional speech rate in words per minute")
parser.add_argument("--volume", type=float, default=None, help="Optional volume (0.0 to 1.0)")
parser.add_argument("--voice", type=int, default=None, help="Optional voice index to use")
args = parser.parse_args()

json_path = Path(args.json).expanduser()
if not json_path.is_file():
    print(f"❌  JSON file not found: {json_path}", file=sys.stderr)
    sys.exit(1)

with json_path.open("r", encoding="utf-8") as f:
    data = json.load(f)

text = data.get("text", "")
if not text:
    print("❌  No transcript found in JSON.")
    sys.exit(1)

engine = pyttsx3.init()
if args.rate is not None:
    engine.setProperty("rate", args.rate)
if args.volume is not None:
    engine.setProperty("volume", args.volume)
if args.voice is not None:
    voices = engine.getProperty("voices")
    if 0 <= args.voice < len(voices):
        engine.setProperty("voice", voices[args.voice].id)
    else:
        print(f"❌  Voice index {args.voice} out of range.")
        sys.exit(1)

engine.say(text)
engine.runAndWait()

