import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from proxy import token_economizer as te
from proxy.app import create_app
from proxy.config import Settings, save_settings


class FakeClaude:
    """Stands in for the `claude` CLI: tracks plugin and marketplace state."""

    def __init__(self, installed=False, enabled=False, marketplace=False):
        self.plugin = {"id": te.PLUGIN_ID, "version": "0.1.0", "enabled": enabled} if installed else None
        self.market = {"name": te.MARKETPLACE_NAME, "path": "X"} if marketplace else None
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        out, code = "", 0
        if args[:3] == ["plugin", "list", "--json"]:
            out = json.dumps([self.plugin] if self.plugin else [])
        elif args[:3] == ["plugin", "marketplace", "list"]:
            out = json.dumps([self.market] if self.market else [])
        elif args[:3] == ["plugin", "marketplace", "add"]:
            self.market = {"name": te.MARKETPLACE_NAME, "path": args[3]}
        elif args[:2] == ["plugin", "install"]:
            self.plugin = {"id": te.PLUGIN_ID, "version": "0.1.0", "enabled": True}
        elif args[:2] == ["plugin", "enable"]:
            self.plugin["enabled"] = True
        elif args[:2] == ["plugin", "disable"]:
            self.plugin["enabled"] = False
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "te-home"
    monkeypatch.setenv("TOKENECONOMIZER_HOME", str(root))
    return root


@pytest.fixture
def fake(monkeypatch):
    f = FakeClaude()
    monkeypatch.setattr(te, "run_claude", f)
    monkeypatch.setattr(te, "find_claude", lambda: "claude")
    return f


@pytest.fixture
def client(tmp_path, home, fake):
    save_settings(Settings(upstream_url="http://gateway.test"), tmp_path / "config.json")
    app = create_app(settings_path=tmp_path / "config.json", db_path=tmp_path / "usage.db",
                     claude_settings_path=tmp_path / "claude.json")
    with TestClient(app) as c:
        yield c


def make_repo(home, key="demo-1", label="Demo", sessions=2):
    d = home / "repos" / key
    host = d / "claude"
    host.mkdir(parents=True)
    (d / "repo.json").write_text(json.dumps({"label": label}))
    (host / "ledger.jsonl").write_text("".join(json.dumps({
        "kind": "session", "effective_tokens": 1000.0, "requests": 5, "turns": 2,
        "injected_chars": 40 if i == 0 else 0, "nudges": 1 if i == 0 else 0,
        "overhead": {"optimizer_tokens": 50.0}} ) + "\n" for i in range(sessions)))
    (host / "injection.json").write_text(json.dumps({"rendered": "- a\n- b\nnot a fact\n"}))
    (host / "untool_applied.json").write_text(json.dumps({"by_path": {"/p/x": ["Bash2", "Cron"]}}))
    (host / "sessions").mkdir()
    return key


def test_enable_installs_then_disable_keeps_install(client, fake):
    assert client.get("/api/te/status").json()["installed"] is False
    s = client.post("/api/te/enable").json()
    assert s["installed"] and s["enabled"]
    assert ["plugin", "marketplace", "add", str(te.VENDOR_MARKETPLACE)] in fake.calls
    s = client.post("/api/te/disable").json()
    assert s["installed"] and not s["enabled"]
    s = client.post("/api/te/enable").json()
    assert s["enabled"]
    assert ["plugin", "enable", te.PLUGIN_ID] in fake.calls


def test_enable_reuses_existing_marketplace(client, fake):
    fake.market = {"name": te.MARKETPLACE_NAME, "path": "/users/own/clone"}
    client.post("/api/te/enable")
    assert not any(c[:3] == ["plugin", "marketplace", "add"] for c in fake.calls)


def test_missing_claude_is_reported(client, monkeypatch):
    monkeypatch.setattr(te, "find_claude", lambda: None)
    assert client.get("/api/te/status").json()["claude_found"] is False
    assert client.post("/api/te/enable").status_code == 400


def test_failed_claude_command_is_a_400(client, fake, monkeypatch):
    monkeypatch.setattr(te, "run_claude", lambda a: subprocess.CompletedProcess(a, 1, "", "boom"))
    r = client.post("/api/te/enable")
    assert r.status_code == 400 and "boom" in r.text


def test_schema_covers_te_settings_and_thresholds(client):
    items = {i["key"]: i for i in client.get("/api/te/schema").json()["settings"]}
    assert items["toolprune"]["choices"] == ["off", "propose", "auto"]
    assert items["toolprune_evidence"]["type"] == "int"
    assert items["loopguard.judge_confidence"]["max"] == 1.0
    assert "codex_paid_model" not in items


def test_global_config_roundtrip_and_validation(client, home):
    r = client.put("/api/te/config", json={"set": {"toolprune": "propose", "toolprune_evidence": 20,
                                                   "loopguard.judge_confidence": 0.8}})
    assert r.status_code == 200
    body = r.json()
    assert body["values"]["toolprune"] == "propose"
    assert body["values"]["loopguard.judge_confidence"] == 0.8
    assert "toolprune" in body["set_here"]
    on_disk = json.loads((home / "config.json").read_text())
    assert on_disk["toolprune_evidence"] == 20
    assert on_disk["loopguard_thresholds"] == {"judge_confidence": 0.8}

    bad = client.put("/api/te/config", json={"set": {"toolprune": "sideways"}})
    assert bad.status_code == 400
    assert json.loads((home / "config.json").read_text())["toolprune"] == "propose"

    r = client.put("/api/te/config", json={"unset": ["toolprune_evidence", "loopguard.judge_confidence"]})
    assert "toolprune_evidence" not in r.json()["set_here"]


