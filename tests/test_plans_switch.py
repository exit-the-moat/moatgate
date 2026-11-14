import json

from drawbridge.control.plans import Plan

from helpers import CHAT1, CHAT2, IMG1, STT, TTS1, apply, download_all, wait_switch


def test_validation_errors(client, admin):
    v = client.post("/api/plans/validate", json={"assignments": [CHAT2, TTS1]}, headers=admin).json()
    assert not v["ok"]
    assert any("card 1 is used twice" in e for e in v["errors"])
    assert any("weights missing" in e for e in v["errors"])
    v = client.post("/api/plans/validate", json={"assignments": [
        {"plugin": "fake-chat", "topology": "2card", "cards": [0]}, {"plugin": "nope", "topology": "x"}]},
        headers=admin).json()
    assert any("needs 2 card(s)" in e for e in v["errors"]) and any("not installed" in e for e in v["errors"])
    assert "fake-chat/2card: card DRAM" in v["unmeasured"]


def test_links_required(client, admin):
    client.app.state.core.settings.fake_cards = 4
    client.app.state.core.refresh_inventory()
    v = client.post("/api/plans/validate", json={"assignments": [
        {"plugin": "fake-image", "topology": "split", "cards": [1, 2]}]}, headers=admin).json()
    assert any("not linked" in e for e in v["errors"])


def test_apply_switch_keep_and_rollover(client, admin):
    download_all(client, admin)
    s = apply(client, admin, [CHAT1, TTS1, STT])
    assert s["state"] == "done", s["log"]
    assert all(st["state"] == "done" for st in s["steps"])
    st = client.get("/api/state", headers=admin).json()
    assert {i["key"] for i in st["instances"]} == {"fake-chat:1card:0", "fake-tts:card:1", "fake-stt:cpu:cpu"}
    assert all(i["state"] == "ready" for i in st["instances"])
    # second plan: chat moves to 2 cards -> TTS must go (card 1); STT kept
    s = apply(client, admin, [CHAT2, STT])
    assert s["state"] == "done", s["log"]
    actions = {i["key"]: i["action"] for i in s["items"]}
    assert actions == {"fake-stt:cpu:cpu": "keep", "fake-chat:1card:0": "stop", "fake-tts:card:1": "stop",
                       "fake-chat:2card:0+1": "start"}
    assert "no reset needed" in [x for x in s["steps"] if x["id"] == "stop"][0]["detail"]
    assert len(client.app.state.db.all("SELECT * FROM load_history")) >= 4


def test_unclean_stop_triggers_group_reset(client, admin):
    download_all(client, admin)
    ctl = client.app.state.core.controller
    sw = client.portal.call(ctl.apply, Plan(assignments=[CHAT2]), "admin",
                            {"fake-chat:2card:0+1": {"DRAWBRIDGE_FAKE_UNCLEAN_STOP": "1"}})
    s = wait_switch(client, admin, sw.id)
    assert s["state"] == "done"
    s = apply(client, admin, [CHAT1, IMG1])
    assert s["state"] == "done", s["log"]
    assert any("UNCLEAN" in line for line in s["log"])
    assert any("reset cards [0, 1]" in line for line in s["log"])
    ev = client.get("/api/events", headers=admin).json()["data"]
    assert any(e["kind"] == "cards.reset" for e in ev)


def test_open_failure_reset_and_retry(client, admin):
    download_all(client, admin)
    ctl = client.app.state.core.controller
    sw = client.portal.call(ctl.apply, Plan(assignments=[CHAT1]), "admin",
                            {"fake-chat:1card:0": {"DRAWBRIDGE_FAKE_FAIL_OPEN": "1"}})
    s = wait_switch(client, admin, sw.id)
    assert s["state"] == "done", s["log"]
    assert any("known device-open failure" in line for line in s["log"])
    assert any("attempt 2" in line for line in s["log"])


def test_double_failure_rolls_back(client, admin):
    download_all(client, admin)
    s = apply(client, admin, [TTS1])
    assert s["state"] == "done"
    ctl = client.app.state.core.controller
    sw = client.portal.call(ctl.apply, Plan(assignments=[CHAT1]), "admin",
                            {"fake-chat:1card:0": {"DRAWBRIDGE_FAKE_FAIL_OPEN": "5"}})
    s = wait_switch(client, admin, sw.id)
    assert s["state"] == "rolled_back", s["log"]
    keys = {i["key"] for i in client.get("/api/instances", headers=admin).json()["data"]}
    assert keys == {"fake-tts:card:1"}


def test_presets_crud_and_sse(client, admin):
    download_all(client, admin)
    r = client.post("/api/plans", json={"name": "Chat + voice", "assignments": [CHAT1, TTS1, STT]}, headers=admin)
    pid = r.json()["id"]
    assert [p["name"] for p in client.get("/api/plans", headers=admin).json()["data"]] == ["Chat + voice"]
    r = client.post(f"/api/plans/{pid}/apply", headers=admin)
    sid = r.json()["id"]
    states = []
    with client.stream("GET", f"/api/switches/{sid}/events", headers=admin) as resp:
        for line in resp.iter_lines():
            if line.startswith("data: "):
                states.append(json.loads(line[6:])["state"])
    assert states[-1] == "done" and len(states) > 3


def test_logs_and_manual_reset_rules(client, admin):
    download_all(client, admin)
    apply(client, admin, [CHAT1])
    r = client.get("/api/instances/fake-chat:1card:0/logs", headers=admin).json()
    assert any("READY" in line for line in r["lines"])
    assert client.post("/api/cards/reset", json={"cards": [1]}, headers=admin).status_code == 409  # group 0+1 busy
    apply(client, admin, [STT])
    assert client.post("/api/cards/reset", json={"cards": [1]}, headers=admin).json()["cards"] == [0, 1]
