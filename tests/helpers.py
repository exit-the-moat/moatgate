from __future__ import annotations

import time


def download_all(client, admin, timeout=20):
    ws = client.get("/api/models", headers=admin).json()["weights"]
    for w in ws:
        r = client.post("/api/downloads", json={"repo": w["repo"], "revision": w["revision"], "accept_licence": True},
                        headers=admin)
        assert r.status_code == 202, r.text
    t0 = time.time()
    while time.time() - t0 < timeout:
        ws = client.get("/api/models", headers=admin).json()["weights"]
        if all(w["state"] == "downloaded" for w in ws):
            return
        time.sleep(0.05)
    raise AssertionError(f"downloads not done: {ws}")


def wait_switch(client, admin, sid, timeout=60):
    t0 = time.time()
    s = None
    while time.time() - t0 < timeout:
        s = client.get(f"/api/switches/{sid}", headers=admin).json()
        if s["state"] != "running":
            return s
        time.sleep(0.05)
    raise AssertionError(f"switch {sid} still running: {s}")


def apply(client, admin, assignments, name="test plan"):
    r = client.post("/api/apply", json={"name": name, "assignments": assignments}, headers=admin)
    assert r.status_code == 202, r.text
    return wait_switch(client, admin, r.json()["id"])


CHAT2 = {"plugin": "fake-chat", "topology": "2card", "cards": [0, 1]}
CHAT1 = {"plugin": "fake-chat", "topology": "1card", "cards": [0]}
TTS1 = {"plugin": "fake-tts", "topology": "card", "cards": [1]}
STT = {"plugin": "fake-stt", "topology": "cpu", "cards": []}
IMG1 = {"plugin": "fake-image", "topology": "card", "cards": [1]}
