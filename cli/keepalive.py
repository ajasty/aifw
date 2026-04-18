from __future__ import annotations

import time

import requests


MODEL = "gpt-oss:120b"
OLLAMA = "http://127.0.0.1:11434/api/generate"
PAYLOAD = {
    "model": MODEL,
    "prompt": "ping",
    "stream": False,
    "options": {"temperature": 0},
}


def main() -> None:
    while True:
        try:
            requests.post(OLLAMA, json=PAYLOAD, timeout=300)
        except Exception as exc:
            print("Ping failed:", exc)
        time.sleep(180)


if __name__ == "__main__":
    main()