def test_config_rejects_keys_outside_schema(client):
    assert client.put("/api/te/config", json={"set": {"codex_paid_model": "x"}}).status_code == 400
    assert client.put("/api/te/config", json={"set": {"nope": 1}}).status_code == 400


def test_repo_scope_overrides_global_and_rejects_bad_keys(client, home):
    key = make_repo(home)
    client.put("/api/te/config", json={"set": {"microskills": "off"}})
    client.put("/api/te/config", json={"scope": "repo", "repo": key, "set": {"microskills": "envfacts"}})
    assert client.get("/api/te/config").json()["values"]["microskills"] == "off"
    got = client.get("/api/te/config", params={"scope": "repo", "repo": key}).json()
    assert got["values"]["microskills"] == "envfacts" and got["set_here"] == ["microskills"]
    for bad in ("../x", "missing", ""):
        assert client.get("/api/te/config", params={"scope": "repo", "repo": bad}).status_code == 400


def test_numbers_are_measured_not_estimated(client, home):
    make_repo(home, sessions=2)
    body = client.get("/api/te/numbers").json()
    t = body["total"]
    assert t["sessions"] == 2 and t["effective_tokens"] == 2000
    assert t["overhead_tokens"] == 100 and t["facts_injected"] == 2 and t["tools_left_out"] == 2
    assert t["nudges"] == 1 and t["injected_sessions"] == 1
    assert abs(t["overhead_frac"] - 100 / 2100) < 1e-9
    assert not any("saving" in k or "saved" in k for k in t)
    assert body["repos"][0]["tools_left_out"] == ["Bash2", "Cron"]


def test_numbers_empty_state(client):
    t = client.get("/api/te/numbers").json()["total"]
    assert t["sessions"] == 0 and t["overhead_frac"] == 0.0


def test_numbers_can_be_scoped_to_one_repo(client, home):
    make_repo(home, key="a-1", label="A", sessions=2)
    make_repo(home, key="b-1", label="B", sessions=3)
    assert client.get("/api/te/numbers").json()["total"]["sessions"] == 5
    one = client.get("/api/te/numbers", params={"repo": "b-1"}).json()
    assert one["total"]["sessions"] == 3 and [r["label"] for r in one["repos"]] == ["B"]
    assert client.get("/api/te/numbers", params={"repo": "../x"}).status_code == 400


def test_repo_detail_lists_facts_tools_and_redirects(client, home):
    key = make_repo(home)
    host = home / "repos" / key / "claude"
    (host / "untool.json").write_text(json.dumps(
        {"proposal": ["Bash2", "Cron", "NotebookEdit"], "sessions": 4, "prompts": 30}))
    (host / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"kind": "turn", "at": 1.0, "session_id": "s1", "nudges": 0, "tool_calls": 3},
        {"kind": "turn", "at": 2.0, "session_id": "s1", "nudges": 1, "tool_calls": 40,
         "judge_tokens": 10.0, "writer_tokens": 5.0},
        {"kind": "turn", "at": 3.0, "session_id": "s2", "nudges": 2, "tool_calls": 55})))
    d = client.get(f"/api/te/repos/{key}").json()
    assert d["microskills"]["facts"] == ["a", "b"]
    assert d["toolprune"]["applied"] == {"/p/x": ["Bash2", "Cron"]}
    assert d["toolprune"]["pending"] == ["NotebookEdit"]
    assert d["toolprune"]["evidence_prompts"] == 30
    lg = d["loopguard"]
    assert lg["turns_seen"] == 3 and lg["redirect_count"] == 2
    assert [r["nudges"] for r in lg["redirects"]] == [2, 1]  # newest first
    assert lg["judge_tokens"] == 10.0
    assert len(d["sessions"]) == 2


def test_repo_detail_rejects_unknown_repo(client):
    assert client.get("/api/te/repos/nope").status_code == 400
    assert client.get("/api/te/repos/..%2Fx").status_code in (400, 404)


def test_repo_detail_names_every_skill_with_its_state(client, home):
    key = make_repo(home)
    host = home / "repos" / key / "claude"
    (host / "injection.json").write_text(json.dumps({"rendered": "- one", "facts": {
        "_profile": "envfacts", "_task": {},
        "venv-python": {"claim": "use .venv", "state": "CANDIDATE", "inject": False, "fire": "0/5"},
        "state-dir": {"claim": "state lives in X", "state": "ACTIVE", "inject": True, "fire": "9/9"},
        "old": {"claim": "gone", "state": "RETIRED", "inject": False, "family": "boundary"}}}))
    skills = client.get(f"/api/te/repos/{key}").json()["microskills"]["skills"]
    assert [(k["id"], k["state"], k["injected"]) for k in skills] == [
        ("state-dir", "ACTIVE", True), ("venv-python", "CANDIDATE", False), ("old", "RETIRED", False)]
    assert skills[0]["confirmed"] == "9/9" and skills[2]["family"] == "boundary"
