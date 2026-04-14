import time, requests

MODEL = "gpt-oss:120b"
OLLAMA = "http://127.0.0.1:11434/api/generate"
PAYLOAD = {
    "model": MODEL,
    "prompt": "ping",
    "stream": False,
    "options": {"temperature": 0 },
}

while True:
    try:
        requests.post(OLLAMA, json=PAYLOAD, timeout=300)
    except Exception as e:
        print("Ping failed:", e)
    time.sleep(180)   # 4 min < keep‑alive
